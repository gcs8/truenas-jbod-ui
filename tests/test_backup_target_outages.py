"""A target that goes away stops the work there, and nowhere else (#1990, #1964).

Synthetic files only. FTP and SFTP talk to real servers on 127.0.0.1 that hang
up during the delete. SMB uses smbprotocol's own socket and errors behind a
stand-in client. The other disk is /dev/shm.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import socket
import sys
import tempfile
import types
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest import mock

import paramiko
from smbprotocol.exceptions import SMBConnectionClosed, SMBOSError, SMBException
from smbprotocol.transport import Tcp

from history_service.backup_archive import transport
from history_service.backup_archive.settings import ArchiveTargetSettings
from history_service.backup_archive.target_disk import TargetDisks
from history_service.backup_scheduler import service
from tests import sftp_stall_server
from tests import test_backup_archive_transport as transport_fixtures
from tests import test_backup_retention_keeper_budget as retention_fixtures
from tests.test_backup_integration import TARGET, SchedulerTestBase


class _SftpFolder(sftp_stall_server._StallingSftp):
    """A folder over SFTP. ``refuse_delete`` answers a delete with an error, ``hang_up`` with silence."""

    root: Path
    refuse_delete = False
    hang_up = None

    def _path(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def _try(self, action, *args):
        try:
            result = action(*args)
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)
        return paramiko.SFTP_OK if result is None or isinstance(result, Path) else result

    def lstat(self, path):
        return self._try(lambda: paramiko.SFTPAttributes.from_stat(self._path(path).lstat()))

    stat = lstat

    def mkdir(self, path, attr):
        return self._try(self._path(path).mkdir)

    def open(self, path, flags, attr):
        try:
            stream = os.fdopen(os.open(self._path(path), flags, 0o600), "wb" if flags & os.O_WRONLY else "rb")
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)
        handle = paramiko.SFTPHandle(flags)
        handle.readfile = handle.writefile = stream
        handle.stat = lambda: paramiko.SFTPAttributes.from_stat(os.fstat(stream.fileno()))
        return handle

    def posix_rename(self, old, new):
        return self._try(self._path(old).replace, self._path(new))

    def remove(self, path):
        if self.hang_up is not None:
            type(self).hang_up()
        if self.hang_up is not None or self.refuse_delete:
            return paramiko.SFTP_FAILURE
        return self._try(self._path(path).unlink)


class _SmbClient(transport_fixtures.FakeSmbClient):
    """The stand-in client, but its session has smbprotocol's real socket."""

    failure = None

    def register_session(self, server, **kwargs):
        super().register_session(server, **kwargs)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.socket = Tcp("127.0.0.1", self.listener.getsockname()[1], 5)
        self.socket.connect()
        return types.SimpleNamespace(connection=types.SimpleNamespace(transport=self.socket))

    def hang_up(self):
        self.listener.accept()[0].close()
        self.socket.recv(5)  # what smbprotocol's reader thread does

    def delete_session(self, *args, **kwargs):
        super().delete_session(*args, **kwargs)
        self.socket.close()
        self.listener.close()

    def remove(self, path, **kwargs):
        if self.failure is not None:
            raise self.failure(self, path)
        super().remove(path, **kwargs)


class DroppedDuringDeleteTests(SchedulerTestBase):
    """One target goes away during the clean-up; local copies and the other target still rotate."""

    secret = transport_fixtures._TempCase.secret

    def setUp(self) -> None:
        super().setUp()
        self.tmp = self.root
        self.opener = super().open_target
        self.away = self.root / "away"
        self.away.mkdir()

    def open_target(self, settings):
        if settings.target_id == "away":
            return self.opener(settings)
        return super().open_target(settings)

    def check(self, target, fail, recover, files, message) -> None:
        scheduler = self.make({
            "full": {"enabled": True, "local_keep": 1, "remote_keep": 1},
            # Clean-up goes in this order: the other target would be cut off.
            "targets": [{"target_id": "away", "label": "Away", **target}, TARGET],
        })
        names = []

        def night() -> dict:
            self.now += timedelta(days=1)
            names.append(scheduler.run_now("full").name)
            return scheduler.library()["grooming"]

        def copies(location):
            return [record.name for record in scheduler.catalog.list(location=location)]

        self.assertTrue(night()["ok"])
        fail()
        grooming = night()
        self.assertEqual((copies("local"), copies("nas")), ([names[1]], [names[1]]), grooming)
        self.assertEqual((sorted(copies("away")), sorted(files())), (names, names))
        self.assertEqual(list(grooming["failed_locations"]), ["away"])
        self.assertIn(message, grooming["failed_locations"]["away"])
        recover()
        self.assertTrue(night()["ok"])
        for location in ("local", "nas", "away"):
            self.assertEqual(copies(location), [names[2]])
        self.assertEqual(files(), [names[2]])

    def folder_files(self, root: Path):
        return lambda: [path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()]

    def test_ftp(self) -> None:
        for last_words in (b"", b"421 Timeout, closing control connection.\r\n"):
            with self.subTest(last_words=last_words), tempfile.TemporaryDirectory(dir=self.root) as case:
                self.reset(case)
                server = retention_fixtures._MiniFtpServer(self.away)
                self.addCleanup(server.close)
                self.opener = transport.open_target
                self.check(
                    {"provider": "ftp", "hostname": "127.0.0.1", "port": server.port, "username": "u", "root": "/b"},
                    lambda: server.end_session_on.update(DELE=last_words), server.end_session_on.clear,
                    self.folder_files(self.away / "b"), "FTP archive connection was lost.",
                )

    def reset(self, case: str) -> None:
        """Fresh folders for one subtest."""
        import dataclasses

        root = Path(case)
        self._paths = dataclasses.replace(self._paths, local_dir=root / "local", state_dir=root / "state")
        self.remote_root, self.away = root / "remote", root / "away"

    def test_sftp(self) -> None:
        folder = type("Folder", (_SftpFolder,), {"root": self.away})
        server = self.enterContext(sftp_stall_server.StallingSftpServer(stall="request", interface=folder))
        known_hosts, password = self.root / "known_hosts", self.secret("password", sftp_stall_server.PASSWORD)
        server.write_known_hosts(known_hosts)
        self.opener = transport.open_target

        def hang_up() -> None:
            for peer in server._transports:
                peer.close()

        self.check(
            {"provider": "sftp", "hostname": "127.0.0.1", "port": server.port, "root": "/b",
             "username": sftp_stall_server.USERNAME, "password_file": password, "known_hosts_path": str(known_hosts)},
            lambda: setattr(folder, "hang_up", staticmethod(hang_up)), lambda: setattr(folder, "hang_up", None),
            self.folder_files(self.away / "b"), "SFTP archive connection was lost.",
        )

    def test_smb(self) -> None:
        def closed(client, _path):
            client.hang_up()
            return SMBConnectionClosed("SMB socket was closed, cannot send or receive any more data")

        def signed_in_again_without_the_password(client, path):
            client.hang_up()
            return SMBOSError(0xC0000022, path)  # STATUS_ACCESS_DENIED

        def session_deleted(_client, path):
            return SMBOSError(0xC0000203, path)

        def reply_not_signed(client, _path):
            client.hang_up()  # smbprotocol closes the connection itself
            return SMBException("Server message signature could not be verified: 00 != ff")

        lost = "SMB archive connection was lost."
        for failure, message in ((closed, lost), (signed_in_again_without_the_password, lost), (session_deleted, lost),
                                 (reply_not_signed, "a reply that was not correctly signed or encrypted")):
            with self.subTest(failure=failure.__name__), tempfile.TemporaryDirectory(dir=self.root) as case:
                self.reset(case)
                client = _SmbClient()
                self.opener = transport.open_target
                with mock.patch.dict(sys.modules, {"smbclient": client}):
                    self.check(
                        {"provider": "smb", "hostname": "nas.example.test", "share": "s", "root": "b"},
                        lambda: setattr(client, "failure", failure), lambda: setattr(client, "failure", None),
                        lambda: [path.split("\\b\\")[1].replace("\\", "/") for path in client.files],
                        message,
                    )

    def test_s3_account(self) -> None:
        for code, message in (("NoSuchBucket", "account or bucket"), ("ExpiredToken", "sign-in failed")):
            with self.subTest(code=code), tempfile.TemporaryDirectory(dir=self.root) as case:
                self.reset(case)
                client = retention_fixtures._StubS3Client()
                self.opener = lambda settings: contextlib.nullcontext(transport.S3Target(
                    client, "bkt", "b", transfer_config=object(), encrypted=True, connection_errors=(),
                ))
                refusal = mock.patch.object(client, "delete_object", side_effect=retention_fixtures._FakeS3NoSuchKey(code))
                self.check(
                    {"provider": "s3", "bucket": "bkt", "region": "us-east-1", "root": "b",
                     "access_key_id_file": "/unused/id", "secret_access_key_file": "/unused/key"},
                    refusal.start, refusal.stop, lambda: [key.removeprefix("b/") for key in client.objects], message,
                )

    def test_same_folder_twice_leaves_the_first_and_other_destinations_running(self):
        from history_service.backup_archive.editor import PolicyEditError, apply_editor_change, load_editor_view
        from history_service.backup_archive.policy import ConfigurationError, load_backup_policy

        self.open_target = transport.open_target
        first = {**TARGET, "root": str(self.away)}
        second = {**first, "target_id": "second", "label": "Second", "root": f"{self.away}/./   "}
        other = {**first, "target_id": "third", "root": str(self.root / "third")}
        classes = {"config": {"enabled": True}, "full": {"enabled": True}}
        scheduler = self.make({**classes, "targets": [first, second, other]})
        status = json.loads(self._paths.status_file.read_text())
        self.assertFalse(status["targets"]["second"]["ok"])
        self.assertTrue(any(f.code == "target_degraded" and "Second" in f.message for f in scheduler.health_findings()))
        self.assertIn("folder", scheduler.library()["targets"][1]["last_run"]["detail"])
        for backup_class in classes:
            record = scheduler.run_now(backup_class)
            for folder in (self._paths.local_dir, self.away, self.root / "third"):
                self.assertTrue((folder / record.name).is_file())
        self.assertEqual(scheduler.catalog.list(location="second"), [])
        config = self.root / "config.yaml"
        view = load_editor_view(config, {})
        with self.assertRaisesRegex(PolicyEditError, "same physical root"):
            apply_editor_change(config, {"revision": view["revision"]}, {}, write_lock=contextlib.nullcontext())
        with self.assertRaisesRegex(ConfigurationError, "same physical root"):
            load_backup_policy(config, {"BACKUP_TARGETS_JSON": json.dumps([first, {**second, "root": first["root"]}])})
        scheduler.close()
        corrected = self.make({**classes, "targets": [first, {**second, "root": str(self.root / "new")}, other]})
        self.assertNotIn("target_degraded", [f.code for f in corrected.health_findings()])

    def nights(self, scheduler, count: int) -> list[str]:
        names = []
        for _ in range(count):
            self.now += timedelta(days=1)
            names.append(scheduler.run_now("full").name)
        return names

    def test_a_backup_marked_keep_at_another_destination_stays(self) -> None:
        """The same folder under two spellings, with one mark. Nobody has to find out that it is one folder."""
        smb = {"provider": "smb", "hostname": "nas.example.test", "share": "s"}
        two = [{**smb, "target_id": "away", "label": "Away", "root": "box"},
               {**smb, "target_id": "second", "label": "Second", "root": "/box/./"}]
        for name, change in (
            ("disabled", lambda rows: [rows[0], {**rows[1], "enabled": False}]), ("removed", lambda rows: rows[:1]),
            ("both on", lambda rows: rows),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory(dir=self.root) as case:
                self.reset(case)
                client = _SmbClient()
                self.opener = self.open_target = transport.open_target
                full = {"enabled": True, "local_keep": 1, "remote_keep": 10}
                with mock.patch.dict(sys.modules, {"smbclient": client}):
                    first = self.make({"full": full, "targets": two})
                    marked, other = self.nights(first, 2)
                    [mark] = [r for r in first.catalog.list(location="second") if r.name == marked]
                    first.preserve(mark.artifact_id, reason="keep", actor="test")
                    first.close()
                    scheduler = self.make({"full": {**full, "remote_keep": 1}, "targets": change(two)})
                    token, _, plan = scheduler.plan()
                    self.assertNotIn(marked, [item.record.name for item in plan.items])
                    self.assertTrue(scheduler.apply(token).complete)
                    [last] = self.nights(scheduler, 1)
                    away = r"\\nas.example.test\s\box\full" + "\\"
                    left = {path.removeprefix(away) for path in client.files if path.startswith(away)}
                    self.assertEqual(left, {Path(marked).name, Path(last).name})  # The unmarked one rotated.
                    self.assertEqual([r.name for r in scheduler.catalog.list(location="local")], [last])
                    [row] = [a for a in scheduler.library()["artifacts"] if a["location"] == "away" and a["kept_elsewhere"]]
                    self.assertEqual((row["created_at"], row["preserved"]), (service._iso(mark.created_at), False))

                    scheduler.unpreserve(mark.artifact_id, actor="test")  # Its destination may be off or gone.
                    last = self.nights(scheduler, 2)[-1]
                    self.assertNotIn(marked, [r.name for r in scheduler.catalog.list(location="away")])
                    self.assertEqual({path.removeprefix(away) for path in client.files if path.startswith(away)}, {Path(last).name})
                    self.assertTrue(scheduler.library()["grooming"]["ok"])
                    scheduler.close()

    def test_a_mark_between_the_preview_and_the_deletion_counts(self) -> None:
        for late in (False, True):
            with self.subTest(late=late), tempfile.TemporaryDirectory(dir=self.root) as case:
                self.reset(case)
                self.opener = self.open_target = lambda settings: contextlib.nullcontext(
                    transport.LocalDirectoryTarget(self.away / settings.target_id))
                away = {**TARGET, "target_id": "away", "root": "/unused-away"}
                rows = [away, {**TARGET, "root": "/unused-nas"}]
                full = {"enabled": True, "local_keep": 1, "remote_keep": 5}
                first = self.make({"full": full, "targets": rows})
                old, _ = self.nights(first, 2)
                first.close()
                scheduler = self.make({"full": {**full, "remote_keep": 1}, "targets": rows})
                token, _, plan = scheduler.plan()
                self.assertEqual({item.record.name for item in plan.items}, {old})
                [mark] = [r for r in scheduler.catalog.list(location="nas") if r.name == old]
                claim = scheduler.catalog.claim_deletion

                def keep() -> None:
                    scheduler.preserve(mark.artifact_id, reason="keep", actor="test")

                def claimed(*args, **kwargs):  # The last moment before the deletion.
                    if not scheduler.catalog.get(mark.artifact_id).preserved:
                        keep()
                    return claim(*args, **kwargs)

                if late:
                    with mock.patch.object(scheduler.catalog, "claim_deletion", claimed):
                        result = scheduler.apply(token)
                else:
                    keep()
                    result = scheduler.apply(token)
                self.assertEqual(result.deleted, ())
                self.assertEqual(scheduler.catalog.claimed_deletions(), [])
                for target in ("away", "nas"):
                    self.assertTrue((self.away / target / old).is_file())

    def test_marks_that_do_not_count_at_a_destination(self) -> None:
        self.opener = self.open_target
        full = {"enabled": True, "local_keep": 5, "remote_keep": 1}
        scheduler = self.make({"full": full, "targets": [TARGET]})
        self.nights(scheduler, 1)
        [local] = scheduler.catalog.list(location="local")
        scheduler.preserve(local.artifact_id, reason="keep", actor="test")
        # The same name at a destination that is gone, but other bytes.
        scheduler.catalog.add(replace(local, artifact_id="f" * 32, location="gone", sha256="0" * 64, preserved=True,
                                      preserve_reason="keep", preserved_by="test"))
        # The app's own mark after an upload it could not confirm. A flaky destination must not fill a good one.
        scheduler.catalog.add(replace(local, artifact_id="e" * 32, location="flaky", preserved=True,
                                      preserve_reason="uncertain", preserved_by=service.APP_KEEP_ACTOR))
        [last] = self.nights(scheduler, 1)
        self.assertEqual([r.name for r in scheduler.catalog.list(location="nas")], [last])

    def test_other_servers_with_the_same_share_name_still_rotate(self) -> None:
        clients = {445: _SmbClient(), 1445: _SmbClient()}
        smb = {"provider": "smb", "hostname": "nas.example.test", "share": "s", "root": "box"}
        rows = [{**smb, "target_id": "away"}, {**smb, "target_id": "second", "port": 1445}]
        full = {"enabled": True, "local_keep": 1, "remote_keep": 1}

        def opened(settings):
            sys.modules["smbclient"] = clients[settings.effective_port or 445]
            return transport.open_target(settings)

        self.open_target = opened
        with mock.patch.dict(sys.modules, {"smbclient": clients[445]}):
            first = self.make({"full": full, "targets": rows})
            before = self.nights(first, 1)
            first.close()
            scheduler = self.make({"full": full, "targets": [rows[0], {**rows[1], "enabled": False}]})
            last = self.nights(scheduler, 3)[-1]
        for port, name in ((445, last), (1445, before[0])):
            self.assertEqual([path.split("\\")[-1] for path in clients[port].files], [Path(name).name])

    def test_sftp_without_a_listing_notes_a_missing_copy_the_night_after(self) -> None:
        folder = type("Folder", (_SftpFolder,), {
            "root": self.away, "list_folder": lambda self, path: paramiko.SFTP_PERMISSION_DENIED})
        server = self.enterContext(sftp_stall_server.StallingSftpServer(stall="request", interface=folder))
        known_hosts, password = self.root / "known_hosts", self.secret("password", sftp_stall_server.PASSWORD)
        server.write_known_hosts(known_hosts)
        self.opener = self.open_target = transport.open_target
        scheduler = self.make({"full": {"enabled": True, "local_keep": 1, "remote_keep": 1}, "targets": [{
            "target_id": "away", "provider": "sftp", "hostname": "127.0.0.1", "port": server.port, "root": "/b",
            "username": sftp_stall_server.USERNAME, "password_file": password, "known_hosts_path": str(known_hosts)}]})
        [gone] = self.nights(scheduler, 1)
        (self.away / "b" / gone).unlink()
        [last] = self.nights(scheduler, 1)
        self.assertTrue(scheduler.library()["grooming"]["ok"])
        self.assertEqual([(r.name, r.verified) for r in scheduler.catalog.list(location="away")], [(gone, False), (last, True)])
        [last] = self.nights(scheduler, 1)
        self.assertEqual([r.name for r in scheduler.catalog.list(location="away")], [last])

    def test_a_missing_old_copy_raises_no_alarm_after_a_settings_backup(self) -> None:
        """Settings backups don't read fulls again, so they must not call this one damaged."""
        for hours in (1, 24):  # Between the fulls: the missing one is under or over the day of grace.
            with self.subTest(hours=hours), tempfile.TemporaryDirectory(dir=self.root) as case:
                self.reset(case)
                self.opener = self.open_target = transport.open_target
                scheduler = self.make({"config": {"enabled": True}, "full": {"enabled": True, "local_keep": 1, "remote_keep": 1},
                                       "targets": [{**TARGET, "target_id": "away", "root": str(self.away)}]})
                old = scheduler.run_now("full").name
                (self.away / old).unlink()
                self.now += timedelta(hours=hours)
                last = scheduler.run_now("full").name
                self.assertEqual([(r.name, r.verified) for r in scheduler.catalog.list(backup_class="full", location="away")],
                                 [(old, False), (last, True)])
                for _ in range(3):
                    self.now += timedelta(hours=10)
                    scheduler.run_now("config")
                    grooming = scheduler.library()["grooming"]
                    self.assertEqual((grooming["ok"], grooming["detail"], grooming["failed_locations"]), (True, None, {}))
                last = scheduler.run_now("full").name
                self.assertEqual([r.name for r in scheduler.catalog.list(backup_class="full", location="away")], [last])
                scheduler.close()

    def test_damaged_recent_full_stays_yellow_until_verified_or_replaced(self) -> None:
        from app.services.backup_health import backup_archive_problems

        def health() -> list[str]:
            with mock.patch.dict(os.environ, {"BACKUP_ARCHIVE_STATUS_FILE": str(self._paths.status_file)}, clear=True):
                return backup_archive_problems(self._paths.status_file, now=self.now)

        first = self.make({"config": {"enabled": True}, "full": {"enabled": True, "local_keep": 2}})
        self.nights(first, 2)
        first.close()
        scheduler = self.make({"config": {"enabled": True}, "full": {"enabled": True, "local_keep": 1}})
        _, full2 = scheduler.catalog.list(backup_class="full", location="local")
        full2_path = self._paths.local_dir / full2.name
        good_bytes = full2_path.read_bytes()

        # Clean-up finds the recent FULL damaged while an older good FULL still exists.
        full2_path.write_bytes(b"X" * len(good_bytes))
        scheduler.apply(scheduler.plan()[0])
        note = "1 of the copies it kept failed the size and SHA-256 check and was marked unverified."
        findings = scheduler.health_findings()
        self.assertEqual([(f.code, f.tone) for f in findings], [("damaged_recent_full", "warning")])
        self.assertEqual(health(), [findings[0].message])
        self.assertEqual(scheduler.library()["grooming"]["detail"], note)

        # The last clean-up report is historical. Current health survives another run.
        scheduler.apply(scheduler.plan()[0])
        scheduler.run_now("config")
        self.assertEqual(health(), [findings[0].message])
        self.assertEqual(scheduler.library()["warnings"], health())
        full2_path.write_bytes(good_bytes)
        self.assertTrue(scheduler.verify(full2.artifact_id)["ok"])
        self.assertEqual(health(), [])
        self.assertEqual(scheduler.library()["grooming"]["detail"], note)
        full2_path.unlink()
        self.assertFalse(scheduler.verify(full2.artifact_id)["ok"])
        self.assertEqual(health(), [])
        full2_path.write_bytes(b"Y" * len(good_bytes))
        self.assertFalse(scheduler.verify(full2.artifact_id)["ok"])
        self.assertEqual(health(), [findings[0].message])
        self.now += timedelta(hours=1)
        scheduler.run_now("full")
        self.assertEqual(health(), [])

    def test_a_share_that_is_empty_from_the_first_deletion_on_forgets_nothing(self) -> None:
        """One old copy is really gone. The share empties after that is noticed, until the next night."""
        self.opener = self.open_target = transport.open_target
        delete, hidden = transport.LocalDirectoryTarget.delete, self.root / "hidden"
        full = {"enabled": True, "local_keep": 1, "remote_keep": 5}
        away = [{**TARGET, "target_id": "away", "root": str(self.away)}]
        first = self.make({"full": full, "targets": away})
        gone, old, _ = self.nights(first, 3)
        first.close()
        scheduler = self.make({"full": {**full, "remote_keep": 1}, "targets": away})
        (self.away / gone).unlink()

        def emptied(target, name, **kwargs):
            found = delete(target, name, **kwargs)
            if target._root == self.away and not hidden.exists():
                self.away.rename(hidden)
                (self.away / name).parent.mkdir(parents=True)
            return found

        with mock.patch.object(transport.LocalDirectoryTarget, "delete", emptied):
            token, _, plan = scheduler.plan()
            self.assertEqual({item.record.name for item in plan.items if item.record.location == "away"}, {gone, old})
            self.assertEqual(scheduler.apply(token).already_missing, ())
        self.assertEqual({r.name for r in scheduler.catalog.list(location="away")} & {gone, old}, {gone, old})
        self.assertTrue((hidden / old).is_file())
        shutil.rmtree(self.away)
        hidden.rename(self.away)
        [last] = self.nights(scheduler, 1)
        [last] = self.nights(scheduler, 1)
        # Back again, the old copy passed its check and was really deleted. The other one was gone two nights in a row.
        self.assertEqual([r.name for r in scheduler.catalog.list(location="away")], [last])
        self.assertEqual(self.folder_files(self.away)(), [last])
        reasons = {t.record.name: t.reason for t in scheduler.catalog.tombstones(location="away")}
        self.assertIn("already missing", reasons[gone])
        self.assertNotIn("already missing", reasons[old])

    def test_remount_while_the_next_destination_is_read(self):
        self.open_target = transport.open_target
        other = self.root / "other"
        scheduler = self.make({
            "full": {"enabled": True, "local_keep": 1, "remote_keep": 1},
            "targets": [{**TARGET, "target_id": "away", "root": str(self.away)}, {**TARGET, "root": str(other)}],
        })
        scheduler.run_now("full")
        get = transport.LocalDirectoryTarget.get
        mounts = []

        def read(target, name, *args, **kwargs):
            result = get(target, name, *args, **kwargs)
            if target._root == other:
                mounts.append(self.away.rename(self.root / f"old-{len(mounts)}"))
                shutil.copytree(mounts[-1], self.away)
                if len(mounts) == 4:
                    (self.away / name).unlink()
            return result

        with mock.patch.object(transport.LocalDirectoryTarget, "get", read):
            for turn in range(1, 5):
                self.now += timedelta(days=1)
                previous = scheduler.catalog.list(location="away")[0]
                scheduler.run_now("full")
                self.assertEqual(len(mounts), turn)
                self.assertEqual((self.away / previous.name).exists(), turn == 4)
                self.assertEqual(scheduler.library()["grooming"]["ok"], turn != 4)
                for location in ("local", "nas"):
                    self.assertEqual(len(scheduler.catalog.list(location=location)), 1)

    def test_folder_error_only_stops_its_own_destination(self):
        target = transport.LocalDirectoryTarget(self.away)
        self.opener = lambda settings: contextlib.nullcontext(target)
        changed = mock.patch.object(target, "_delete", side_effect=transport.ArchiveTransportError("Folder changed."))
        self.check({"provider": "filesystem", "root": str(self.away)}, changed.start, changed.stop,
                   self.folder_files(self.away), "Folder changed.")

    def test_mounted_share(self) -> None:
        target = transport.LocalDirectoryTarget(self.away, provider="nfs")
        self.opener = lambda settings: contextlib.nullcontext(target)
        stale = mock.patch.object(target, "_delete", side_effect=OSError(errno.ESTALE, "Stale file handle"))
        self.check(
            {"provider": "nfs", "hostname": "nas.example.test", "export_path": "/export", "root": "b"},
            stale.start, stale.stop, self.folder_files(self.away), "nfs archive location is unavailable.",
        )


class DeleteAnswerTests(transport_fixtures._TempCase):
    """An answer about one file is still no lost connection."""

    def test_sftp_refusal(self) -> None:
        folder = type("Folder", (_SftpFolder,), {"root": self.tmp / "away", "refuse_delete": True})
        folder.root.mkdir()
        with sftp_stall_server.StallingSftpServer(stall="request", interface=folder) as server:
            server.write_known_hosts(self.tmp / "known_hosts")
            settings = ArchiveTargetSettings(
                target_id="away", provider="sftp", root="/b", hostname="127.0.0.1", port=server.port,
                username=sftp_stall_server.USERNAME, password_file=self.secret("pw", sftp_stall_server.PASSWORD),
                known_hosts_path=str(self.tmp / "known_hosts"),
            )
            with transport.open_target(settings) as target:
                target.put(self.source(b"x"), "a.bin")
                with self.assertRaises(OSError) as caught:
                    target.delete("a.bin")
                self.assertNotIsInstance(caught.exception, ConnectionError)
                folder.refuse_delete = False
                target.delete("a.bin")
                self.assertIs(target.delete("a.bin"), False)  # already gone

    def test_smb_refusal(self) -> None:
        client = _SmbClient()
        client.failure = lambda _client, path: SMBOSError(0xC0000022, path)
        with mock.patch.dict(sys.modules, {"smbclient": client}):
            settings = ArchiveTargetSettings(
                target_id="away", provider="smb", root="b", hostname="nas.example.test", share="s"
            )
            with transport.open_target(settings) as target:
                with self.assertRaises(SMBOSError):
                    target.delete("a.bin")
                client.failure = None
                self.assertIs(target.delete("a.bin"), False)  # already gone

    def test_ftp_signs_in_again_after_421(self) -> None:
        root = self.tmp / "away"
        server = retention_fixtures._MiniFtpServer(root)
        self.addCleanup(server.close)
        settings = ArchiveTargetSettings(
            target_id="away", provider="ftp", root="/b", hostname="127.0.0.1", port=server.port, username="u"
        )
        with transport.open_target(settings) as target:
            target.put(self.source(b"x"), "a.bin")
            server.end_session_on["RETR"] = b"421 Timeout.\r\n"
            with self.assertRaises(transport.ftplib.error_temp):
                target.get("a.bin", self.tmp / "out")
            server.end_session_on.clear()
            self.assertEqual(target.get("a.bin", self.tmp / "out")[0], 1)
            target.delete("a.bin")
        self.assertEqual(list((root / "b").iterdir()), [])


def _other_disk() -> bool:
    return os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) and len(
        {os.stat(path).st_dev for path in ("/dev/shm", "/")}
    ) == 2 and os.stat("/dev/shm").st_dev != os.stat(tempfile.gettempdir()).st_dev


@unittest.skipUnless(_other_disk(), "needs /dev/shm on a filesystem of its own")
class UnmountedDiskTests(SchedulerTestBase):
    """A link to /dev/shm stands for the mounted disk, a plain folder for what is left without it."""

    def setUp(self) -> None:
        super().setUp()
        self.folder = self.root / "usb"
        self.disk = self.new_disk()

    def new_disk(self) -> Path:
        disk = Path(tempfile.mkdtemp(prefix="jbod-target-", dir="/dev/shm"))
        self.addCleanup(shutil.rmtree, disk, True)
        return disk

    def mount(self, disk: Path | None) -> None:
        if self.folder.is_symlink():
            self.folder.unlink()
        elif self.folder.exists():
            shutil.rmtree(self.folder)
        if disk is None:
            self.folder.mkdir()
        else:
            self.folder.symlink_to(disk, target_is_directory=True)

    def open_target(self, settings):
        return contextlib.nullcontext(transport.LocalDirectoryTarget(Path(settings.root)))

    def night(self, scheduler) -> str:
        self.now += timedelta(days=1)
        return scheduler.run_now("full").name

    def start(self, folder: str = "jbod"):
        return self.make({
            "full": {"enabled": True, "local_keep": 2, "remote_keep": 2},
            "targets": [{**TARGET, "root": str(self.folder / folder)}],
        })

    def files(self, root: Path) -> list[str]:
        return sorted(path.name for path in root.rglob("jbod-*"))

    def test_copying_and_clean_up_stop_until_the_disk_is_back(self) -> None:
        self.mount(self.disk)
        scheduler = self.start()
        for _ in range(3):
            self.night(scheduler)
        kept = self.files(self.disk)
        self.assertEqual(len(kept), 2)

        self.mount(None)
        for _ in range(3):
            self.night(scheduler)
        self.assertEqual(self.files(self.folder), [], "a copy went to the app's own disk")
        library = scheduler.library()
        self.assertIn("isn't mounted", library["targets"][0]["last_run"]["detail"])
        self.assertLess(len(library["targets"][0]["last_run"]["detail"]), 300)
        self.assertEqual([r.verified for r in scheduler.catalog.list(location="nas")], [True, True])
        self.assertEqual(len(scheduler.catalog.list(location="local")), 2)
        self.assertFalse(scheduler.test_target("nas")["ok"])

        scheduler.close()
        self.mount(self.disk)
        scheduler = self.start()  # the record outlives a restart
        self.night(scheduler)
        self.assertEqual(self.files(self.disk)[0], kept[1])
        self.assertEqual(len(self.files(self.disk)), 2)
        self.assertTrue(scheduler.library()["targets"][0]["last_run"]["ok"])

    def test_healthz_keeps_the_unmounted_disk_advice_inside_short_detail(self) -> None:
        from app.services.backup_health import backup_archive_problems

        self.mount(self.disk)
        scheduler = self.start()
        self.night(scheduler)
        self.mount(None)
        self.night(scheduler)
        with mock.patch.dict(os.environ, {"BACKUP_ARCHIVE_STATUS_FILE": str(self._paths.status_file)}, clear=True):
            problems = backup_archive_problems(self._paths.status_file, now=self.now)
        self.assertEqual(len(problems), 1)
        self.assertNotIn("…", problems[0])
        self.assertIn("isn't mounted", problems[0])
        self.assertIn("Mount the disk and restart the backup container", problems[0])
        self.assertIn("change the folder", problems[0])

    def test_a_new_empty_disk_and_another_folder_go_on_working(self) -> None:
        self.mount(self.disk)
        self.night(self.start())
        replacement = self.new_disk()
        self.mount(replacement)
        scheduler = self.start()
        name = self.night(scheduler)
        self.assertEqual(self.files(replacement), [Path(name).name])
        self.mount(None)
        name = self.night(self.start("on-purpose"))
        self.assertEqual(self.files(self.folder), [Path(name).name])

    def test_a_folder_that_was_always_on_the_apps_disk_works_as_before(self) -> None:
        self.mount(None)
        scheduler = self.start()
        for _ in range(3):
            self.night(scheduler)
        self.assertEqual(len(self.files(self.folder)), 2)
        self.assertFalse((self._paths.state_dir / "target-disks.json").exists())

    def test_a_damaged_record_never_stops_a_backup(self) -> None:
        self.mount(self.disk)
        self.night(self.start())
        record = self._paths.state_dir / "target-disks.json"
        self.assertEqual(json.loads(record.read_text()), {"nas": str(self.folder / "jbod")})
        for damage in ("{", "[]"):
            record.write_text(damage)
            scheduler = self.start()
            self.night(scheduler)
            self.assertTrue(scheduler.library()["targets"][0]["last_run"]["ok"])
            self.assertEqual(json.loads(record.read_text()), {"nas": str(self.folder / "jbod")})

    def test_two_targets_recorded_at_the_same_moment_both_stay(self) -> None:
        disks = TargetDisks(self.root)
        load, other = disks._load, [str(self.disk), "other"]

        def load_then_other_saves() -> dict[str, str]:
            seen = load()
            if other:
                root, target_id = other
                other.clear()
                disks.require_folder(root, target_id)
            return seen

        with mock.patch.object(disks, "_load", load_then_other_saves):
            disks.require_folder(str(self.disk), "nas")
        self.assertEqual(load(), {"nas": str(self.disk), "other": str(self.disk)})


class FailedFullCopyTests(SchedulerTestBase):
    def test_only_a_full_clears_the_failed_copy_of_a_full(self) -> None:
        from app.services.backup_health import backup_archive_problems

        policy = {"config": {"enabled": True}, "full": {"enabled": True}, "targets": [TARGET]}

        def failed_after(scheduler, backup_class: str, *, reachable: bool) -> bool:
            self.now += timedelta(minutes=5)
            self.broken_targets = set() if reachable else {"nas"}
            scheduler.run_now(backup_class)
            problems = backup_archive_problems(self._paths.status_file, now=self.now)
            self.assertEqual(scheduler.library()["targets"][0]["last_run"]["ok"], not problems)
            return bool(problems)

        scheduler = self.make(policy)
        self.assertTrue(failed_after(scheduler, "config", reachable=False))
        self.assertFalse(failed_after(scheduler, "config", reachable=True))
        self.assertTrue(failed_after(scheduler, "full", reachable=False))
        self.assertTrue(failed_after(scheduler, "config", reachable=True))
        scheduler = self.make(policy)
        self.assertTrue(failed_after(scheduler, "config", reachable=True), "a restart forgot the FULL")
        self.assertFalse(failed_after(scheduler, "full", reachable=True))

        # An earlier release didn't write which backup failed. It counts as a FULL.
        for failed in ("full", "config"):
            for scheduled in (True, False):
                with self.subTest(failed=failed, scheduled=scheduled):
                    failed_after(scheduler, "full", reachable=True)
                    failed_after(scheduler, failed, reachable=False)
                    status = json.loads(self._paths.status_file.read_text(encoding="utf-8"))
                    del status["targets"]["nas"]["backup_class"]
                    self._paths.status_file.write_text(json.dumps(status), encoding="utf-8")
                    scheduler = self.make({**policy, "full": {"enabled": scheduled}})
                    self.assertTrue(failed_after(scheduler, "config", reachable=True))
                    self.assertFalse(failed_after(scheduler, "full", reachable=True))


if __name__ == "__main__":
    unittest.main()
