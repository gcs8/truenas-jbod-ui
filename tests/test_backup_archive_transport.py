"""Backup archive transport: filesystem end to end, other providers against fakes.

No real network and no real mounts: FTP, SFTP, SMB, and S3 use in-memory fakes
of the client libraries, and NFS stubs mount/umount/ismount while writing to a
real temporary directory that stands in for the mounted export.
"""

from __future__ import annotations

import contextlib
import errno
import ftplib
import hashlib
import io
import os
import posixpath
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import paramiko

from history_service.backup_archive import transport
from history_service.backup_archive.settings import (
    ArchiveConfigError,
    ArchiveTargetSettings,
    read_secret_file,
)
from history_service.backup_archive.transport import (
    ArchivePublicationUncertainError,
    ArchiveTarget,
    ArchiveTransportError,
    ArchiveVerificationError,
    DependencyMissingError,
    NfsUnmountError,
    RemoteObject,
    StoredObject,
    open_target,
    transport_encrypted,
    validate_object_name,
)
from tests import sftp_stall_server


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _UploadReadback(io.RawIOBase):
    """Finite, read-on-demand peer; no large response is preallocated."""

    def __init__(self, case, size, kind):
        super().__init__()
        self.case, self.kind = case, kind
        self.remaining = size + {"short": -1, "excess": 4 * transport.CHUNK_SIZE}.get(kind, 0)
        self.consumed = 0

    def prefetch(self, size=None, max_concurrent_requests=None):
        self.case.assertEqual(max_concurrent_requests, transport.SFTP_PREFETCH_MAX_REQUESTS)

    def read(self, amount=-1):
        self.case.assertGreater(amount, 0)
        self.case.assertLessEqual(amount, transport.CHUNK_SIZE)
        if self.kind == "io":
            raise OSError("synthetic read failure")
        if self.kind == "cancel":
            raise KeyboardInterrupt("synthetic cancellation")
        count = min(amount, self.remaining)
        self.remaining -= count
        self.consumed += count
        return (b"?" if self.kind == "wrong" else b"x") * count


class _TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def secret(self, name: str, value: str, mode: int = 0o600) -> str:
        path = self.tmp / name
        path.write_text(value + "\n", encoding="utf-8")
        os.chmod(path, mode)
        return str(path)

    def source(self, data: bytes, name: str = "backup.tar.zst") -> Path:
        path = self.tmp / "src" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        return path


# --------------------------------------------------------------------------
# Names, settings, secrets
# --------------------------------------------------------------------------


class NameValidationTests(unittest.TestCase):
    def test_accepts_nested_relative_names(self) -> None:
        self.assertEqual(validate_object_name("config/2026/backup-1.tar.zst"), ("config", "2026", "backup-1.tar.zst"))

    def test_rejects_unsafe_names(self) -> None:
        for name in [
            "",
            "/etc/passwd",
            "../escape",
            "a/../b",
            "a/./b",
            "a//b",
            "a\\b",
            "nul\x00byte",
            ".hidden",
            "space name",
            "x" * 2000,
            "file.partial",
            "/".join(["d"] * 20),
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_object_name(name)


class SettingsTests(_TempCase):
    def test_inline_credentials_are_rejected(self) -> None:
        for key in ["password", "secret_access_key", "access_key_id"]:
            with self.subTest(key=key), self.assertRaisesRegex(ArchiveConfigError, "_file"):
                ArchiveTargetSettings.from_mapping(
                    {"target_id": "t1", "provider": "ftp", "root": "backups", "hostname": "ftp.example.test", key: "x"}
                )

    def test_unknown_setting_is_rejected(self) -> None:
        with self.assertRaisesRegex(ArchiveConfigError, "Unknown"):
            ArchiveTargetSettings.from_mapping({"target_id": "t1", "provider": "filesystem", "root": "/b", "bogus": 1})

    def test_root_must_be_app_owned_directory(self) -> None:
        for root in ["", "/", "../x", "a/../b", "a\\b"]:
            with self.subTest(root=root), self.assertRaises(ArchiveConfigError):
                ArchiveTargetSettings(target_id="t1", provider="filesystem", root=root)

    def test_provider_specific_requirements(self) -> None:
        with self.assertRaisesRegex(ArchiveConfigError, "known_hosts"):
            ArchiveTargetSettings(
                target_id="t", provider="sftp", root="b", hostname="h.example.test", username="u", password_file="/p"
            )
        with self.assertRaisesRegex(ArchiveConfigError, "export path"):
            ArchiveTargetSettings(target_id="t", provider="nfs", root="b", hostname="h.example.test", export_path="rel")
        with self.assertRaisesRegex(ArchiveConfigError, "mount options"):
            ArchiveTargetSettings(
                target_id="t",
                provider="nfs",
                root="b",
                hostname="h.example.test",
                export_path="/export",
                mount_options="vers=4; rm -rf /",
            )
        with self.assertRaisesRegex(ArchiveConfigError, "S3"):
            ArchiveTargetSettings(target_id="t", provider="s3", root="b", bucket="bucket-one")
        with self.assertRaisesRegex(ArchiveConfigError, "Unsupported"):
            ArchiveTargetSettings(target_id="t", provider="scp", root="b", hostname="h.example.test")

    def test_repr_omits_secret_paths(self) -> None:
        settings = ArchiveTargetSettings(
            target_id="t", provider="ftp", root="b", hostname="ftp.example.test", password_file="/run/secrets/ftp-pass"
        )
        self.assertNotIn("ftp-pass", repr(settings))

    def test_read_secret_file_requires_private_regular_file(self) -> None:
        good = self.secret("good", "s3cret")
        self.assertEqual(read_secret_file(good, "password"), "s3cret")
        loose = self.secret("loose", "s3cret", mode=0o644)
        with self.assertRaisesRegex(ArchiveConfigError, "private regular file"):
            read_secret_file(loose, "password")
        link = self.tmp / "link"
        link.symlink_to(good)
        with self.assertRaisesRegex(ArchiveConfigError, "private regular file"):
            read_secret_file(str(link), "password")
        with self.assertRaisesRegex(ArchiveConfigError, "private regular file"):
            read_secret_file(str(self.tmp), "password")
        empty = self.secret("empty", "")
        with self.assertRaisesRegex(ArchiveConfigError, "empty"):
            read_secret_file(empty, "password")

    def test_secret_value_never_in_error_message(self) -> None:
        loose = self.secret("loose", "TOPSECRETVALUE", mode=0o640)
        with self.assertRaises(ArchiveConfigError) as caught:
            read_secret_file(loose, "password")
        self.assertNotIn("TOPSECRETVALUE", str(caught.exception))

    def test_transport_encrypted_labels(self) -> None:
        def make(**kw):
            return ArchiveTargetSettings(target_id="t", root="b", **kw)

        self.assertFalse(transport_encrypted(make(provider="ftp", hostname="h.example.test")))
        self.assertTrue(transport_encrypted(make(provider="ftp", hostname="h.example.test", use_tls=True)))
        self.assertTrue(
            transport_encrypted(
                make(provider="sftp", hostname="h.example.test", username="u", password_file="/p", known_hosts_path="/k")
            )
        )
        self.assertFalse(transport_encrypted(make(provider="smb", hostname="h.example.test", share="s")))
        self.assertTrue(transport_encrypted(make(provider="smb", hostname="h.example.test", share="s", smb_encrypt=True)))
        self.assertFalse(transport_encrypted(make(provider="nfs", hostname="h.example.test", export_path="/e")))
        self.assertTrue(
            transport_encrypted(
                make(provider="nfs", hostname="h.example.test", export_path="/e", mount_options="vers=4.2,sec=krb5p")
            )
        )
        s3 = {"bucket": "bucket-one", "access_key_id_file": "/a", "secret_access_key_file": "/b"}
        self.assertTrue(transport_encrypted(make(provider="s3", **s3)))
        self.assertFalse(transport_encrypted(make(provider="s3", endpoint_url="http://minio.example.test", **s3)))

    def test_boolean_settings_require_actual_bools(self) -> None:
        base_by_field = {
            "use_tls": {"provider": "ftp", "root": "b", "hostname": "ftp.example.test"},
            "trust_on_first_use": {
                "provider": "sftp",
                "root": "b",
                "hostname": "sftp.example.test",
                "username": "backup",
                "known_hosts_path": "/k",
                "password_file": "/p",
            },
            "smb_encrypt": {"provider": "smb", "root": "b", "hostname": "smb.example.test", "share": "backups"},
        }
        for field_name, base in base_by_field.items():
            normalized = ArchiveTargetSettings.from_mapping({"target_id": "t", **base, field_name: None})
            self.assertFalse(getattr(normalized, field_name))
            for bad in ("false", "true", 0, 1, ["false"]):
                with self.subTest(field=field_name, value=bad), self.assertRaises(ArchiveConfigError):
                    ArchiveTargetSettings(target_id="t", **{**base, field_name: bad})

    def test_string_settings_reject_non_string_values(self) -> None:
        cases = [
            {"target_id": 123, "provider": "filesystem", "root": "/b"},
            {"target_id": "t", "provider": ["filesystem"], "root": "/b"},
            {"target_id": "t", "provider": "filesystem", "root": 123},
            {"target_id": "t", "provider": "filesystem", "root": None},
            {"target_id": "t", "provider": "ftp", "root": "b", "hostname": 123},
            {"target_id": "t", "provider": "nfs", "root": "b", "hostname": "nfs.example.test", "export_path": 123},
            {
                "target_id": "t",
                "provider": "nfs",
                "root": "b",
                "hostname": "nfs.example.test",
                "export_path": "/export",
                "mount_parent": 123,
            },
            {
                "target_id": "t",
                "provider": "nfs",
                "root": "b",
                "hostname": "nfs.example.test",
                "export_path": "/export",
                "mount_options": ["vers=4"],
            },
            {
                "target_id": "t",
                "provider": "s3",
                "root": "b",
                "bucket": "bucket-one",
                "access_key_id_file": "/a",
                "secret_access_key_file": "/b",
                "endpoint_url": 123,
            },
            {
                "target_id": "t",
                "provider": "s3",
                "root": "b",
                "bucket": 2024,
                "access_key_id_file": "/a",
                "secret_access_key_file": "/b",
            },
            {"target_id": "t", "provider": "smb", "root": "b", "hostname": "smb.example.test", "share": 123},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ArchiveConfigError):
                ArchiveTargetSettings(**kwargs)

    def test_port_requires_integer_in_valid_range(self) -> None:
        for raw, expected in ((None, None), (1, 1), (22, 22), ("22", 22), (" 2222 ", 2222), (65535, 65535)):
            with self.subTest(port=raw):
                settings = ArchiveTargetSettings.from_mapping(
                    {"target_id": "t", "provider": "ftp", "root": "b", "hostname": "ftp.example.test", "port": raw}
                )
                self.assertEqual(settings.port, expected)
                self.assertEqual(settings.effective_port, expected or 21)
        for bad in ("", " ", "0", "-1", "22.5", "65536", "abc", True, False, 22.5, 0, -1, 65536, [22]):
            with self.subTest(port=bad), self.assertRaises(ArchiveConfigError):
                ArchiveTargetSettings(
                    target_id="t", provider="ftp", root="b", hostname="ftp.example.test", port=bad
                )

    def test_timeout_seconds_requires_positive_finite_number(self) -> None:
        for good in (1, 0.5, 30.0):
            with self.subTest(timeout=good):
                settings = ArchiveTargetSettings(
                    target_id="t", provider="filesystem", root="/b", timeout_seconds=good
                )
                self.assertEqual(settings.timeout_seconds, good)
        for bad in (float("nan"), float("inf"), float("-inf"), True, False, "30", None, 0, -5.0):
            with self.subTest(timeout=bad), self.assertRaises(ArchiveConfigError):
                ArchiveTargetSettings(
                    target_id="t", provider="filesystem", root="/b", timeout_seconds=bad
                )


# --------------------------------------------------------------------------
# Filesystem: real temp directories end to end
# --------------------------------------------------------------------------


class FilesystemTargetTests(_TempCase):
    def test_publication_rechecks_every_containing_directory_on_fresh_targets(self) -> None:
        for new_root in (False, True):
            for confined in (False, True):
                with self.subTest(new_root=new_root, confined=confined):
                    base = self.tmp / f"{new_root}-{confined}"
                    base.mkdir()
                    root = base / "namespace" / "archive" if new_root else base
                    boundary = base if confined else None
                    leaf = root / "full/nested"
                    expected = [*reversed(leaf.parents), leaf]
                    if confined:
                        expected = expected[expected.index(base):]
                    barriers = []
                    original = os.fsync

                    def synced(fd):
                        info = os.fstat(fd)
                        if stat.S_ISDIR(info.st_mode):
                            # Include ancestors above the fixture, so a confined
                            # mount must prove it never syncs outside the export.
                            for path in [*reversed(leaf.parents), leaf]:
                                meta = path.stat()
                                if (info.st_dev, info.st_ino) == (meta.st_dev, meta.st_ino):
                                    barriers.append(path)
                        return original(fd)

                    for run in range(2):
                        barriers.clear()
                        target = transport.LocalDirectoryTarget(root, confine_to=boundary)
                        with mock.patch.object(os, "fsync", side_effect=synced):
                            stored = target.put(self.source(b"synthetic"), f"full/nested/copy-{run}.enc")
                        self.assertTrue(stored.verified)
                        self.assertEqual(barriers, expected)

    def test_each_first_use_barrier_failure_accounts_for_published_bytes(self) -> None:
        import errno

        for fail_index in range(5):
            for operation in ("open", "fsync"):
                with self.subTest(fail_index=fail_index, operation=operation):
                    base = self.tmp / f"case-{fail_index}-{operation}"
                    base.mkdir()
                    root = base / "namespace/archive"
                    required = [base, base / "namespace", root, root / "full", root / "full/nested"]
                    target = transport.LocalDirectoryTarget(root)
                    original_open, original_sync = os.open, os.fsync
                    attempted = []

                    def opened(path, flags, *args, **kwargs):
                        if flags & os.O_DIRECTORY and Path(path) in required:
                            attempted.append(Path(path))
                            if operation == "open" and Path(path) == required[fail_index]:
                                raise OSError(errno.EIO, "synthetic barrier failure")
                        return original_open(path, flags, *args, **kwargs)

                    def synced(fd):
                        info = os.fstat(fd)
                        failed = required[fail_index].stat()
                        if (operation == "fsync" and stat.S_ISDIR(info.st_mode)
                                and (info.st_dev, info.st_ino) == (failed.st_dev, failed.st_ino)):
                            raise OSError(errno.EIO, "synthetic barrier failure")
                        return original_sync(fd)

                    with mock.patch.object(os, "open", side_effect=opened), mock.patch.object(os, "fsync", side_effect=synced):
                        with self.assertRaises(ArchivePublicationUncertainError) as caught:
                            target.put(self.source(b"synthetic"), "full/nested/first.enc")
                        self.assertEqual(attempted, required[:fail_index + 1])
                        self.assertEqual(caught.exception.stored, StoredObject("full/nested/first.enc", 9, _sha(b"synthetic"), False))
                        # A fresh target must retry the still-failing ancestor,
                        # not reinterpret visible directories as durable ones.
                        target = transport.LocalDirectoryTarget(root)
                        with self.assertRaises(ArchivePublicationUncertainError) as retried:
                            target.put(self.source(b"retry"), "full/nested/uncertain.enc")
                        self.assertFalse(retried.exception.stored.verified)
                        self.assertEqual(attempted, required[:fail_index + 1] * 2)
                    self.assertEqual((root / "full/nested/first.enc").read_bytes(), b"synthetic")
                    self.assertEqual((root / "full/nested/uncertain.enc").read_bytes(), b"retry")
                    self.assertFalse(list((root / "full/nested").glob("*.partial")))
                    # Same-instance recovery also rechecks the complete chain.
                    with mock.patch.object(target, "_fsync_dir", wraps=target._fsync_dir) as sync:
                        self.assertTrue(target.put(self.source(b"retry"), "full/nested/retry.enc").verified)
                    leaf = root / "full/nested"
                    self.assertEqual([call.args[0] for call in sync.call_args_list], [*reversed(leaf.parents), leaf])

    def test_fresh_target_after_readback_rejection_rechecks_containing_barriers(self) -> None:
        import errno

        for fail_index in range(5):
            for operation in ("open", "fsync"):
                with self.subTest(fail_index=fail_index, operation=operation):
                    base = self.tmp / f"rejected-{fail_index}-{operation}"
                    base.mkdir()
                    root = base / "namespace/archive"
                    settings = ArchiveTargetSettings(target_id="local", provider="filesystem", root=str(root))
                    required = [base, base / "namespace", root, root / "full", root / "full/nested"]
                    with open_target(settings) as rejected:
                        with mock.patch.object(transport, "_hash_stream", return_value=(1, "0" * 64)):
                            with self.assertRaises(ArchiveVerificationError):
                                rejected.put(self.source(b"synthetic"), "full/nested/first.enc")
                    self.assertEqual(list((root / "full/nested").iterdir()), [])
                    original_open, original_sync = os.open, os.fsync
                    attempted = []

                    def opened(path, flags, *args, **kwargs):
                        if flags & os.O_DIRECTORY and Path(path) in required:
                            attempted.append(Path(path))
                            if operation == "open" and Path(path) == required[fail_index]:
                                raise OSError(errno.EIO, "synthetic barrier failure")
                        return original_open(path, flags, *args, **kwargs)

                    def synced(fd):
                        info, failed = os.fstat(fd), required[fail_index].stat()
                        if (operation == "fsync" and stat.S_ISDIR(info.st_mode)
                                and (info.st_dev, info.st_ino) == (failed.st_dev, failed.st_ino)):
                            raise OSError(errno.EIO, "synthetic barrier failure")
                        return original_sync(fd)

                    # Keep the same fault active across two genuinely fresh connections.
                    with mock.patch.object(os, "open", side_effect=opened), mock.patch.object(os, "fsync", side_effect=synced):
                        for run in range(2):
                            with open_target(settings) as retry:
                                self.assertIsNot(retry, rejected)
                                with self.assertRaises(ArchivePublicationUncertainError) as caught:
                                    retry.put(self.source(b"retry"), f"full/nested/retry-{run}.enc")
                            self.assertFalse(caught.exception.stored.verified)
                            self.assertEqual((root / caught.exception.stored.name).read_bytes(), b"retry")
                            self.assertEqual(attempted, required[:fail_index + 1] * (run + 1))
                    # No process-local memory is needed when the barrier recovers.
                    with open_target(settings) as recovered:
                        assert isinstance(recovered, transport.LocalDirectoryTarget)
                        with mock.patch.object(recovered, "_fsync_dir", wraps=recovered._fsync_dir) as sync:
                            self.assertTrue(recovered.put(self.source(b"recovered"), "full/nested/recovered.enc").verified)
                    self.assertEqual([call.args[0] for call in sync.call_args_list if call.args[0] in required], required)
                    self.assertEqual(sorted(p.name for p in (root / "full/nested").iterdir()),
                                     ["recovered.enc", "retry-0.enc", "retry-1.enc"])

    def test_local_upload_readback_rejects_excess_before_publication(self) -> None:
        root = self.tmp / "local-readback"
        root.mkdir()
        target = transport.LocalDirectoryTarget(root)
        body = _UploadReadback(self, 7, "excess")
        with mock.patch("history_service.backup_archive.transport.open", return_value=body):
            with self.assertRaises(ArchiveVerificationError):
                target.put(self.source(b"x" * 7), "first.enc")
        self.assertTrue(body.closed)
        self.assertLessEqual(body.consumed, 7 + transport.CHUNK_SIZE)
        self.assertEqual(list(root.iterdir()), [])

    def test_directory_persistence_errors_refuse_publication(self) -> None:
        import errno

        for operation in ("open", "fsync"):
            # No documented weaker barrier policy: unsupported is also a refusal.
            for error in (errno.EIO, errno.EINVAL, errno.ENOTSUP):
                with self.subTest(operation=operation, error=error):
                    root = self.tmp / f"target-{operation}-{error}"
                    root.mkdir()
                    target = transport.LocalDirectoryTarget(root)
                    original_open, original_fsync = os.open, os.fsync

                    def opened(path, flags, *args, **kwargs):
                        if operation == "open" and Path(path) == root and flags & os.O_DIRECTORY:
                            raise OSError(error, "synthetic directory barrier failure")
                        return original_open(path, flags, *args, **kwargs)

                    def synced(fd):
                        if operation == "fsync" and stat.S_ISDIR(os.fstat(fd).st_mode):
                            raise OSError(error, "synthetic directory barrier failure")
                        return original_fsync(fd)

                    with mock.patch.object(os, "open", side_effect=opened), mock.patch.object(os, "fsync", side_effect=synced):
                        with self.assertRaises(ArchivePublicationUncertainError) as caught:
                            target.put(self.source(b"synthetic archive"), "copy.enc")
                    cause = caught.exception.__cause__
                    self.assertIsInstance(cause, OSError)
                    assert isinstance(cause, OSError)
                    self.assertEqual(cause.errno, error)
                    self.assertEqual(caught.exception.stored.name, "copy.enc")
                    self.assertFalse(caught.exception.stored.verified)
                    self.assertEqual((root / "copy.enc").read_bytes(), b"synthetic archive")
                    self.assertFalse((root / "copy.enc.partial").exists())
                    self.assertTrue(target.put(self.source(b"retry"), "retry.enc").verified)

    def settings(self) -> ArchiveTargetSettings:
        return ArchiveTargetSettings(target_id="local", provider="filesystem", root=str(self.tmp / "archive"))

    def test_changed_folder_stops_this_connection_only(self) -> None:
        for provider in ("nfs", "filesystem"):
            with self.subTest(provider=provider):
                base = self.tmp / provider
                base.mkdir()
                root = base / "copies"
                local = base / "local"
                local.mkdir()
                source = local / "saved.tar"
                source.write_bytes(b"keep")
                options = {"provider": provider, "confine_to": base if provider == "nfs" else None}
                target = transport.LocalDirectoryTarget(root, **options)
                target.put(source, source.name)
                root.rename(base / "previous")
                root.symlink_to(local, target_is_directory=True)
                for action in (target.list, lambda: target.put(source, "new.tar"), lambda: target.delete(source.name)):
                    with self.subTest(action=action), self.assertRaisesRegex(ArchiveTransportError, "folder"):
                        action()
                self.assertEqual(list(local.iterdir()), [source])
                self.assertEqual(source.read_bytes(), b"keep")
                root.unlink()
                root.mkdir()
                self.assertEqual(target.list(), [])
                self.assertTrue(target.put(source, source.name).verified)

    def test_opened_mount_and_folder_names_are_used_as_they_are(self):
        root = self.tmp / "my folder "
        root.mkdir()
        (root / "existing").write_bytes(b"old")
        original = os.lstat

        def idle(path, **kwargs):
            return original(self.tmp) if path in (root, str(root)) else original(path, **kwargs)

        for suffix in ("/", "/."):
            settings = ArchiveTargetSettings(target_id="nas", provider="filesystem", root=str(root) + suffix)
            with self.subTest(suffix=suffix), mock.patch.object(os, "lstat", idle), open_target(settings) as target:
                self.assertIn("existing", [obj.name for obj in target.list()])
                target.put(self.source(b"new"), "saved")
                self.assertEqual((root / "saved").read_bytes(), b"new")
                self.assertFalse((self.tmp / "my folder").exists())

    def test_upload_and_delete_recheck_the_containing_folder(self):
        root = self.tmp / "archive"
        source = self.source(b"local")
        for action in ("put", "delete"):
            parent = root / action
            parent.mkdir(parents=True)
            (parent / "old").write_bytes(b"keep")
            calls = 0

            def change_parent():
                nonlocal calls
                calls += 1
                if calls == 2:
                    parent.rename(self.tmp / action)
                    parent.mkdir()
                    (parent / "old").write_bytes(b"other")

            with self.subTest(action=action), open_target(self.settings()) as target:
                target.before_mutation = change_parent
                with self.assertRaises(ArchiveTransportError):
                    if action == "put":
                        target.put(source, "put/new")
                    else:
                        target.delete("delete/old")
                self.assertEqual((self.tmp / action / "old").read_bytes(), b"keep")
                self.assertEqual((parent / "old").read_bytes(), b"other")
                self.assertFalse((self.tmp / action / "new").exists())
                self.assertEqual(source.read_bytes(), b"local")

    def test_folder_changes_during_upload(self) -> None:
        root = self.tmp / "archive"
        root.mkdir()
        source = self.source(b"keep")
        with open_target(self.settings()) as target:
            def change_folder():
                if (root / "copy.partial").exists():
                    root.rename(self.tmp / "previous")
                    root.mkdir()
                    (root / "copy.partial").write_bytes(b"other")

            target.before_mutation = change_folder
            with self.assertRaises(ArchiveTransportError):
                target.put(source, "copy")
        self.assertEqual((root / "copy.partial").read_bytes(), b"other")
        self.assertEqual(source.read_bytes(), b"keep")

    def test_put_list_delete_round_trip(self) -> None:
        data = os.urandom(3 * transport.CHUNK_SIZE + 17)
        src = self.source(data)
        with open_target(self.settings()) as target:
            self.assertIsInstance(target, ArchiveTarget)
            self.assertTrue(target.transport_encrypted)
            stored = target.put(src, "full/backup-1.tar.zst")
            self.assertEqual(stored, StoredObject("full/backup-1.tar.zst", len(data), _sha(data), True))
            self.assertEqual((self.tmp / "archive/full/backup-1.tar.zst").read_bytes(), data)
            self.assertEqual(list((self.tmp / "archive/full").iterdir()), [self.tmp / "archive/full/backup-1.tar.zst"])
            target.put(src, "config/c-1.tar")
            listed = target.list()
            self.assertEqual([item.name for item in listed], ["config/c-1.tar", "full/backup-1.tar.zst"])
            self.assertTrue(all(isinstance(item, RemoteObject) and item.modified.tzinfo for item in listed))
            self.assertEqual([item.name for item in target.list("full/")], ["full/backup-1.tar.zst"])
            target.delete("full/backup-1.tar.zst")
            self.assertIs(target.delete("full/backup-1.tar.zst"), False)  # idempotent
            self.assertEqual([item.name for item in target.list()], ["config/c-1.tar"])

    def test_put_replaces_existing_atomically(self) -> None:
        with open_target(self.settings()) as target:
            target.put(self.source(b"old"), "a.bin")
            target.put(self.source(b"new-content"), "a.bin")
        self.assertEqual((self.tmp / "archive/a.bin").read_bytes(), b"new-content")

    def test_failed_verification_leaves_no_partial_and_keeps_existing(self) -> None:
        with open_target(self.settings()) as target:
            target.put(self.source(b"known good"), "a.bin")
            with mock.patch.object(transport, "_hash_stream", return_value=(1, "0" * 64)):
                with self.assertRaises(ArchiveVerificationError):
                    target.put(self.source(b"replacement"), "a.bin")
        self.assertEqual((self.tmp / "archive/a.bin").read_bytes(), b"known good")
        self.assertEqual(sorted(p.name for p in (self.tmp / "archive").iterdir()), ["a.bin"])

    def test_confinement_rejects_symlinked_parent_and_ignores_foreign_entries(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        root = self.tmp / "archive"
        root.mkdir()
        (root / "escape").symlink_to(outside)
        (root / "stale.bin.partial").write_bytes(b"x")
        (root / "linked-file").symlink_to(self.source(b"s"))
        with open_target(self.settings()) as target:
            with self.assertRaisesRegex(Exception, "plain directory"):
                target.put(self.source(b"x"), "escape/file.bin")
            with self.assertRaises(ValueError):
                target.put(self.source(b"x"), "../outside/file.bin")
            with self.assertRaises(ValueError):
                target.delete("../outside")
            self.assertEqual(target.list(), [])
        self.assertEqual(list(outside.iterdir()), [])

    def test_delete_refuses_directory(self) -> None:
        with open_target(self.settings()) as target:
            target.put(self.source(b"x"), "d/file.bin")
            with self.assertRaisesRegex(Exception, "directory"):
                target.delete("d")

    def test_source_must_be_regular_file(self) -> None:
        link = self.tmp / "link"
        link.symlink_to(self.source(b"x"))
        with open_target(self.settings()) as target:
            with self.assertRaisesRegex(Exception, "regular file"):
                target.put(link, "a.bin")
            with self.assertRaisesRegex(Exception, "regular file"):
                target.put(self.tmp, "a.bin")

    def test_probe_writes_verifies_and_cleans_up(self) -> None:
        with open_target(self.settings()) as target:
            result = target.test()
        self.assertTrue(result["ok"], result)
        self.assertIn("readback matched", result["detail"])
        self.assertEqual(result["upload_check"], "readback")
        self.assertIsInstance(result["duration_ms"], int)
        self.assertEqual(list((self.tmp / "archive").iterdir()), [])

    def test_probe_reports_failure_without_raising(self) -> None:
        blocker = self.tmp / "file"
        blocker.write_bytes(b"x")
        settings = ArchiveTargetSettings(target_id="local", provider="filesystem", root=str(blocker / "sub"))
        with open_target(settings) as target:
            result = target.test()
        self.assertFalse(result["ok"])
        self.assertTrue(result["detail"])

    def test_root_alias_changed_after_open_is_rejected_before_file_write(self) -> None:
        local = self.tmp / "local"
        local.mkdir()
        physical_remote = self.tmp / "physical-remote"
        physical_remote.mkdir()
        alias = self.tmp / "mutable-target"
        alias.symlink_to(physical_remote, target_is_directory=True)
        settings = ArchiveTargetSettings(target_id="local", provider="filesystem", root=str(alias))
        source = self.source(b"do not duplicate")

        with open_target(settings, local_archive_root=local) as target:
            alias.unlink()
            alias.symlink_to(local, target_is_directory=True)
            with self.assertRaisesRegex(ArchiveTransportError, "must not overlap the local archive root"):
                target.put(source, "full/copy.tar.zst")

        self.assertEqual(list(local.iterdir()), [])
        self.assertEqual(list(physical_remote.iterdir()), [])
        self.assertEqual(source.read_bytes(), b"do not duplicate")

    def test_local_archive_overlap_is_rejected_before_creating_directories(self) -> None:
        local = self.tmp / "local"
        local.mkdir()
        alias = self.tmp / "alias-to-local"
        alias.symlink_to(local, target_is_directory=True)
        for candidate in (local / "nested" / "sub", alias / "nested" / "sub"):
            with self.subTest(candidate=candidate):
                target = transport.LocalDirectoryTarget(candidate, local_archive_root=local)
                with self.assertRaisesRegex(ArchiveTransportError, "must not overlap the local archive root"):
                    target.list()
                self.assertEqual(list(local.iterdir()), [])

    def test_confined_root_rejects_symlink_and_non_directory_before_mkdir(self) -> None:
        base = self.tmp / "mount"
        base.mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        (base / "link").symlink_to(outside, target_is_directory=True)
        (base / "dangling").symlink_to(outside / "missing", target_is_directory=True)
        (base / "plain-file").write_bytes(b"data")

        for candidate in (
            base / "link" / "nested",
            base / "dangling" / "nested",
            base / "plain-file" / "nested",
            outside / "nested",
        ):
            with self.subTest(candidate=candidate):
                target = transport.LocalDirectoryTarget(candidate, confine_to=base)
                with self.assertRaises(ArchiveTransportError):
                    target.list()
                self.assertEqual(list(outside.iterdir()), [])

    def test_ensure_root_uses_0750_mode_and_wraps_dangling_symlink_as_transport_error(self) -> None:
        real_mkdir = os.mkdir
        recorded_modes: list[int] = []

        def spy_mkdir(path, mode=0o777, *args, **kwargs):
            recorded_modes.append(mode)
            return real_mkdir(path, mode, *args, **kwargs)

        confined_base = self.tmp / "confined"
        confined_base.mkdir()
        unconfined_root = self.tmp / "unconfined" / "nested"
        confined_root = confined_base / "namespace" / "archive"
        with mock.patch.object(os, "mkdir", side_effect=spy_mkdir):
            transport.LocalDirectoryTarget(unconfined_root).list()
            transport.LocalDirectoryTarget(confined_root, confine_to=confined_base).list()
        self.assertTrue(recorded_modes)
        self.assertEqual(set(recorded_modes), {0o750})
        for created in (unconfined_root.parent, unconfined_root, confined_root.parent, confined_root):
            self.assertEqual(stat.S_IMODE(created.stat().st_mode) & 0o007, 0)

        dangling = self.tmp / "dangling-root"
        dangling.symlink_to(self.tmp / "missing-target")
        for candidate in (dangling, dangling / "nested"):
            with self.subTest(candidate=candidate):
                target = transport.LocalDirectoryTarget(candidate)
                with self.assertRaises(ArchiveTransportError):
                    target.list()


# --------------------------------------------------------------------------
# FTP (fake ftplib client; pyftpdlib is not a dependency)
# --------------------------------------------------------------------------


class FakeFTP:
    instances: list[FakeFTP] = []

    def __init__(self, *args, **kwargs) -> None:
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {"/"}
        self.cwd_path = "/"
        self.log: list[str] = []
        self.corrupt_size = False
        self.alter_same_length = False
        self.deny_mkd: set[str] = set()
        FakeFTP.instances.append(self)

    def connect(self, host, port, timeout=None):
        self.log.append(f"connect {host}:{port}")

    def login(self, user, password):
        self.log.append(f"login {user}")
        self.password = password

    def prot_p(self):
        self.log.append("prot_p")

    def quit(self):
        self.log.append("quit")

    def close(self):
        self.log.append("close")

    def pwd(self):
        return self.cwd_path

    def cwd(self, path):
        if path not in self.dirs:
            raise ftplib.error_perm("550 no such directory")
        self.cwd_path = path

    def mkd(self, path):
        if path in self.dirs or path in self.files:
            raise ftplib.error_perm("550 exists")
        if path in self.deny_mkd:
            raise ftplib.error_perm("550 permission denied")
        self.dirs.add(path)
        return path

    def storbinary(self, cmd, fp, blocksize=8192):
        verb, path = cmd.split(" ", 1)
        assert verb == "STOR"
        chunks = []
        while True:
            chunk = fp.read(blocksize)
            if not chunk:
                break
            self.log.append(f"chunk {len(chunk)}")
            chunks.append(chunk)
        data = b"".join(chunks)
        if self.alter_same_length and data:
            data = bytes([data[0] ^ 0xFF]) + data[1:]  # same size, different content
        self.files[path] = data

    def retrbinary(self, cmd, callback, blocksize=8192):
        verb, path = cmd.split(" ", 1)
        assert verb == "RETR"
        if path not in self.files:
            raise ftplib.error_perm("550 not found")
        data = self.files[path]
        for offset in range(0, len(data), blocksize):
            callback(data[offset : offset + blocksize])

    def voidcmd(self, cmd):
        return "200"

    def size(self, path):
        if path not in self.files:
            raise ftplib.error_perm("550 not found")
        return len(self.files[path]) + (1 if self.corrupt_size else 0)

    def rename(self, src, dst):
        self.log.append(f"rename {src} -> {dst}")
        self.files[dst] = self.files.pop(src)

    def delete(self, path):
        if path not in self.files:
            raise ftplib.error_perm("550 not found")
        del self.files[path]

    def mlsd(self, path, facts=()):
        if path not in self.dirs:
            raise ftplib.error_perm("550 not found")
        prefix = path.rstrip("/") + "/"
        seen = set()
        for directory in sorted(self.dirs):
            if directory.startswith(prefix) and "/" not in directory[len(prefix) :]:
                seen.add(directory)
                yield directory[len(prefix) :], {"type": "dir"}
        for name, data in sorted(self.files.items()):
            if name.startswith(prefix) and "/" not in name[len(prefix) :]:
                yield name[len(prefix) :], {"type": "file", "size": str(len(data)), "modify": "20260924101500"}


class FakeFTPTLS(FakeFTP):
    pass


class FtpTargetTests(_TempCase):
    def setUp(self) -> None:
        super().setUp()
        FakeFTP.instances = []
        self.real_ftp = transport.ftplib.FTP
        patcher_ftp = mock.patch.object(transport.ftplib, "FTP", FakeFTP)
        patcher_tls = mock.patch.object(transport.ftplib, "FTP_TLS", FakeFTPTLS)
        patcher_ftp.start()
        patcher_tls.start()
        self.addCleanup(patcher_ftp.stop)
        self.addCleanup(patcher_tls.stop)

    def settings(self, **kw) -> ArchiveTargetSettings:
        return ArchiveTargetSettings(
            target_id="ftp1",
            provider="ftp",
            root="/pub/jbod-ui",
            hostname="ftp.example.test",
            username="backup",
            password_file=self.secret("ftp-pass", "pw"),
            **kw,
        )

    def test_plain_ftp_put_uses_partial_then_rename_and_streams(self) -> None:
        data = os.urandom(2 * transport.CHUNK_SIZE + 5)
        with open_target(self.settings()) as target:
            self.assertFalse(target.transport_encrypted)
            stored = target.put(self.source(data), "full/b1.tar.zst")
            listed = target.list()
            target.delete("full/b1.tar.zst")
            target.delete("full/b1.tar.zst")
        ftp = FakeFTP.instances[0]
        self.assertEqual(stored, StoredObject("full/b1.tar.zst", len(data), _sha(data), True, "size"))
        self.assertIn("rename /pub/jbod-ui/full/b1.tar.zst.partial -> /pub/jbod-ui/full/b1.tar.zst", ftp.log)
        self.assertGreaterEqual(sum(1 for line in ftp.log if line.startswith("chunk")), 3)
        self.assertEqual(
            listed,
            [RemoteObject("full/b1.tar.zst", len(data), datetime(2026, 9, 24, 10, 15, tzinfo=timezone.utc))],
        )
        self.assertNotIn("prot_p", ftp.log)
        self.assertEqual(ftp.log[-1], "quit")
        self.assertEqual(ftp.files, {})

    def test_ftps_calls_prot_p_and_is_encrypted(self) -> None:
        with open_target(self.settings(use_tls=True)) as target:
            self.assertTrue(target.transport_encrypted)
        self.assertIsInstance(FakeFTP.instances[0], FakeFTPTLS)
        self.assertIn("prot_p", FakeFTP.instances[0].log)

    def test_size_mismatch_removes_partial_and_raises(self) -> None:
        with open_target(self.settings()) as target:
            FakeFTP.instances[0].corrupt_size = True
            with self.assertRaises(ArchiveVerificationError):
                target.put(self.source(b"data"), "a.bin")
        self.assertEqual(FakeFTP.instances[0].files, {})

    def test_only_a_missing_file_in_a_readable_ftp_folder_counts_as_gone(self) -> None:
        with open_target(self.settings()) as target:
            target.put(self.source(b"x"), "full/a.bin")
            ftp = FakeFTP.instances[0]
            for reply in ("530 sign in", "550 permission denied", "550 File unavailable, no access.", "550 Forbidden", "553 not allowed"):
                with self.subTest(reply=reply), mock.patch.object(ftp, "retrbinary", side_effect=ftplib.error_perm(reply)):
                    with self.assertRaises(ftplib.error_perm):
                        target.get("full/b.bin", self.tmp / "out")
            with self.assertRaises(ftplib.error_perm):
                target.get("other/b.bin", self.tmp / "out")
            with mock.patch.object(ftp, "retrbinary", side_effect=ftplib.error_perm("550 missing")):
                with self.assertRaises(ftplib.error_perm):
                    target.get("full/a.bin", self.tmp / "out")
            # vsftpd and IIS lack MLSD. Without a parent listing, absence stays unconfirmed.
            with mock.patch.object(ftp, "mlsd", side_effect=ftplib.error_perm("500 unsupported")):
                with self.assertRaises(ftplib.error_perm):
                    target.get("full/b.bin", self.tmp / "out")
            ftp.files["/pub/jbod-ui/full/B.bin"] = b"other name"
            with self.assertRaises(FileNotFoundError):
                target.get("full/b.bin", self.tmp / "out")
            self.assertFalse((self.tmp / "out").exists())
            # Servers with MLSD use different wording for a file that isn't there.
            for reply in ("550 Failed to open file.", "550 full/b.bin: No such file or directory",
                          "550 Can't open full/b.bin: No such file or directory", "550 The system cannot find the file specified. "):
                with self.subTest(reply=reply), mock.patch.object(ftp, "retrbinary", side_effect=ftplib.error_perm(reply)):
                    with self.assertRaises(FileNotFoundError):
                        target.get("full/b.bin", self.tmp / "out")
            with mock.patch.object(ftp, "delete", side_effect=ftplib.error_perm("550 Delete operation failed.")):
                self.assertIs(target.delete("full/b.bin"), False)

    def test_an_endless_listing_proves_nothing_and_the_next_command_works(self) -> None:
        def endless(ftp, path="", facts=()):  # As ftplib does: every line is kept before the first is returned.
            lines = []
            ftp.retrlines(f"MLSD {path}", lines.append)
            return iter([(line, {"type": "file"}) for line in lines])

        def lines(_ftp, _command, callback):
            for number in range(20):
                callback(f"other-{number}")
            return "226 done"

        with open_target(self.settings()) as target:
            target.put(self.source(b"x"), "full/a.bin")
            with mock.patch.object(FakeFTP, "mlsd", endless), mock.patch.object(FakeFTP, "retrlines", lines, create=True):
                with mock.patch.object(transport, "MAX_LISTING_LINES", 20):
                    self.assertIs(target.delete("full/b.bin"), False)
                for limits in ({"MAX_LISTING_LINES": 19}, {"MAX_LISTING_SECONDS": -1}):
                    with self.subTest(limits=limits), mock.patch.multiple(transport, **limits):
                        for act in (lambda: target.delete("full/b.bin"), lambda: target.get("full/b.bin", self.tmp / "out"), target.list):
                            with self.assertRaises(ConnectionError):
                                act()
                            self.assertTrue(target._needs_reconnect)
            target.put(self.source(b"x"), "full/a.bin")
            self.assertIs(target.delete("full/b.bin"), False)

    def test_a_listing_that_trickles_without_a_line_end_is_cut(self) -> None:
        control, control_far = socket.socketpair()
        data, data_far = socket.socketpair()
        stop = threading.Event()

        def trickle() -> None:
            with contextlib.suppress(OSError):
                while not stop.wait(0.02):
                    data_far.sendall(b"x")

        class Ftp(transport._BoundedListings, self.real_ftp):
            def transfercmd(self, *_: object) -> socket.socket:
                return self.ntransfercmd()[0]

        with mock.patch.object(self.real_ftp, "ntransfercmd", lambda *_a, **_k: (data, None)), \
                mock.patch.object(self.real_ftp, "sendcmd", lambda *_a: "200 ok"), \
                mock.patch.object(transport, "MAX_LISTING_SECONDS", 0.2):
            ftp = Ftp()
            ftp.sock, ftp.file = control, control.makefile("r", encoding="utf-8")
            sender = threading.Thread(target=trickle, daemon=True)
            sender.start()
            started = time.monotonic()
            try:
                with self.assertRaisesRegex(ConnectionError, "too long"):
                    ftp.retrlines("MLSD /x", lambda _line: None)
                self.assertLess(time.monotonic() - started, 5)
            finally:
                stop.set()
                sender.join(5)
                ftp.file.close()
                for end in (control, control_far, data, data_far):
                    end.close()

    def test_denied_delete_of_existing_file_is_not_reported_as_success(self) -> None:
        with open_target(self.settings()) as target:
            target.put(self.source(b"x"), "a.bin")
            ftp = FakeFTP.instances[0]
            with mock.patch.object(ftp, "delete", side_effect=ftplib.error_perm("550 permission denied")):
                with self.assertRaisesRegex(transport.ArchiveTransportError, "delete failed"):
                    target.delete("a.bin")
                with mock.patch.object(ftp, "mlsd", side_effect=ftplib.error_perm("500 MLSD not understood")):
                    with self.assertRaisesRegex(transport.ArchiveTransportError, "delete failed"):
                        target.delete("a.bin")
        self.assertIn("/pub/jbod-ui/a.bin", FakeFTP.instances[0].files)

    def test_interrupted_transfer_removes_partial(self) -> None:
        with open_target(self.settings()) as target:
            ftp = FakeFTP.instances[0]

            def broken_stor(cmd, fp, blocksize=8192):
                ftp.files[cmd.split(" ", 1)[1]] = fp.read(3)
                raise ftplib.error_temp("426 connection closed; transfer aborted")

            with mock.patch.object(ftp, "storbinary", side_effect=broken_stor):
                with self.assertRaises(ftplib.error_temp):
                    target.put(self.source(b"payload"), "a.bin")
        self.assertEqual(FakeFTP.instances[0].files, {})

    def test_provider_reply_text_is_not_copied_into_errors_or_probe_results(self) -> None:
        # #737: an FTP reply is provider text; only its class reaches status.
        reply = "550 SYNTHETIC-PROVIDER-REPLY ftp-user@ftp.example.test /srv/private"
        with open_target(self.settings()) as target:
            target.put(self.source(b"x"), "a.bin")
            ftp = FakeFTP.instances[0]
            with mock.patch.object(ftp, "delete", side_effect=ftplib.error_perm(reply)):
                with self.assertRaises(transport.ArchiveTransportError) as caught:
                    target.delete("a.bin")
            self.assertEqual(str(caught.exception), "FTP archive delete failed: error_perm")
            with mock.patch.object(ftp, "storbinary", side_effect=ftplib.error_temp(reply)):
                result = target.test()
        self.assertFalse(result["ok"])
        self.assertEqual(result["detail"], "error_temp")

    def test_mkdir_permission_error_is_not_swallowed(self) -> None:
        with open_target(self.settings()) as target:
            FakeFTP.instances[0].deny_mkd.add("/pub/jbod-ui/locked")
            with self.assertRaisesRegex(Exception, "could not create directory"):
                target.put(self.source(b"x"), "locked/a.bin")

    def test_probe(self) -> None:
        with open_target(self.settings()) as target:
            result = target.test()
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["transport_encrypted"])
        self.assertEqual(FakeFTP.instances[0].files, {})
        # #722: FTP never reads the content back, so the probe must not say so.
        self.assertEqual(result["upload_check"], "size")
        self.assertNotIn("readback matched", result["detail"])
        self.assertIn("remote size matched", result["detail"])
        self.assertIn("SHA-256 was computed on the bytes sent", result["detail"])

    def test_size_only_upload_accepts_same_length_altered_data_and_says_so(self) -> None:
        # #722: FTP's agreed guarantee is size only. A same-length change is
        # not caught at upload, and the result says the check was size only.
        data = b"synthetic archive bytes"
        with open_target(self.settings()) as target:
            FakeFTP.instances[0].alter_same_length = True
            stored = target.put(self.source(data), "full/b1.tar.zst")
            self.assertTrue(stored.verified)
            self.assertEqual(stored.upload_check, "size")
            self.assertEqual(stored.sha256, _sha(data))  # the bytes sent
            back = self.tmp / "back"
            size, digest = target.get("full/b1.tar.zst", back)
        # An explicit download check sees the difference.
        self.assertEqual(size, len(data))
        self.assertNotEqual(digest, _sha(data))

    def test_oversized_get_reconnects_before_next_command(self) -> None:
        for use_tls in (False, True):
            with self.subTest(use_tls=use_tls):
                FakeFTP.instances = []
                shared_files: dict[str, bytes] = {}
                real_init = FakeFTP.__init__

                def init_shared(self_ftp, *args, **kwargs):
                    real_init(self_ftp, *args, **kwargs)
                    self_ftp.files = shared_files

                with mock.patch.object(FakeFTP, "__init__", init_shared):
                    with open_target(self.settings(use_tls=use_tls)) as target:
                        target.put(self.source(b"x" * 100), "full/oversized.tar.zst")
                        with self.assertRaises(transport.ArchiveDownloadTooLargeError):
                            target.get("full/oversized.tar.zst", self.tmp / "out.bin", limit=10)
                        target.delete("full/oversized.tar.zst")
                self.assertEqual(len(FakeFTP.instances), 2)
                self.assertNotIn("quit", FakeFTP.instances[0].log)
                if use_tls:
                    self.assertIn("prot_p", FakeFTP.instances[1].log)
                self.assertEqual(FakeFTP.instances[1].log[-1], "quit")
                self.assertEqual(shared_files, {})


class _LoopbackFtpServer:
    """Minimal loopback FTP server to exercise real ftplib framing."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.connections = 0
        self.quits = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._threads: list[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)

    def __enter__(self) -> _LoopbackFtpServer:
        self._accept_thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._sock.close()
        self._accept_thread.join(timeout=5)
        for thread in self._threads:
            thread.join(timeout=5)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            with self._lock:
                self.connections += 1
            thread = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            self._threads.append(thread)
            thread.start()

    def _serve(self, conn: socket.socket) -> None:
        data_listener: socket.socket | None = None
        cwd = "/"
        try:
            conn.settimeout(5.0)
            conn.sendall(b"220 loopback-ready\r\n")
            with conn.makefile("r", encoding="utf-8", newline="\r\n") as reader:
                while line := reader.readline():
                    parts = line.strip().split(" ", 1)
                    verb = parts[0].upper()
                    arg = parts[1] if len(parts) > 1 else ""
                    if verb == "USER":
                        conn.sendall(b"331 Password required\r\n")
                    elif verb == "PASS":
                        conn.sendall(b"230 Login ok\r\n")
                    elif verb == "TYPE":
                        conn.sendall(b"200 Type set\r\n")
                    elif verb == "PWD":
                        conn.sendall(f'257 "{cwd}" is current dir\r\n'.encode())
                    elif verb == "CWD":
                        target = arg if arg.startswith("/") else posixpath.normpath(posixpath.join(cwd, arg))
                        with self._lock:
                            dirs = {posixpath.dirname(p) for p in self.files}
                        if target == "/" or any(d == target or d.startswith(target.rstrip("/") + "/") for d in dirs):
                            cwd = target
                            conn.sendall(b"250 CWD ok\r\n")
                        else:
                            conn.sendall(b"550 No such directory\r\n")
                    elif verb == "MKD":
                        conn.sendall(b"550 Exists\r\n")
                    elif verb == "PASV":
                        if data_listener is not None:
                            data_listener.close()
                        data_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        data_listener.bind(("127.0.0.1", 0))
                        data_listener.listen(1)
                        data_listener.settimeout(5.0)
                        p1, p2 = divmod(data_listener.getsockname()[1], 256)
                        conn.sendall(f"227 Entering Passive Mode (127,0,0,1,{p1},{p2}).\r\n".encode())
                    elif verb == "RETR":
                        path = arg if arg.startswith("/") else posixpath.normpath(posixpath.join(cwd, arg))
                        with self._lock:
                            data = self.files.get(path)
                        if data is None:
                            conn.sendall(b"550 Not found\r\n")
                            continue
                        assert data_listener is not None
                        conn.sendall(b"150 Opening data connection\r\n")
                        with data_listener.accept()[0] as data_conn:
                            try:
                                data_conn.sendall(data)
                            except OSError:
                                pass
                        data_listener.close()
                        data_listener = None
                        conn.sendall(b"226 Transfer complete\r\n")
                    elif verb == "DELE":
                        path = arg if arg.startswith("/") else posixpath.normpath(posixpath.join(cwd, arg))
                        with self._lock:
                            existed = self.files.pop(path, None) is not None
                        conn.sendall(b"250 Deleted\r\n" if existed else b"550 Not found\r\n")
                    elif verb == "QUIT":
                        with self._lock:
                            self.quits += 1
                        conn.sendall(b"221 Bye\r\n")
                        break
                    else:
                        conn.sendall(b"500 Unknown command\r\n")
        except OSError:
            pass
        finally:
            if data_listener is not None:
                data_listener.close()
            conn.close()


class FtpLoopbackTests(_TempCase):
    def test_broken_non_oversized_get_reconnects_before_delete(self) -> None:
        files = {
            "/pub/jbod-ui/full/a.tar.zst": b"x" * 1024,
            "/pub/jbod-ui/config/old.tar": b"old",
        }
        with _LoopbackFtpServer(files) as server:
            settings = ArchiveTargetSettings(
                target_id="ftp1",
                provider="ftp",
                root="/pub/jbod-ui",
                hostname="127.0.0.1",
                port=server.port,
                username="backup",
                password_file=self.secret("ftp-pass", "pw"),
                timeout_seconds=3.0,
            )

            @contextmanager
            def fail_enospc(_local_path):
                class Sink:
                    def write(self, _chunk: bytes) -> None:
                        raise OSError(errno.ENOSPC, "No space left on device")

                yield Sink()

            with open_target(settings) as target:
                with self.assertRaises(ftplib.error_perm):
                    target.get("full/missing.tar.zst", self.tmp / "missing.bin", limit=2048)
                self.assertEqual(server.connections, 1)
                with mock.patch.object(transport, "_download_destination", fail_enospc):
                    with self.assertRaises(OSError) as caught:
                        target.get("full/a.tar.zst", self.tmp / "out.bin", limit=2048)
                self.assertEqual(caught.exception.errno, errno.ENOSPC)
                target.delete("config/old.tar")
        self.assertEqual(server.connections, 2)
        self.assertEqual(server.quits, 1)
        self.assertNotIn("/pub/jbod-ui/config/old.tar", server.files)
        self.assertIn("/pub/jbod-ui/full/a.tar.zst", server.files)


# --------------------------------------------------------------------------
# SFTP (fake paramiko client)
# --------------------------------------------------------------------------


class _FakeSftpFile(io.BytesIO):
    def __init__(self, store, path, mode):
        self._store, self._path, self._mode = store, path, mode
        super().__init__(store.files[path] if "r" in mode else b"")
        self.write_calls = 0

    def set_pipelined(self, value=True):
        pass

    def prefetch(self, size=None, max_concurrent_requests=None):
        self._store.prefetch_limits.append(max_concurrent_requests)

    def write(self, data):
        self.write_calls += 1
        self._store.write_sizes.append(len(data))
        return super().write(data)

    def close(self):
        if "w" in self._mode and not self.closed:
            data = self.getvalue()
            if self._store.corrupt:
                data = data[:-1] + b"?"
            self._store.files[self._path] = data
        super().close()


class FakeSFTP:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {"/"}
        self.log: list[str] = []
        self.write_sizes: list[int] = []
        self.corrupt = False
        self.mkdir_error: OSError | None = None
        self.symlinks: set[str] = set()
        self.prefetch_limits: list[int | None] = []
        self.closed = False

    def stat(self, path):
        raise AssertionError("directory checks must use lstat so symlinks are not followed")

    def lstat(self, path):
        if path in self.symlinks:
            return paramiko.SFTPAttributes.from_stat(os.stat_result((stat.S_IFLNK | 0o777,) + (0,) * 9))
        if path in self.dirs:
            return paramiko.SFTPAttributes.from_stat(os.stat_result((stat.S_IFDIR | 0o755,) + (0,) * 9))
        if path in self.files:
            return paramiko.SFTPAttributes.from_stat(os.stat_result((stat.S_IFREG | 0o644,) + (0,) * 9))
        raise FileNotFoundError(errno_enoent(), "No such file")

    def mkdir(self, path):
        if self.mkdir_error:
            raise self.mkdir_error
        self.dirs.add(path)

    def open(self, path, mode):
        return _FakeSftpFile(self, path, mode)

    def posix_rename(self, src, dst):
        self.log.append(f"posix_rename {src} -> {dst}")
        self.files[dst] = self.files.pop(src)

    def rename(self, src, dst):
        raise AssertionError("posix_rename should be used")

    def remove(self, path):
        if path not in self.files:
            raise FileNotFoundError(errno_enoent(), "No such file")
        del self.files[path]

    def listdir_attr(self, path):
        if path not in self.dirs:
            raise FileNotFoundError(errno_enoent(), "No such file")
        prefix = path.rstrip("/") + "/"
        out = []
        for directory in self.dirs:
            if directory.startswith(prefix) and "/" not in directory[len(prefix) :]:
                attr = paramiko.SFTPAttributes()
                attr.filename = directory[len(prefix) :]
                attr.st_mode = stat.S_IFDIR | 0o755
                out.append(attr)
        for name, data in self.files.items():
            if name.startswith(prefix) and "/" not in name[len(prefix) :]:
                attr = paramiko.SFTPAttributes()
                attr.filename = name[len(prefix) :]
                attr.st_mode = stat.S_IFREG | 0o644
                attr.st_size = len(data)
                attr.st_mtime = 1_790_000_000
                out.append(attr)
        return out

    def close(self):
        self.closed = True


def errno_enoent() -> int:
    import errno

    return errno.ENOENT


class FakeSSHClient:
    instances: list[FakeSSHClient] = []

    def __init__(self):
        self.host_keys = paramiko.HostKeys()
        self.system_host_keys = paramiko.HostKeys()
        self.policy = None
        self.sftp = FakeSFTP()
        self.connect_kwargs = None
        self.closed = False
        self.sftp_session_timeout = None
        FakeSSHClient.instances.append(self)

    def load_host_keys(self, path):
        self.host_keys.load(path)

    def load_system_host_keys(self, path):
        self.system_host_keys.load(path)

    def get_host_keys(self):
        return self.host_keys

    def save_host_keys(self, path):
        self.host_keys.save(path)

    def set_missing_host_key_policy(self, policy):
        self.policy = policy

    def connect(self, **kwargs):
        self.connect_kwargs = kwargs
        hostname = kwargs["hostname"] if kwargs.get("port", 22) == 22 else f"[{kwargs['hostname']}]:{kwargs['port']}"
        # Like paramiko: system host keys first, then the client's own.
        known = self.system_host_keys.lookup(hostname) or self.host_keys.lookup(hostname)
        if known is None or SERVER_KEY.get_name() not in known:
            self.policy.missing_host_key(self, hostname, SERVER_KEY)
        elif known[SERVER_KEY.get_name()] != SERVER_KEY:
            raise paramiko.BadHostKeyException(hostname, SERVER_KEY, known[SERVER_KEY.get_name()])

    def open_sftp(self):
        return self.sftp

    def open_sftp_session(self, timeout):
        # Stands in for transport._open_sftp_session on this fake client.
        self.sftp_session_timeout = timeout
        return self.sftp

    def _log(self, level, message):
        pass

    def close(self):
        self.closed = True


SERVER_KEY = paramiko.ECDSAKey.generate()
OTHER_KEY = paramiko.ECDSAKey.generate()


class SftpTargetTests(_TempCase):
    def test_upload_readback_is_size_bounded_and_closes_owned_streams(self) -> None:
        self.pin_key()
        for size in (0, 7, transport.CHUNK_SIZE + 3):
            for kind in ("exact", "short", "wrong", "excess", "io", "cancel"):
                if size == 0 and kind in {"short", "wrong"}:
                    continue
                with self.subTest(size=size, kind=kind):
                    body = _UploadReadback(self, size, kind)
                    with open_target(self.settings()) as target:
                        client = FakeSSHClient.instances[-1]
                        original = client.sftp.open

                        def opened(path, mode):
                            return body if mode == "rb" else original(path, mode)

                        with mock.patch.object(client.sftp, "open", side_effect=opened):
                            if kind == "exact":
                                self.assertTrue(target.put(self.source(b"x" * size), "a.bin").verified)
                            else:
                                error = {"io": OSError, "cancel": KeyboardInterrupt}.get(kind, ArchiveVerificationError)
                                with self.assertRaises(error):
                                    target.put(self.source(b"x" * size), "a.bin")
                        self.assertEqual(bool(client.sftp.files), kind == "exact")
                    self.assertTrue(body.closed)
                    self.assertLessEqual(body.consumed, size + transport.CHUNK_SIZE)
                    self.assertTrue(client.sftp.closed and client.closed)

    def setUp(self) -> None:
        super().setUp()
        FakeSSHClient.instances = []
        patcher = mock.patch.object(transport.paramiko, "SSHClient", FakeSSHClient)
        patcher.start()
        self.addCleanup(patcher.stop)
        session = mock.patch.object(
            transport, "_open_sftp_session", lambda client, timeout: client.open_sftp_session(timeout)
        )
        session.start()
        self.addCleanup(session.stop)
        self.known_hosts = self.tmp / "known_hosts"
        self.pin_file = self.tmp / "state" / "sftp_known_hosts"

    def settings(self, **kw) -> ArchiveTargetSettings:
        values = {
            "target_id": "sftp1",
            "provider": "sftp",
            "root": "/srv/backups/jbod-ui",
            "hostname": "sftp.example.test",
            "username": "backup",
            "password_file": self.secret("sftp-pass", "pw"),
            "known_hosts_path": str(self.known_hosts),
        }
        values.update(kw)
        return ArchiveTargetSettings(**values)

    def pin_key(self, key=SERVER_KEY) -> None:
        keys = paramiko.HostKeys()
        keys.add("sftp.example.test", key.get_name(), key)
        keys.save(str(self.known_hosts))

    def test_unknown_host_key_is_rejected_by_default(self) -> None:
        self.known_hosts.write_text("")
        with self.assertRaises(paramiko.SSHException):
            with open_target(self.settings()):
                pass
        client = FakeSSHClient.instances[0]
        self.assertIsInstance(client.policy, paramiko.RejectPolicy)
        self.assertTrue(client.closed)
        self.assertFalse(client.connect_kwargs["look_for_keys"])
        self.assertFalse(client.connect_kwargs["allow_agent"])

    def test_missing_known_hosts_file_fails_closed(self) -> None:
        with self.assertRaisesRegex(ArchiveConfigError, "known_hosts"):
            with open_target(self.settings()):
                pass

    def test_changed_host_key_is_rejected_even_with_tofu(self) -> None:
        self.pin_key(OTHER_KEY)
        with self.assertRaises(paramiko.BadHostKeyException):
            with open_target(self.settings(trust_on_first_use=True), sftp_pin_file=self.pin_file):
                pass

    def test_every_post_connect_wait_uses_the_target_timeout(self) -> None:
        # #723: connect/banner/auth were bounded, but not the channel or the
        # SFTP session opened after them.
        self.pin_key()
        with open_target(self.settings(timeout_seconds=7.5)):
            pass
        client = FakeSSHClient.instances[0]
        self.assertEqual(client.connect_kwargs["channel_timeout"], 7.5)
        self.assertEqual(client.sftp_session_timeout, 7.5)

    def test_tofu_pins_the_first_key(self) -> None:
        with open_target(self.settings(trust_on_first_use=True), sftp_pin_file=self.pin_file):
            pass
        pinned = paramiko.HostKeys(str(self.pin_file))
        self.assertEqual(pinned.lookup("sftp.example.test")[SERVER_KEY.get_name()], SERVER_KEY)

    def test_tofu_never_writes_the_file_a_target_names(self) -> None:
        # #816: known_hosts_path is target configuration. With trust on first
        # use the scheduler only reads it; a new key goes to its own pin file.
        for existing in (None, b"", b"# operator notes\n"):
            with self.subTest(existing=existing):
                victim = self.tmp / "journal" / "config-changes.jsonl"
                if victim.exists():
                    victim.unlink()
                if self.pin_file.exists():
                    self.pin_file.unlink()
                if existing is not None:
                    victim.parent.mkdir(exist_ok=True)
                    victim.write_bytes(existing)
                with open_target(
                    self.settings(trust_on_first_use=True, known_hosts_path=str(victim)),
                    sftp_pin_file=self.pin_file,
                ):
                    pass
                self.assertEqual(victim.read_bytes() if victim.exists() else None, existing)
                self.assertFalse(victim.parent.exists() and existing is None)
                pinned = paramiko.HostKeys(str(self.pin_file))
                self.assertEqual(pinned.lookup("sftp.example.test")[SERVER_KEY.get_name()], SERVER_KEY)

    def test_tofu_still_honours_keys_already_in_the_target_file(self) -> None:
        self.pin_key()
        with open_target(self.settings(trust_on_first_use=True), sftp_pin_file=self.pin_file):
            pass
        self.assertEqual(self.pin_file.read_text(), "")
        self.pin_key(OTHER_KEY)
        with self.assertRaises(paramiko.BadHostKeyException):
            with open_target(self.settings(trust_on_first_use=True), sftp_pin_file=self.pin_file):
                pass

    def test_tofu_without_a_scheduler_pin_file_fails_closed(self) -> None:
        with self.assertRaisesRegex(ArchiveConfigError, "pin file"):
            with open_target(self.settings(trust_on_first_use=True)):
                pass
        self.assertFalse(self.known_hosts.exists())

    def test_put_verifies_by_readback_and_renames(self) -> None:
        self.pin_key()
        data = os.urandom(2 * transport.CHUNK_SIZE + 3)
        with open_target(self.settings()) as target:
            self.assertTrue(target.transport_encrypted)
            stored = target.put(self.source(data), "full/b1.tar.zst")
            listed = target.list()
            target.delete("full/b1.tar.zst")
            target.delete("full/b1.tar.zst")
        client = FakeSSHClient.instances[0]
        self.assertEqual(stored, StoredObject("full/b1.tar.zst", len(data), _sha(data), True))
        self.assertEqual(
            client.sftp.log,
            ["posix_rename /srv/backups/jbod-ui/full/b1.tar.zst.partial -> /srv/backups/jbod-ui/full/b1.tar.zst"],
        )
        self.assertLessEqual(max(client.sftp.write_sizes), transport.CHUNK_SIZE)
        self.assertEqual(client.sftp.prefetch_limits, [transport.SFTP_PREFETCH_MAX_REQUESTS])
        self.assertEqual([item.name for item in listed], ["full/b1.tar.zst"])
        self.assertEqual(client.sftp.files, {})
        self.assertTrue(client.sftp.closed and client.closed)

    def test_symlinked_parent_is_refused(self) -> None:
        self.pin_key()
        with open_target(self.settings()) as target:
            sftp = FakeSSHClient.instances[0].sftp
            sftp.symlinks.add("/srv/backups/jbod-ui/full")
            with self.assertRaisesRegex(transport.ArchiveTransportError, "not a plain directory"):
                target.put(self.source(b"x"), "full/b1.tar")
        self.assertEqual(sftp.files, {})

    def test_corrupt_readback_removes_partial(self) -> None:
        self.pin_key()
        with open_target(self.settings()) as target:
            FakeSSHClient.instances[0].sftp.corrupt = True
            with self.assertRaises(ArchiveVerificationError):
                target.put(self.source(b"payload"), "a.bin")
        self.assertEqual(FakeSSHClient.instances[0].sftp.files, {})

    def test_failed_upload_keeps_its_error_when_the_clean_up_fails_too(self) -> None:
        self.pin_key()
        with (
            mock.patch.object(FakeSFTP, "remove", side_effect=paramiko.SSHException("Server connection dropped: ")),
            self.assertRaises(ArchiveVerificationError),
            open_target(self.settings()) as target,
        ):
            FakeSSHClient.instances[0].sftp.corrupt = True
            target.put(self.source(b"payload"), "a.bin")

    def test_mkdir_permission_error_surfaces(self) -> None:
        self.pin_key()
        with self.assertRaises(PermissionError):
            with mock.patch.object(FakeSFTP, "mkdir", side_effect=PermissionError(13, "Permission denied")):
                with open_target(self.settings()):
                    pass


class SftpStallTests(_TempCase):
    """#723: a real loopback SFTP server that stalls after authentication."""

    TIMEOUT = 0.5
    BOUND = 4.0  # well under the stall server's own MAX_HOLD_SECONDS

    def settings(self, server: sftp_stall_server.StallingSftpServer) -> ArchiveTargetSettings:
        known_hosts = self.tmp / "known_hosts"
        server.write_known_hosts(known_hosts)
        return ArchiveTargetSettings(
            target_id="stalled",
            provider="sftp",
            root="/srv/backups/jbod-ui",
            hostname="127.0.0.1",
            port=server.port,
            username=sftp_stall_server.USERNAME,
            password_file=self.secret("sftp-pass", sftp_stall_server.PASSWORD),
            known_hosts_path=str(known_hosts),
            timeout_seconds=self.TIMEOUT,
        )

    def assert_times_out_and_closes(self, stall: str) -> None:
        before = sftp_stall_server.live_client_transports()
        with sftp_stall_server.StallingSftpServer(stall=stall) as server:
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                with open_target(self.settings(server)):
                    self.fail("a stalled SFTP target must not open")
            elapsed = time.monotonic() - started
            self.assertTrue(server.reached.is_set(), "the client never reached the stall")
            self.assertEqual(server.connections, 1)
        self.assertLess(elapsed, self.BOUND)
        deadline = time.monotonic() + 5
        while sftp_stall_server.live_client_transports() - before and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(sftp_stall_server.live_client_transports() - before, set())

    def test_stalled_subsystem_request_times_out_and_closes_the_connection(self) -> None:
        self.assert_times_out_and_closes("subsystem")

    def test_stalled_first_sftp_request_times_out_and_closes_the_connection(self) -> None:
        self.assert_times_out_and_closes("request")


# --------------------------------------------------------------------------
# SMB (fake smbclient module)
# --------------------------------------------------------------------------


class FakeSmbClient(types.ModuleType):
    def __init__(self, *, require_session: bool = False):
        super().__init__("smbclient")
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = set()
        self.symlinks: set[str] = set()
        self.log: list[str] = []
        self.corrupt = False
        self.require_session = require_session
        self.global_cache: dict[str, dict[str, object]] = {}
        self.seen_caches: list[tuple[str, dict[str, object] | None, int]] = []
        self.global_reset_called = False
        self.register_calls: list[dict[str, object]] = []

    def _cache_for(self, connection_cache):
        return self.global_cache if connection_cache is None else connection_cache

    def _server_from_path(self, path: str) -> str:
        parts = [part for part in path.split("\\") if part]
        return parts[0].lower()

    def _record_and_check(self, op: str, path: str, *, connection_cache=None, port: int = 445) -> None:
        self.seen_caches.append((op, connection_cache, port))
        if self.require_session:
            cache = self._cache_for(connection_cache)
            key = f"{self._server_from_path(path)}:{port}"
            if key not in cache:
                raise ConnectionError(f"no active SMB session for {key}")

    def register_session(
        self,
        server,
        *,
        username=None,
        password=None,
        port=445,
        encrypt=None,
        connection_timeout=60,
        connection_cache=None,
        **kwargs,
    ):
        self.log.append(f"register {server} encrypt={encrypt}")
        call_kwargs = {
            "username": username,
            "password": password,
            "port": port,
            "encrypt": encrypt,
            "connection_timeout": connection_timeout,
            "connection_cache": connection_cache,
            **kwargs,
        }
        self.session_kwargs = call_kwargs
        self.register_calls.append({"server": server, **call_kwargs})
        cache = self._cache_for(connection_cache)
        key = f"{server.lower()}:{port}"
        existing = cache.get(key)
        if existing is not None:
            if existing.get("encrypt") and encrypt is False:
                raise ValueError("Cannot disable encryption on an already negotiated session.")
            if existing.get("username") != username:
                raise RuntimeError("Session credentials collided in shared SMB connection cache.")
        cache[key] = {"server": server, "port": port, "username": username, "encrypt": bool(encrypt)}

    def delete_session(self, server, port=445, connection_cache=None):
        self.seen_caches.append(("delete_session", connection_cache, port))
        cache = self._cache_for(connection_cache)
        cache.pop(f"{server.lower()}:{port}", None)
        self.log.append(f"delete_session {server}")

    def reset_connection_cache(self, fail_on_error=True, connection_cache=None):
        self.seen_caches.append(("reset_connection_cache", connection_cache, 0))
        if connection_cache is None:
            self.global_reset_called = True
            self.global_cache.clear()
            self.log.append("reset_connection_cache GLOBAL")
            return
        keys = sorted(connection_cache.keys())
        connection_cache.clear()
        self.log.append(f"reset_connection_cache {keys}")

    def makedirs(self, path, exist_ok=False, *, connection_cache=None, port=445):
        self._record_and_check("makedirs", path, connection_cache=connection_cache, port=port)
        parts = path.split("\\")
        for index in range(4, len(parts) + 1):
            self.dirs.add("\\".join(parts[:index]))

    def stat(self, path, follow_symlinks=True, *, connection_cache=None, port=445):
        self._record_and_check("stat", path, connection_cache=connection_cache, port=port)
        if not follow_symlinks and path in self.symlinks:
            return os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 0, 0, 0, 0, 0, 1_790_000_000, 0))
        if path in self.dirs:
            return os.stat_result((stat.S_IFDIR | 0o755,) + (0,) * 9)
        if path in self.files:
            return os.stat_result((stat.S_IFREG | 0o644, 0, 0, 0, 0, 0, len(self.files[path]), 0, 1_790_000_000, 0))
        raise FileNotFoundError(errno_enoent(), "missing")

    def lstat(self, path, *, connection_cache=None, port=445):
        self._record_and_check("lstat", path, connection_cache=connection_cache, port=port)
        if path in self.symlinks:
            return os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 0, 0, 0, 0, 0, 1_790_000_000, 0))
        if path in self.dirs:
            return os.stat_result((stat.S_IFDIR | 0o755,) + (0,) * 9)
        if path in self.files:
            return os.stat_result((stat.S_IFREG | 0o644, 0, 0, 0, 0, 0, len(self.files[path]), 0, 1_790_000_000, 0))
        raise FileNotFoundError(errno_enoent(), "missing")

    @contextmanager
    def open_file(self, path, mode="rb", *, connection_cache=None, port=445):
        self._record_and_check(f"open_file:{mode}", path, connection_cache=connection_cache, port=port)
        if "w" in mode:
            buffer = io.BytesIO()
            yield buffer
            data = buffer.getvalue()
            self.files[path] = data[:-1] + b"?" if self.corrupt and data else data
        else:
            if path not in self.files:
                raise FileNotFoundError(errno_enoent(), "missing")
            yield io.BytesIO(self.files[path])

    def replace(self, src, dst, *, connection_cache=None, port=445):
        self._record_and_check("replace", src, connection_cache=connection_cache, port=port)
        self.log.append(f"replace {src} -> {dst}")
        self.files[dst] = self.files.pop(src)

    def remove(self, path, *, connection_cache=None, port=445):
        self._record_and_check("remove", path, connection_cache=connection_cache, port=port)
        if path not in self.files:
            raise FileNotFoundError(errno_enoent(), "missing")
        del self.files[path]

    def scandir(self, path, *, connection_cache=None, port=445):
        self._record_and_check("scandir", path, connection_cache=connection_cache, port=port)
        prefix = path + "\\"
        entries = []
        for directory in self.dirs:
            if directory.startswith(prefix) and "\\" not in directory[len(prefix) :]:
                entries.append(_SmbEntry(directory[len(prefix) :], directory, True, 0))
        for name, data in self.files.items():
            if name.startswith(prefix) and "\\" not in name[len(prefix) :]:
                entries.append(_SmbEntry(name[len(prefix) :], name, False, len(data)))
        return iter(entries)


class _SmbEntry:
    def __init__(self, name, path, is_dir, size):
        self.name, self.path, self._dir, self._size = name, path, is_dir, size

    def is_dir(self, follow_symlinks=True):
        return self._dir

    def is_file(self, follow_symlinks=True):
        return not self._dir

    def stat(self, follow_symlinks=True):
        raise AssertionError("SMBDirEntry.stat() lost the port before smbprotocol 1.18; call smbclient.lstat(entry.path, **kwargs)")


class SmbTargetTests(_TempCase):
    def test_upload_readback_is_size_bounded_and_closes_owned_streams(self) -> None:
        for size in (0, 7, transport.CHUNK_SIZE + 3):
            for kind in ("exact", "short", "wrong", "excess", "io", "cancel"):
                if size == 0 and kind in {"short", "wrong"}:
                    continue
                with self.subTest(size=size, kind=kind):
                    fake = FakeSmbClient()
                    body = _UploadReadback(self, size, kind)
                    original = fake.open_file

                    @contextmanager
                    def opened(path, mode="rb", **kwargs):
                        if mode == "rb":
                            with body:
                                yield body
                        else:
                            with original(path, mode=mode, **kwargs) as stream:
                                yield stream

                    with mock.patch.dict(sys.modules, {"smbclient": fake}), mock.patch.object(fake, "open_file", side_effect=opened):
                        with open_target(self.settings()) as target:
                            if kind == "exact":
                                self.assertTrue(target.put(self.source(b"x" * size), "a.bin").verified)
                            else:
                                error = {"io": OSError, "cancel": KeyboardInterrupt}.get(kind, ArchiveVerificationError)
                                with self.assertRaises(error):
                                    target.put(self.source(b"x" * size), "a.bin")
                            self.assertEqual(bool(fake.files), kind == "exact")
                    self.assertTrue(body.closed)
                    self.assertLessEqual(body.consumed, size + transport.CHUNK_SIZE)
                    self.assertEqual(fake.log[-1], "delete_session nas.example.test")

    def settings(self, **kw) -> ArchiveTargetSettings:
        params: dict[str, object] = {
            "target_id": "smb1",
            "provider": "smb",
            "root": "jbod-ui/archive",
            "hostname": "nas.example.test",
            "share": "backups",
            "username": "backup",
            "domain": "EXAMPLE",
            "password_file": self.secret("smb-pass", "pw"),
        }
        params.update(kw)
        return ArchiveTargetSettings(**params)

    def test_missing_dependency_has_install_hint(self) -> None:
        with mock.patch.dict(sys.modules, {"smbclient": None}):
            with self.assertRaisesRegex(DependencyMissingError, "install smbprotocol"):
                with open_target(self.settings()):
                    pass

    def test_put_list_delete(self) -> None:
        fake = FakeSmbClient()
        data = os.urandom(transport.CHUNK_SIZE + 9)
        with mock.patch.dict(sys.modules, {"smbclient": fake}):
            with open_target(self.settings(smb_encrypt=True)) as target:
                self.assertTrue(target.transport_encrypted)
                stored = target.put(self.source(data), "config/c1.tar")
                listed = target.list()
                target.delete("config/c1.tar")
                target.delete("config/c1.tar")
        self.assertEqual(stored, StoredObject("config/c1.tar", len(data), _sha(data), True))
        self.assertEqual(fake.session_kwargs["username"], "EXAMPLE\\backup")
        self.assertIn(
            "replace \\\\nas.example.test\\backups\\jbod-ui\\archive\\config\\c1.tar.partial -> "
            "\\\\nas.example.test\\backups\\jbod-ui\\archive\\config\\c1.tar",
            fake.log,
        )
        self.assertEqual([item.name for item in listed], ["config/c1.tar"])
        self.assertEqual(fake.log[-1], "delete_session nas.example.test")
        self.assertEqual(fake.files, {})

    def test_corrupt_readback_removes_partial(self) -> None:
        fake = FakeSmbClient()
        fake.corrupt = True
        with mock.patch.dict(sys.modules, {"smbclient": fake}):
            with open_target(self.settings()) as target:
                self.assertFalse(target.transport_encrypted)
                with self.assertRaises(ArchiveVerificationError):
                    target.put(self.source(b"payload"), "a.bin")
        self.assertEqual(fake.files, {})

    def test_concurrent_targets_isolate_connection_caches_and_teardown(self) -> None:
        fake = FakeSmbClient(require_session=True)
        first_settings = self.settings(
            target_id="smb-a",
            root="jbod-ui/a",
            username="backup-a",
            smb_encrypt=True,
            port=1445,
        )
        second_settings = self.settings(
            target_id="smb-b",
            root="jbod-ui/b",
            username="backup-b",
            smb_encrypt=False,
            port=1445,
        )
        with mock.patch.dict(sys.modules, {"smbclient": fake}):
            with open_target(first_settings) as first:
                assert isinstance(first, transport.SmbTarget)
                with open_target(second_settings) as second:
                    assert isinstance(second, transport.SmbTarget)
                    self.assertIsNot(first._connection_cache, second._connection_cache)
                    self.assertEqual(fake.global_cache, {})
                    self.assertIn("nas.example.test:1445", first._connection_cache)
                    self.assertIn("nas.example.test:1445", second._connection_cache)
                    self.assertTrue(second.put(self.source(b"second-bytes", "b.bin"), "b.bin").verified)
                # Closing second must not tear down first's session or touch the global cache.
                self.assertEqual(second._connection_cache, {})
                self.assertIn("nas.example.test:1445", first._connection_cache)
                stored = first.put(self.source(b"first-bytes", "a.bin"), "config/a.bin")
                self.assertTrue(stored.verified)
                self.assertEqual([item.name for item in first.list()], ["config/a.bin"])
                size, digest = first.get("config/a.bin", self.tmp / "downloaded-a.bin")
                self.assertEqual((size, digest), (len(b"first-bytes"), _sha(b"first-bytes")))
                first.delete("config/a.bin")
        self.assertEqual(first._connection_cache, {})
        self.assertEqual(fake.global_cache, {})
        self.assertFalse(fake.global_reset_called)
        self.assertTrue(all(cache is not None for _op, cache, _port in fake.seen_caches))
        self.assertTrue(all(port == 1445 for op, _cache, port in fake.seen_caches if op != "reset_connection_cache"))

    def test_teardown_resets_only_own_cache_for_extra_connections_and_register_failures(self) -> None:
        fake = FakeSmbClient(require_session=True)
        with mock.patch.dict(sys.modules, {"smbclient": fake}):
            with open_target(self.settings(target_id="smb-live", root="jbod-ui/live")) as live:
                assert isinstance(live, transport.SmbTarget)
                # Simulate a DFS referral adding an extra connection to a second target's cache.
                with open_target(self.settings(target_id="smb-dfs", root="jbod-ui/dfs", username="other")) as dfs:
                    assert isinstance(dfs, transport.SmbTarget)
                    dfs._connection_cache["dfs-peer.example.test:445"] = {"server": "dfs-peer.example.test"}
                self.assertEqual(dfs._connection_cache, {})
                self.assertIn("reset_connection_cache ['dfs-peer.example.test:445']", fake.log)
                self.assertIn("nas.example.test:445", live._connection_cache)

                # Simulate register_session failing after opening a TCP connection in its own cache.
                original_register = fake.register_session

                def partial_register(server, **kwargs):
                    original_register(server, **kwargs)
                    raise PermissionError("synthetic auth failure")

                with mock.patch.object(fake, "register_session", side_effect=partial_register):
                    with self.assertRaises(PermissionError):
                        with open_target(self.settings(target_id="smb-fail", username="bad")):
                            pass
                failed_cache = fake.register_calls[-1]["connection_cache"]
                self.assertEqual(failed_cache, {})
                self.assertIn("nas.example.test:445", live._connection_cache)
                self.assertTrue(live.put(self.source(b"still-alive"), "alive.bin").verified)
        self.assertEqual(live._connection_cache, {})
        self.assertEqual(fake.global_cache, {})
        self.assertFalse(fake.global_reset_called)

    def test_real_smbclient_signatures_accept_isolated_cache_kwargs(self) -> None:
        import inspect

        import smbclient
        import smbclient._pool as smb_pool

        before_global = dict(smb_pool._SMB_CONNECTIONS)
        cache: dict[str, object] = {}
        inspect.signature(smbclient.register_session).bind(
            "nas.example.test",
            username="EXAMPLE\\backup",
            password="pw",
            port=1445,
            encrypt=True,
            connection_timeout=30,
            connection_cache=cache,
        )
        inspect.signature(smbclient.delete_session).bind(
            "nas.example.test", port=1445, connection_cache=cache
        )
        inspect.signature(smbclient.reset_connection_cache).bind(
            fail_on_error=False, connection_cache=cache
        )
        smb_kwargs = transport.SmbTarget(
            smbclient, "\\\\nas.example.test\\backups", encrypted=True, connection_cache=cache, port=1445
        )._smb_kwargs()
        self.assertIs(smb_kwargs["connection_cache"], cache)
        self.assertEqual(smb_kwargs["port"], 1445)
        inspect.signature(smbclient.makedirs).bind("\\\\nas.example.test\\backups\\sub", exist_ok=True, **smb_kwargs)
        inspect.signature(smbclient.stat).bind("\\\\nas.example.test\\backups\\sub", **smb_kwargs)
        inspect.signature(smbclient.lstat).bind("\\\\nas.example.test\\backups\\a.bin", **smb_kwargs)
        inspect.signature(smbclient.open_file).bind("\\\\nas.example.test\\backups\\a.bin", mode="wb", **smb_kwargs)
        inspect.signature(smbclient.replace).bind(
            "\\\\nas.example.test\\backups\\a.bin.partial", "\\\\nas.example.test\\backups\\a.bin", **smb_kwargs
        )
        inspect.signature(smbclient.remove).bind("\\\\nas.example.test\\backups\\a.bin", **smb_kwargs)
        inspect.signature(smbclient.scandir).bind("\\\\nas.example.test\\backups", **smb_kwargs)
        self.assertEqual(dict(smb_pool._SMB_CONNECTIONS), before_global)

    def test_list_on_custom_port_uses_explicit_lstat_with_real_smb_dir_entries(self) -> None:
        import smbclient._os as smb_os
        from smbprotocol.file_info import FileAttributes
        from smbprotocol.reparse_point import ReparseTags

        fake = FakeSmbClient(require_session=True)
        root = "\\\\nas.example.test\\backups\\jbod-ui\\archive"
        sub = f"{root}\\config"
        regular = f"{sub}\\c1.tar"
        symlink = f"{sub}\\link.tar"
        payload = b"custom-port-backup-bytes"

        def real_entry(full_path: str, attributes: int, *, ea_size: int = 0, size: int = 0, **session):
            stamp = datetime(2026, 9, 24, 10, 15, tzinfo=timezone.utc)
            info = smb_os.SMBDirEntryInformation(
                creation_time=stamp,
                last_access_time=stamp,
                last_write_time=stamp,
                change_time=stamp,
                end_of_file=size,
                allocation_size=size,
                file_attributes=attributes,
                ea_size=ea_size,
                file_id=1,
                file_name=full_path.rsplit("\\", 1)[-1],
            )
            # Since smbprotocol 1.18 an entry takes the session arguments from its file object. Only the connection is made up.
            with mock.patch("smbclient._io.get_smb_tree", return_value=(mock.MagicMock(), "")):
                return smb_os.SMBDirEntry(smb_os.SMBRawIO(full_path, **session), info)

        def real_scandir(path, *, connection_cache=None, port=445):
            fake._record_and_check("scandir", path, connection_cache=connection_cache, port=port)
            session = {"connection_cache": connection_cache, "port": port}
            if path == root:
                return iter([real_entry(sub, FileAttributes.FILE_ATTRIBUTE_DIRECTORY, **session)])
            if path == sub:
                return iter(
                    [
                        real_entry(regular, FileAttributes.FILE_ATTRIBUTE_NORMAL, size=len(payload), **session),
                        real_entry(
                            symlink,
                            FileAttributes.FILE_ATTRIBUTE_REPARSE_POINT,
                            ea_size=ReparseTags.IO_REPARSE_TAG_SYMLINK,
                            **session,
                        ),
                    ]
                )
            return iter([])

        def forbid_default_port_fallback(*_args, **_kwargs):
            raise AssertionError("The listing relied on SMBDirEntry.stat() instead of its own lstat")

        fake.dirs.update({root, sub})
        fake.files[regular] = payload
        fake.symlinks.add(symlink)

        with (
            mock.patch.dict(sys.modules, {"smbclient": fake}),
            mock.patch.object(fake, "scandir", side_effect=real_scandir),
            mock.patch.object(smb_os, "stat", side_effect=forbid_default_port_fallback),
            mock.patch.object(smb_os, "lstat", side_effect=forbid_default_port_fallback),
        ):
            with open_target(self.settings(port=1445)) as target:
                assert isinstance(target, transport.SmbTarget)
                listed = target.list()
                cache_ref = target._connection_cache

        self.assertEqual(
            listed,
            [RemoteObject("config/c1.tar", len(payload), datetime.fromtimestamp(1_790_000_000, tz=timezone.utc))],
        )
        self.assertIn(("lstat", cache_ref, 1445), fake.seen_caches)
        self.assertTrue(all(port == 1445 for op, _cache, port in fake.seen_caches if op != "reset_connection_cache"))
        self.assertTrue(all(cache is not None for _op, cache, _port in fake.seen_caches))
        self.assertEqual(fake.global_cache, {})

        # The library's own stat() keeps the port and the private cache too. Before 1.18 it lost the port.
        with mock.patch.object(smb_os, "lstat") as real_lstat:
            real_entry(regular, FileAttributes.FILE_ATTRIBUTE_NORMAL, **target._smb_kwargs()).stat()
        real_lstat.assert_called_once_with(regular, connection_cache=cache_ref, port=1445)

    def test_smb_reply_security_errors_get_safe_plain_sentence(self) -> None:
        from smbprotocol.exceptions import SMBConnectionClosed, SMBException

        from history_service.backup_archive.errors import describe_error

        expected = (
            "The SMB server sent a reply that was not correctly signed or encrypted. "
            "Check the signing and encryption settings on the server and for this destination."
        )
        for message in (
            f"Server message signature could not be verified: {'00' * 16} != {'ff' * 16}",
            "Received unencrypted response for encrypted request 42",
            "Server message signature could not be verified: nas.example.test backup-user raw-reply",
        ):
            with self.subTest(message=message):
                detail = describe_error(SMBException(message))
                self.assertEqual(detail, expected)
                for leaked in ("SMBException", "nas.example.test", "backup-user", "raw-reply", "0000", "42"):
                    self.assertNotIn(leaked, detail)

        self.assertEqual(
            describe_error(
                SMBException(
                    "Connection timeout of 60 seconds exceeded while waiting for a message id 7 response from the server"
                )
            ),
            "SMBException",
        )
        self.assertEqual(
            describe_error(SMBConnectionClosed("Server message signature could not be verified: 00 != ff")),
            "SMBConnectionClosed",
        )
        self.assertEqual(
            describe_error(RuntimeError("Received unencrypted response for encrypted request 42")),
            "RuntimeError",
        )

        fake = FakeSmbClient()
        with (
            mock.patch.dict(sys.modules, {"smbclient": fake}),
            mock.patch.object(
                fake,
                "open_file",
                side_effect=SMBException("Received unencrypted response for encrypted request 7"),
            ),
        ):
            with open_target(self.settings()) as target:
                result = target.test()
        self.assertFalse(result["ok"])
        self.assertEqual(result["detail"], expected)

    def test_failed_smb_upload_keeps_its_error_and_never_connects_again_to_clean_up(self) -> None:
        from smbprotocol.exceptions import SMBAuthenticationError, SMBConnectionClosed, SMBException

        refused = SMBException("Received unencrypted response for encrypted request 7")
        closed = SMBConnectionClosed("SMB socket was closed, cannot send or receive any more data")
        full = OSError(28, "No space left on device")
        # name, error of the upload, connection still open, whether the clean-up is tried
        for name, error, connected, cleaned in (
            ("reply refused", refused, False, False),
            ("reply refused, not closed yet", refused, True, False),
            ("connection lost", closed, False, False),
            ("socket reset, not closed yet", ConnectionResetError(104, "Connection reset by peer"), True, False),
            ("socket timeout, not closed yet", TimeoutError("timed out"), True, False),
            ("no route to host, not closed yet", OSError(errno.EHOSTUNREACH, "No route to host"), True, False),
            ("disk full", full, True, True),
        ):
            for step in ("open_file", "replace"):
                with self.subTest(name, step=step):
                    fake = FakeSmbClient()
                    connection = types.SimpleNamespace(transport=types.SimpleNamespace(connected=True))
                    register = fake.register_session

                    def signed_in(server: str, **kwargs: object) -> object:
                        register(server, **kwargs)
                        return types.SimpleNamespace(connection=connection)

                    def fail(*_args: object, **_kwargs: object) -> None:
                        connection.transport.connected = connected
                        raise error

                    with (
                        mock.patch.dict(sys.modules, {"smbclient": fake}),
                        mock.patch.object(fake, "register_session", side_effect=signed_in),
                        mock.patch.object(fake, step, side_effect=fail),
                        # What a new connection without the sign-in answers.
                        mock.patch.object(fake, "remove", side_effect=SMBAuthenticationError("no credentials")) as remove,
                        open_target(self.settings()) as target,
                        self.assertLogs("history_service.backup_archive.transport", "WARNING") as logs,
                        self.assertRaises(Exception) as caught,
                    ):
                        target.put(self.source(b"payload"), "a.bin")
                    self.assertIs(caught.exception, error)
                    self.assertEqual(remove.called, cleaned)
                    self.assertIn("could not remove an incomplete upload", logs.output[0])

    def test_smb_clean_up_uses_only_the_connection_of_the_upload(self) -> None:
        import smbclient
        from smbprotocol.connection import Connection, Dialects
        from smbprotocol.session import Session
        from smbprotocol.tree import TreeConnect

        base = "\\\\nas.example.test\\backups"
        full = OSError(errno.ENOSPC, "No space left on device")
        # name, error of the upload, whether the connection is open when it is looked at, requests sent on it
        for name, error, looks, requests in (
            ("timeout, closed late", TimeoutError(errno.ETIMEDOUT, "timed out"), [True, False], 0),
            ("no route to host, closed late", OSError(errno.EHOSTUNREACH, "No route to host"), [True, False], 0),
            ("disk full, closed late", full, [True, False], 0),
            ("disk full", full, [True], 1),
        ):
            with self.subTest(name):
                seen = iter(looks)

                class Transport:
                    send = mock.Mock(side_effect=OSError("the test ends here"))
                    close = mock.Mock()

                    @property
                    def connected(self, last: list[bool] = looks[-1:]) -> bool:
                        return next(seen, last[0])

                connection = Connection(uuid.uuid4(), "nas.example.test", 445)
                connection.transport = Transport()
                connection.dialect = Dialects.SMB_3_1_1
                connection.sequence_window["high"] = 64
                session = Session(connection, "backup", "pw")
                session.session_id = 1
                connection.session_table[1] = session
                tree = TreeConnect(session, base)
                tree.tree_connect_id = 1
                session.tree_connect_table[1] = tree
                target = transport.SmbTarget(
                    smbclient, base, encrypted=False, connection_cache={"nas.example.test:445": connection}, session=session,
                )
                with (
                    mock.patch("smbclient._pool.Connection", side_effect=AssertionError("connected again")) as again,
                    mock.patch.object(target, "_ensure_dir"),
                    mock.patch.object(smbclient, "open_file", side_effect=error),
                    self.assertLogs("history_service.backup_archive.transport", "WARNING"),
                    self.assertRaises(OSError) as caught,
                ):
                    target.put(self.source(b"payload"), "a.bin")
                self.assertIs(caught.exception, error)
                again.assert_not_called()
                self.assertEqual(Transport.send.call_count, requests)

    def test_smb_disallowed_entry_name_error_gets_safe_plain_sentence(self) -> None:
        import smbclient._io as smb_io
        from smbprotocol.exceptions import SMBOSError
        from smbprotocol.file_info import FileIdFullDirectoryInformation
        from smbprotocol.header import NtStatus

        from history_service.backup_archive.errors import describe_error

        expected = (
            "This folder can't be listed, because the server sent a file name that is empty or has a character "
            "that isn't allowed, such as a colon. "
            "Look for such a file on the server and rename it."
        )
        share_dir = "\\\\nas.example.test\\backups\\backup-user\\archive"
        directory = object.__new__(smb_io.SMBDirectoryIO)
        directory._name = share_dir

        for bad_name in ("bad:name.tar", "bad\\name.tar", "bad/name.tar", ""):
            with self.subTest(bad_name=bad_name):
                entry = FileIdFullDirectoryInformation()
                entry["file_name"] = bad_name.encode("utf-16-le")
                with self.assertRaises(SMBOSError) as caught:
                    directory._check_entry_name(entry)
                exc = caught.exception
                fake = FakeSmbClient()
                with (
                    mock.patch.dict(sys.modules, {"smbclient": fake}),
                    mock.patch.object(fake, "scandir", side_effect=exc),
                ):
                    with open_target(self.settings()) as target:
                        with self.assertRaises(SMBOSError) as listed:
                            target.list()
                detail = describe_error(listed.exception)
                self.assertEqual(detail, expected)
                for leaked in ("SMBOSError", "Invalid argument", "nas.example.test", "backup-user", "bad"):
                    self.assertNotIn(leaked, detail)

        self.assertEqual(
            describe_error(SMBOSError(NtStatus.STATUS_OBJECT_NAME_INVALID, share_dir)),
            "SMBOSError",
        )
        self.assertEqual(
            describe_error(SMBOSError(NtStatus.STATUS_NOT_A_REPARSE_POINT, share_dir)),
            "SMBOSError: Invalid argument",
        )
        self.assertEqual(
            describe_error(OSError(errno.EINVAL, "bad:name.tar", share_dir)),
            "OSError: Invalid argument",
        )


# --------------------------------------------------------------------------
# NFS (stubbed mount/umount; a real temp dir stands in for the export)
# --------------------------------------------------------------------------


class FakeMounts:
    """Tracks which directories are 'mounted' and fails umount on request."""

    def __init__(self, mount_parent: Path, *, umount_failures: int = 0, lazy_works: bool = True) -> None:
        self.mounted: set[str] = set()
        self.commands: list[list[str]] = []
        self.umount_failures = umount_failures
        self.lazy_works = lazy_works
        self.mount_fails = False
        self.mount_parent = mount_parent

    def run(self, command, label):
        self.commands.append(list(command))
        binary = os.path.basename(command[0])
        if binary == "mount":
            if self.mount_fails:
                raise transport.ArchiveTransportError(f"{label} failed: access denied")
            self.mounted.add(command[-1])
            return
        if "-l" in command:
            if self.lazy_works:
                self.mounted.discard(command[-1])
                return
            raise transport.ArchiveTransportError(f"{label} failed: target is busy")
        if self.umount_failures > 0:
            self.umount_failures -= 1
            raise transport.ArchiveTransportError(f"{label} failed: target is busy")
        self.mounted.discard(command[-1])

    def ismount(self, path):
        return str(path) in self.mounted


class NfsTargetTests(_TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.mount_parent = self.tmp / "mnt"
        self.mount_parent.mkdir()
        mock.patch.object(transport.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}").start()
        mock.patch.object(transport.time, "sleep").start()
        self.addCleanup(mock.patch.stopall)

    def settings(self) -> ArchiveTargetSettings:
        return ArchiveTargetSettings(
            target_id="nfs1",
            provider="nfs",
            root="jbod-ui",
            hostname="nfs.example.test",
            export_path="/export/backups",
            mount_options="vers=4.2",
            mount_parent=str(self.mount_parent),
        )

    def use(self, mounts: FakeMounts) -> None:
        mock.patch.object(transport, "_run_mount_command", side_effect=mounts.run).start()
        mock.patch.object(transport, "_is_mounted", side_effect=mounts.ismount).start()

    def test_mounts_for_the_block_and_removes_empty_mount_point(self) -> None:
        mounts = FakeMounts(self.mount_parent)
        self.use(mounts)
        data = b"nfs payload"
        with open_target(self.settings()) as target:
            self.assertEqual(target.provider, "nfs")
            self.assertFalse(target.transport_encrypted)
            (mount_dir,) = mounts.mounted
            stored = target.put(self.source(data), "full/b1.tar")
            self.assertEqual((Path(mount_dir) / "jbod-ui/full/b1.tar").read_bytes(), data)
            self.assertEqual([item.name for item in target.list()], ["full/b1.tar"])
            # Simulate the real unmount hiding the export's files again.
            os.unlink(Path(mount_dir) / "jbod-ui/full/b1.tar")
            os.rmdir(Path(mount_dir) / "jbod-ui/full")
            os.rmdir(Path(mount_dir) / "jbod-ui")
        self.assertTrue(stored.verified)
        self.assertEqual(
            mounts.commands[0],
            ["/usr/bin/mount", "-t", "nfs", "-o", "vers=4.2", "nfs.example.test:/export/backups", mount_dir],
        )
        self.assertEqual(mounts.commands[1], ["/usr/bin/umount", mount_dir])
        self.assertFalse(os.path.exists(mount_dir))

    def test_mount_command_output_stays_in_the_log_not_the_error(self) -> None:
        # #737: mount/umount output names the server and export. It is logged
        # locally; the error that reaches shared status carries the exit code only.
        completed = subprocess.CompletedProcess(
            ["/usr/bin/mount"], 32, stdout="", stderr="mount.nfs: SYNTHETIC-PROVIDER-REPLY nfs.example.test:/export denied\n"
        )
        with mock.patch.object(transport.subprocess, "run", return_value=completed):
            with self.assertLogs("history_service.backup_archive.transport", "WARNING") as logs:
                with self.assertRaises(transport.ArchiveTransportError) as caught:
                    transport._run_mount_command(["/usr/bin/mount"], "mount NFS archive")
        self.assertEqual(str(caught.exception), "mount NFS archive failed with exit code 32.")
        self.assertTrue(any("SYNTHETIC-PROVIDER-REPLY" in line for line in logs.output))

    def test_failed_unmount_never_deletes_files_on_the_still_mounted_export(self) -> None:
        """Data-loss regression (gcs8/switch-explorer#179).

        Every umount attempt, including the lazy one, fails, so the export stays
        mounted. The export's contents must survive: no rmtree, not even an rmdir
        of the mount point, and the error must say so.
        """

        mounts = FakeMounts(self.mount_parent, umount_failures=99, lazy_works=False)
        self.use(mounts)
        rmtree_calls: list[tuple] = []
        real_rmtree = shutil.rmtree

        def recording_rmtree(*args, **kwargs):
            rmtree_calls.append(args)
            return real_rmtree(*args, **kwargs)

        precious = mount_dir = None
        with mock.patch("shutil.rmtree", side_effect=recording_rmtree):
            with self.assertRaises(NfsUnmountError) as caught:
                with open_target(self.settings()) as target:
                    (mount_dir,) = mounts.mounted
                    # Pre-existing data on the export that the app never wrote.
                    precious = Path(mount_dir) / "someone-elses-data.db"
                    precious.write_bytes(b"irreplaceable")
                    target.put(self.source(b"x"), "full/b1.tar")
        self.assertEqual(rmtree_calls, [])
        assert precious is not None and mount_dir is not None
        self.assertEqual(precious.read_bytes(), b"irreplaceable")
        self.assertTrue((Path(mount_dir) / "jbod-ui/full/b1.tar").is_file())
        self.assertIn("still mounted", str(caught.exception))
        umounts = [cmd for cmd in mounts.commands if cmd[0].endswith("umount")]
        self.assertEqual(len(umounts), transport.NFS_UMOUNT_ATTEMPTS + 1)
        self.assertEqual(umounts[-1], ["/usr/bin/umount", "-l", mount_dir])

    def test_retry_then_lazy_unmount_succeeds(self) -> None:
        mounts = FakeMounts(self.mount_parent, umount_failures=99, lazy_works=True)
        self.use(mounts)
        with open_target(self.settings()) as target:
            (mount_dir,) = mounts.mounted
            del target
        self.assertFalse(os.path.exists(mount_dir))
        self.assertEqual(mounts.commands[-1], ["/usr/bin/umount", "-l", mount_dir])

    def test_mount_point_with_leftover_content_is_left_in_place_not_recursed(self) -> None:
        # Unmount reports success, but the directory is not empty: rmdir fails
        # and the content is kept. Cleanup never recurses.
        mounts = FakeMounts(self.mount_parent)
        self.use(mounts)
        with open_target(self.settings()):
            (mount_dir,) = mounts.mounted
        leftover = Path(mount_dir)
        leftover.mkdir(exist_ok=True)
        (leftover / "keep").write_bytes(b"k")
        transport._unmount_nfs("/usr/bin/umount", mount_dir)
        self.assertEqual((leftover / "keep").read_bytes(), b"k")

    def test_mount_failure_fails_closed_without_local_fallback(self) -> None:
        mounts = FakeMounts(self.mount_parent)
        mounts.mount_fails = True
        self.use(mounts)
        with self.assertRaisesRegex(transport.ArchiveTransportError, "mount NFS archive failed"):
            with open_target(self.settings()):
                self.fail("body must not run when the mount fails")
        self.assertEqual(list(self.mount_parent.iterdir()), [])

    def test_failed_mount_that_still_attached_is_unmounted(self) -> None:
        mounts = FakeMounts(self.mount_parent)
        real_run = mounts.run

        def mount_then_time_out(command, label):
            real_run(command, label)
            if os.path.basename(command[0]) == "mount":
                raise transport.ArchiveTransportError(f"{label} timed out.")

        mock.patch.object(transport, "_run_mount_command", side_effect=mount_then_time_out).start()
        mock.patch.object(transport, "_is_mounted", side_effect=mounts.ismount).start()
        with self.assertRaisesRegex(transport.ArchiveTransportError, "timed out"):
            with open_target(self.settings()):
                self.fail("body must not run when the mount command fails")
        self.assertEqual(mounts.mounted, set())
        self.assertTrue(any(cmd[0].endswith("umount") for cmd in mounts.commands))
        self.assertEqual(list(self.mount_parent.iterdir()), [])

    def test_mount_reporting_success_without_a_mount_is_refused(self) -> None:
        mounts = FakeMounts(self.mount_parent)
        self.use(mounts)
        mock.patch.object(transport, "_is_mounted", return_value=False).start()
        with self.assertRaisesRegex(transport.ArchiveTransportError, "refusing to write"):
            with open_target(self.settings()):
                self.fail("body must not run")
        self.assertEqual(list(self.mount_parent.iterdir()), [])

    def test_body_error_is_kept_and_unmount_still_runs(self) -> None:
        mounts = FakeMounts(self.mount_parent)
        self.use(mounts)
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with open_target(self.settings()):
                raise RuntimeError("boom")
        self.assertEqual(mounts.mounted, set())
        self.assertEqual(list(self.mount_parent.iterdir()), [])

    def test_missing_mount_binaries(self) -> None:
        with mock.patch.object(transport.shutil, "which", return_value=None):
            with self.assertRaisesRegex(DependencyMissingError, "mount and umount"):
                with open_target(self.settings()):
                    pass


# --------------------------------------------------------------------------
# S3 (fake boto3)
# --------------------------------------------------------------------------


class FakeS3ConnectionError(RuntimeError):
    pass


class FakeS3IncompleteReadError(RuntimeError):
    pass


class FakeS3ProxyConnectionError(RuntimeError):
    pass


class FakeS3SSLError(RuntimeError):
    pass


class FakeS3Client:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.objects: dict[str, dict] = {}
        self.read_sizes: list[int] = []
        self.etag_override: str | None = None
        self.corrupt_get = False
        self.get_calls = 0
        self.closed = False
        self.delete_error: Exception | None = None

    def upload_fileobj(self, fileobj, bucket, key, ExtraArgs=None, Config=None):
        chunks = []
        while True:
            chunk = fileobj.read(transport.CHUNK_SIZE)
            if not chunk:
                break
            self.read_sizes.append(len(chunk))
            chunks.append(chunk)
        data = b"".join(chunks)
        size = len(data)
        if size >= Config.multipart_threshold:
            part = Config.multipart_chunksize
            md5s = [hashlib.md5(data[i : i + part]).digest() for i in range(0, size, part)]
            etag = f"{hashlib.md5(b''.join(md5s)).hexdigest()}-{len(md5s)}"
        else:
            etag = hashlib.md5(data).hexdigest()
        self.objects[key] = {
            "data": data,
            "meta": dict((ExtraArgs or {}).get("Metadata", {})),
            "etag": etag,
        }

    def head_object(self, Bucket, Key):
        obj = self.objects[Key]
        return {
            "ContentLength": len(obj["data"]),
            "ETag": f'"{self.etag_override or obj["etag"]}"',
            "Metadata": obj["meta"],
        }

    def get_object(self, Bucket, Key):
        self.get_calls += 1
        data = self.objects[Key]["data"]
        return {"Body": io.BytesIO(data[:-1] + b"?" if self.corrupt_get else data)}

    def delete_object(self, Bucket, Key):
        if self.delete_error is not None:
            raise self.delete_error
        self.objects.pop(Key, None)

    def get_paginator(self, name):
        client = self

        class _Paginator:
            def paginate(self, Bucket, Prefix):
                yield {
                    "Contents": [
                        {"Key": key, "Size": len(obj["data"]), "LastModified": datetime(2026, 9, 24, tzinfo=timezone.utc)}
                        for key, obj in sorted(client.objects.items())
                        if key.startswith(Prefix)
                    ]
                }

        return _Paginator()

    def close(self):
        self.closed = True


class _TransferConfig:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _fake_boto_modules(clients: list[FakeS3Client]) -> dict[str, types.ModuleType]:
    boto3 = types.ModuleType("boto3")

    def client(service, **kwargs):
        assert service == "s3"
        made = FakeS3Client(**kwargs)
        clients.append(made)
        return made

    boto3.client = client
    s3 = types.ModuleType("boto3.s3")
    s3_transfer = types.ModuleType("boto3.s3.transfer")
    s3_transfer.TransferConfig = _TransferConfig
    botocore = types.ModuleType("botocore")
    botocore_config = types.ModuleType("botocore.config")
    botocore_config.Config = lambda **kwargs: ("Config", kwargs)
    botocore_exceptions = types.ModuleType("botocore.exceptions")
    for name in (
        "EndpointConnectionError",
        "ConnectTimeoutError",
        "ReadTimeoutError",
        "ConnectionClosedError",
        "HTTPClientError",
    ):
        setattr(botocore_exceptions, name, FakeS3ConnectionError)
    setattr(botocore_exceptions, "IncompleteReadError", FakeS3IncompleteReadError)
    setattr(botocore_exceptions, "ProxyConnectionError", FakeS3ProxyConnectionError)
    setattr(botocore_exceptions, "SSLError", FakeS3SSLError)
    setattr(botocore, "exceptions", botocore_exceptions)
    return {
        "boto3": boto3,
        "boto3.s3": s3,
        "boto3.s3.transfer": s3_transfer,
        "botocore": botocore,
        "botocore.config": botocore_config,
        "botocore.exceptions": botocore_exceptions,
    }


class S3TargetTests(_TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.clients: list[FakeS3Client] = []
        patcher = mock.patch.dict(sys.modules, _fake_boto_modules(self.clients))
        patcher.start()
        self.addCleanup(patcher.stop)

    def settings(self, **kw) -> ArchiveTargetSettings:
        return ArchiveTargetSettings(
            target_id="s3a",
            provider="s3",
            root="jbod-ui/archive",
            bucket="bucket-one",
            region="us-east-1",
            access_key_id_file=self.secret("s3-id", "AKIDEXAMPLE"),
            secret_access_key_file=self.secret("s3-secret", "secretexample"),
            **kw,
        )

    def test_s3_read_distinguishes_sign_in_from_one_unreadable_object(self) -> None:
        with open_target(self.settings()) as target:
            client = self.clients[0]
            for code in (
                "InvalidAccessKeyId",
                "ExpiredToken",
                "ExpiredTokenException",
                "RequestTimeTooSkewed",
                "InvalidSecurity",
                "NotSignedUp",
                "AccountProblem",
                "AllAccessDisabled",
                "NoSuchBucket",
                "NoSuchKey",
                "404",
                "AccessDenied",
            ):
                class ProviderError(RuntimeError):
                    response = {"Error": {"Code": code}}

                error = ProviderError("provider detail")
                expected = {"NoSuchKey": FileNotFoundError, "AccessDenied": RuntimeError, "404": RuntimeError}.get(code, ConnectionError)
                with self.subTest(code=code), mock.patch.object(client, "get_object", side_effect=error):
                    with self.assertRaises(expected) as caught:
                        target.get("full/a", self.tmp / "out")
                    if code in {"AccountProblem", "AllAccessDisabled", "NoSuchBucket"}:
                        self.assertEqual(str(caught.exception), "S3 archive account or bucket cannot be used.")
                    elif expected is ConnectionError:
                        self.assertEqual(str(caught.exception), "S3 archive sign-in failed.")

            error = RuntimeError("unrelated object")
            error.response = {"Error": {"Code": "NoSuchKey", "Key": "full/other"}}
            with mock.patch.object(client, "get_object", side_effect=error), self.assertRaises(RuntimeError):
                target.get("full/a", self.tmp / "out")

    def test_s3_read_connection_failure_in_request_or_body(self) -> None:
        with open_target(self.settings()) as target:
            client = self.clients[0]
            failure = FakeS3ConnectionError()
            stream_body = mock.Mock()
            stream_body.read.side_effect = failure
            incomplete_body = mock.Mock()
            incomplete_body.read.side_effect = FakeS3IncompleteReadError("truncated")
            cases = (
                ("request", failure, None),
                ("stream", {"Body": stream_body}, stream_body),
                ("incomplete_read", {"Body": incomplete_body}, incomplete_body),
            )
            with mock.patch.object(client, "get_object", side_effect=[reply for _, reply, _ in cases]):
                for phase, _reply, body in cases:
                    with self.subTest(phase=phase), self.assertRaises(ConnectionError) as caught:
                        target.get("full/a", self.tmp / "out")
                    self.assertEqual(str(caught.exception), "S3 archive location is unavailable.")
                    if body is not None:
                        body.close.assert_called_once()

    def test_delete_connection_failure_is_reported_as_location_unavailable(self) -> None:
        with open_target(self.settings()) as target:
            failure = FakeS3ConnectionError("synthetic endpoint unavailable")
            self.clients[0].delete_error = failure
            with self.assertRaisesRegex(ConnectionError, "S3 archive location is unavailable") as caught:
                target.delete("full/backup.tar.zst")
        self.assertIs(caught.exception.__cause__, failure)

    def test_delete_proxy_and_tls_failures_are_location_unavailable(self) -> None:
        for error_type in (FakeS3ProxyConnectionError, FakeS3SSLError):
            with self.subTest(error_type=error_type.__name__):
                with open_target(self.settings()) as target:
                    failure = error_type("synthetic connection setup failure")
                    self.clients[-1].delete_error = failure
                    with self.assertRaises(ConnectionError) as caught:
                        target.delete("full/backup.tar.zst")
                self.assertIs(caught.exception.__cause__, failure)

    def test_missing_dependency_has_install_hint(self) -> None:
        with mock.patch.dict(sys.modules, {"boto3": None}):
            with self.assertRaisesRegex(DependencyMissingError, "install boto3"):
                with open_target(self.settings()):
                    pass

    def test_credentials_come_from_files(self) -> None:
        with open_target(self.settings()):
            pass
        kwargs = self.clients[0].kwargs
        self.assertEqual(kwargs["aws_access_key_id"], "AKIDEXAMPLE")
        self.assertEqual(kwargs["aws_secret_access_key"], "secretexample")
        self.assertTrue(self.clients[0].closed)

    def test_small_put_verifies_by_etag_and_lists_under_prefix(self) -> None:
        data = os.urandom(transport.CHUNK_SIZE * 2 + 1)
        with open_target(self.settings()) as target:
            self.assertTrue(target.transport_encrypted)
            stored = target.put(self.source(data), "config/c1.tar")
            client = self.clients[0]
            client.objects["jbod-ui/archive-other/x.bin"] = {"data": b"x", "meta": {}, "etag": "e"}
            client.objects["jbod-ui/archive/config/c1.tar.partial"] = {"data": b"x", "meta": {}, "etag": "e"}
            listed = target.list()
            target.delete("config/c1.tar")
        # The matching ETag is the provider's checksum; nothing was read back (#1202).
        self.assertEqual(stored, StoredObject("config/c1.tar", len(data), _sha(data), True, upload_check="provider_checksum"))
        self.assertEqual(client.get_calls, 0)
        self.assertLessEqual(max(client.read_sizes), transport.CHUNK_SIZE)
        self.assertEqual(listed, [RemoteObject("config/c1.tar", len(data), datetime(2026, 9, 24, tzinfo=timezone.utc))])
        self.assertNotIn("jbod-ui/archive/config/c1.tar", client.objects)

    def test_small_object_with_opaque_etag_is_re_read(self) -> None:
        with open_target(self.settings()) as target:
            self.clients[0].etag_override = "kms-opaque"
            stored = target.put(self.source(b"payload"), "a.bin")
        self.assertTrue(stored.verified)
        self.assertEqual(self.clients[0].get_calls, 1)
        self.assertEqual(stored.upload_check, "readback")

    def test_corrupt_re_read_deletes_object_and_raises(self) -> None:
        with open_target(self.settings()) as target:
            client = self.clients[0]
            client.etag_override = "kms-opaque"
            client.corrupt_get = True
            with self.assertRaises(ArchiveVerificationError):
                target.put(self.source(b"payload"), "a.bin")
        self.assertEqual(client.objects, {})

    def test_failed_re_read_deletes_object_and_raises(self) -> None:
        with open_target(self.settings()) as target:
            client = self.clients[0]
            client.etag_override = "kms-opaque"
            with mock.patch.object(client, "get_object", side_effect=OSError("connection reset")):
                with self.assertRaises(OSError):
                    target.put(self.source(b"payload"), "a.bin")
        self.assertEqual(client.objects, {})

    def test_large_multipart_etag_verifies_without_download(self) -> None:
        size = transport.S3_MULTIPART_THRESHOLD + 3
        src = self.tmp / "big.bin"
        with open(src, "wb") as handle:
            handle.truncate(size)
        with open_target(self.settings()) as target:
            stored = target.put(src, "full/big.bin")
        self.assertTrue(stored.verified)
        self.assertEqual(self.clients[0].get_calls, 0)
        self.assertEqual(stored.upload_check, "provider_checksum")
        self.assertTrue(self.clients[0].objects["jbod-ui/archive/full/big.bin"]["etag"].endswith("-2"))

    def test_single_part_multipart_upload_at_threshold_verifies(self) -> None:
        src = self.tmp / "threshold.bin"
        with open(src, "wb") as handle:
            handle.truncate(transport.S3_MULTIPART_THRESHOLD)
        with open_target(self.settings()) as target:
            stored = target.put(src, "full/threshold.bin")
        self.assertTrue(stored.verified)
        self.assertEqual(self.clients[0].get_calls, 0)
        self.assertTrue(self.clients[0].objects["jbod-ui/archive/full/threshold.bin"]["etag"].endswith("-1"))

    def test_opaque_readback_size_bound_and_cleanup(self) -> None:
        # Finite excess makes the old EOF-only loop fail without a hanging test.
        for size in (0, 7, transport.S3_MULTIPART_THRESHOLD + 3):
            for delta in (-1, 0, 3 * transport.CHUNK_SIZE):
                if size + delta < 0:
                    continue
                with self.subTest(size=size, delta=delta):
                    class Body(io.BytesIO):
                        consumed = 0

                        def read(self, amount=-1):
                            self_test.assertGreater(amount, 0)
                            self_test.assertLessEqual(amount, transport.CHUNK_SIZE)
                            chunk = super().read(amount)
                            self.consumed += len(chunk)
                            return chunk

                    self_test = self
                    body = Body(b"x" * (size + delta))
                    with open_target(self.settings()) as target:
                        client = self.clients[-1]
                        client.etag_override = "kms-opaque"
                        with mock.patch.object(client, "get_object", return_value={"Body": body}):
                            if delta:
                                with self.assertRaises(ArchiveVerificationError):
                                    target.put(self.source(b"x" * size), "a.bin")
                            else:
                                self.assertTrue(target.put(self.source(b"x" * size), "a.bin").verified)
                        self.assertTrue(body.closed)
                        self.assertEqual(bool(client.objects), delta == 0)
                        self.assertLessEqual(body.consumed, size + transport.CHUNK_SIZE)

    def test_opaque_readback_io_failure_closes_body_and_deletes(self) -> None:
        for size in (7, transport.S3_MULTIPART_THRESHOLD + 3):
            with self.subTest(size=size), open_target(self.settings()) as target:
                body = io.BytesIO()
                client = self.clients[-1]
                client.etag_override = "kms-opaque"
                with mock.patch.object(client, "get_object", return_value={"Body": body}), \
                        mock.patch.object(body, "read", side_effect=OSError("read failed")):
                    with self.assertRaises(OSError):
                        target.put(self.source(b"x" * size), "a.bin")
                self.assertTrue(body.closed)
                self.assertEqual(client.objects, {})

    def test_large_opaque_etag_is_verified_by_streaming_readback(self) -> None:
        src = self.tmp / "large.bin"
        with open(src, "wb") as handle:
            handle.truncate(16 * 1024 * 1024 + 3)
        with open_target(self.settings()) as target:
            self.clients[0].etag_override = "kms-opaque"
            stored = target.put(src, "full/large.bin")
        self.assertTrue(stored.verified)
        self.assertEqual(self.clients[0].get_calls, 1)
        self.assertEqual(stored.upload_check, "readback")

    def test_get_stops_once_download_exceeds_limit(self) -> None:
        data = b"x" * (transport.CHUNK_SIZE * 3)
        reads: list[int] = []

        class Body(io.BytesIO):
            def read(self, size=-1):
                chunk = super().read(size)
                reads.append(len(chunk))
                return chunk

        body = Body(data)
        local = self.tmp / "fetched.bin"
        with open_target(self.settings()) as target:
            client = self.clients[0]
            client.objects["jbod-ui/archive/full/a.bin"] = {"data": data, "meta": {}, "etag": "e"}
            client.get_object = lambda Bucket, Key: {"Body": body}
            with self.assertRaisesRegex(transport.ArchiveDownloadTooLargeError, "larger than expected"):
                target.get("full/a.bin", local, limit=transport.CHUNK_SIZE + 1)
        self.assertEqual(sum(reads), transport.CHUNK_SIZE * 2)
        self.assertFalse(local.exists())

    def test_plain_http_endpoint_is_labelled_unencrypted(self) -> None:
        with open_target(self.settings(endpoint_url="http://minio.example.test:9000")) as target:
            self.assertFalse(target.transport_encrypted)
        self.assertEqual(self.clients[0].kwargs["endpoint_url"], "http://minio.example.test:9000")

    def test_probe(self) -> None:
        with open_target(self.settings()) as target:
            result = target.test()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.clients[0].objects, {})


if __name__ == "__main__":
    unittest.main()
