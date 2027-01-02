"""A killed restore says so until its files are one generation again (#1967).

The real import runs in a child that is killed before a file operation. Then
the next start is asked what it says, and its advice is followed. All data is
made up and lives in a temporary folder.
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from admin_service import route_support
from admin_service.services.maintenance import AdminMaintenanceService
from app.config import Settings
from history_service import restore_marker, restore_recovery, store_backup, work_folders
from history_service import store as store_module
from history_service.config import HistorySettings, get_history_settings
from history_service.migration_lock import HistoryWriteLockBusy, history_write_lock
from history_service.segment_catalog import activation_pending_path
from history_service.segment_migration import migrate_segmented_history
from history_service.startup import HistoryStartupError
from history_service.store import HistoryStore
from history_service.store_backup import HistoryBackupError
from history_service.system_backup import (
    HISTORY_DB_KEY,
    SSH_KEYS_KEY,
    TLS_TRUST_KEY,
    SystemBackupService,
    _ImportActivationTransaction,
    default_backup_included_paths,
)

REPOSITORY = Path(__file__).resolve().parents[1]
PASSPHRASE = "made-up-restore-passphrase-1967"
FINISHED, REFUSED = 24, 25
# Every call that can change what the next start finds. Killing before each one
# also covers the moment after the one before it.
CHANGES = ("replace", "link")
if os.getenv("RESTORE_KILL_EVERYWHERE"):  # Several minutes; by hand after a change of the restore.
    CHANGES = (
        "replace", "rename", "link", "unlink", "remove", "rmdir", "mkdir", "open", "write", "pwrite", "fsync",
        "chmod", "fchmod", "chown", "fchown", "truncate",
    )


def rows(database: Path) -> list[str]:
    with closing(sqlite3.connect(database)) as connection:
        return [name for (name,) in connection.execute("SELECT event_type FROM slot_events ORDER BY id")]


def contents(folder: Path) -> dict[str, bytes]:
    return {str(path.relative_to(folder)): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()}


def damaged_files(result: dict[str, Any]) -> list[str]:
    """What a restore says it set aside as damaged, without the rest of the earlier History."""
    return [path for path in result["set_aside_history_files"] if ".damaged-before-restore-" in path]


class Deployment:
    """The folders of one installation, with every kind of file a full backup restores."""

    def __init__(self, root: Path, *, segmented: bool) -> None:
        self.root = root
        self.config, self.data, self.history, self.temp = (root / n for n in ("config", "data", "history", "work"))
        self.database = self.history / "history.db"
        self.segments = self.history / "segments" if segmented else None

    def fill(self, label: str) -> Deployment:
        for folder in (self.config / "ssh", self.config / "tls", self.data, self.history, self.temp):
            folder.mkdir(parents=True)
        # An own path: without config.yaml the next restore could not find it.
        mapping = self.data / "own" / "bays.json"
        mapping.parent.mkdir()
        (self.config / "config.yaml").write_text(
            f"app:\n  refresh_interval_seconds: {31 if label == 'old' else 32}\npaths:\n  mapping_file: {mapping}\n"
        )
        (self.config / "runtime-overrides.yaml").write_text(
            f"app:\n  source_bundle_cache_ttl_seconds: {61 if label == 'old' else 62}\n"
        )
        # Exercise both directory swaps: populated key folders now stay untouched.
        for folder, name in (("ssh", "new_key"), ("tls", "new.pem")):
            if label == "old":
                (self.config / folder / ".gitkeep").touch()
            else:
                (self.config / folder / name).write_bytes(os.urandom(48))
        mapping.write_text('{"slot_mappings": {}}\n' if label == "old" else '{"slot_mappings": {} }\n')
        store = HistoryStore(str(self.database))
        with closing(store._connect()) as connection, connection:
            for day in (1, 2):
                connection.execute(
                    "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, slot_label, event_type,"
                    " details_json) VALUES (?, 'made-up', 'shelf', 1, '1', ?, '{}')",
                    (f"2025-01-0{day}T00:00:00+00:00", f"{label}-{day}"),
                )
        if self.segments is not None:
            migrate_segmented_history(
                source=self.database, segments_directory=self.segments, cutoff="2025-01-02T00:00:00+00:00",
                key_id=f"{label}-key", apply=True,
            )
        return self

    def environment(self) -> dict[str, str]:
        return {
            "APP_CONFIG_PATH": str(self.config / "config.yaml"), "TMPDIR": str(self.temp),
            "HISTORY_SQLITE_PATH": str(self.database), "APP_SERVICE_ROLE": "admin",
            "HISTORY_SEGMENT_CATALOG_PATH": str(self.segments / "catalog.json") if self.segments else "",
        }

    def store(self, *, initialize: bool = False) -> HistoryStore:
        return HistoryStore(
            str(self.database), recover_unreadable_database=initialize, initialize=initialize,
            segment_catalog_path=self.segments / "catalog.json" if self.segments else None,
        )

    def service(self) -> SystemBackupService:
        return SystemBackupService(HistorySettings(sqlite_path=str(self.database)), self.store())

    def settings_label(self) -> str:
        """``old`` or ``new`` only if every restored file is from that generation."""
        found = set()
        text = {name: (self.config / name).read_text() if (self.config / name).exists() else ""
                for name in ("config.yaml", "runtime-overrides.yaml")}
        found.add({31: "old", 32: "new"}.get(int((re.findall(r"seconds: (\d+)", text["config.yaml"]) or [0])[0])))
        found.add({61: "old", 62: "new"}.get(
            int((re.findall(r"seconds: (\d+)", text["runtime-overrides.yaml"]) or [0])[0])))
        for folder, suffix in ((self.config / "ssh", "_key"), (self.config / "tls", ".pem")):
            names = {name.removesuffix(suffix) for name in os.listdir(folder)} if folder.is_dir() else {None}
            found |= {"old"} if names == {".gitkeep"} else names
        mapping = self.data / "own" / "bays.json"
        found.add({22: "old", 23: "new"}.get(mapping.stat().st_size) if mapping.exists() else None)
        return found.pop() if len(found) == 1 and None not in found else "mixed"

    def history_label(self) -> str:
        if not self.database.exists():
            return "missing"
        copy = Path(tempfile.mkdtemp(dir=self.root)) / "history.db"
        for suffix in ("", "-wal", "-journal"):
            if Path(f"{self.database}{suffix}").exists():
                shutil.copyfile(f"{self.database}{suffix}", f"{copy}{suffix}")
        found = rows(copy)
        if self.segments is not None and self.segments.is_dir():
            for segment in self.segments.glob("[!.]*.sqlite3"):
                found += rows(segment)
        return {("old-1", "old-2"): "old", ("new-1", "new-2"): "new"}.get(tuple(sorted(found)), "mixed")

    def leftovers(self) -> list[str]:
        return sorted(
            str(path.relative_to(self.root)) for folder in (self.config, self.data, self.history, self.temp)
            for path in folder.rglob("*")
            if re.search(r"\.(previous|restore)-|\.restore$|import-seal|restore-interrupted|truenas-jbod-ui-", path.name)
        )


@unittest.skipUnless(hasattr(os, "fork"), "needs fork to model process loss")
class KilledRestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._directory.cleanup)
        cls.base = Path(cls._directory.name)
        cls.archives = {}
        for kind in ("ordinary", "segmented"):
            Deployment(cls.base / "app", segmented=kind == "segmented").fill("old")
            (cls.base / "app").rename(cls.base / f"old-{kind}")
            # A backup of the same installation, so that its own paths are the same.
            source = Deployment(cls.base / "app", segmented=kind == "segmented").fill("new")
            with patch.dict(os.environ, source.environment()), patch.object(tempfile, "tempdir", str(source.temp)):
                artifact = source.service().export_bundle_to_file(
                    packaging="tar.zst", encrypt=True, passphrase=PASSPHRASE,
                    included_paths=[*default_backup_included_paths(), SSH_KEYS_KEY, TLS_TRUST_KEY],
                )
                cls.archives[kind] = Path(shutil.copy(artifact.path, cls.base / f"{kind}.archive"))
                artifact.cleanup()
                artifact = source.service().export_bundle_to_file(
                    packaging="tar.zst", encrypt=True, passphrase=PASSPHRASE,
                    included_paths=["config_file", "runtime_overrides_file", SSH_KEYS_KEY],
                )
                cls.archives[f"{kind} settings"] = Path(shutil.copy(artifact.path, cls.base / f"{kind}-settings.archive"))
                artifact.cleanup()
                artifact = source.service().export_bundle_to_file(
                    packaging="tar.zst", encrypt=True, passphrase=PASSPHRASE, included_paths=[HISTORY_DB_KEY])
                cls.archives[f"{kind} history"] = Path(shutil.copy(artifact.path, cls.base / f"{kind}-history.archive"))
                artifact.cleanup()
            shutil.rmtree(source.root)

    def install(self, kind: str) -> Deployment:
        shutil.rmtree(self.base / "app", ignore_errors=True)
        shutil.copytree(self.base / f"old-{kind}", self.base / "app")
        target = Deployment(self.base / "app", segmented=kind == "segmented")
        self.enterContext(patch.dict(os.environ, target.environment()))
        self.enterContext(patch.object(tempfile, "tempdir", str(target.temp)))
        get_history_settings.cache_clear()
        self.addCleanup(get_history_settings.cache_clear)
        return target

    def restore(self, target: Deployment, kind: str) -> dict[str, Any]:
        return target.service().import_bundle_from_file(self.archives[kind], passphrase=PASSPHRASE)

    def killed(
        self, target: Deployment, kind: str, step: int | str | Path, *, calls: tuple[str, ...] = CHANGES, fail: bool = False,
        recover: bool = False, choice: str | None = None,
    ) -> str | None:
        """Restore in a child and kill it before change ``step``, a count, name fragment or exact path.

        Returns that change, or None if the restore got to the end.
        """
        read_end, write_end = os.pipe()
        child = os.fork()
        if child == 0:  # pragma: no cover - runs only in the child
            code = REFUSED
            try:
                seen = 0
                started = recover or choice is not None

                def wrap(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
                    def call(*args: Any, **kwargs: Any) -> Any:
                        nonlocal seen
                        if started and not (name == "open" and not args[1:2]) and not (
                            name == "open" and not args[1] & (os.O_CREAT | os.O_WRONLY | os.O_RDWR)
                        ):
                            seen += 1
                            change = f"{name} {args[0]}"
                            if (seen == step or (isinstance(step, str) and step in change)
                                    or (isinstance(step, Path) and step == args[0])):
                                os.write(write_end, change[-300:].encode())
                                os.kill(os.getpid(), signal.SIGKILL)
                        return original(*args, **kwargs)
                    return call

                write_marker = restore_marker.RestoreMarker.write

                def start(*args: Any) -> None:
                    nonlocal started
                    started = True
                    write_marker(*args)

                patches = [patch.object(restore_marker.RestoreMarker, "write", start)]
                patches += [patch.object(os, name, wrap(name, getattr(os, name))) for name in calls]
                rename = HistoryStore._rename_at2
                patches.append(patch.object(HistoryStore, "_rename_at2", staticmethod(wrap("renameat2", rename))))
                if fail:
                    patches.append(patch.object(
                        _ImportActivationTransaction, "commit", side_effect=RuntimeError("made-up failure")))
                for active in patches:
                    active.start()
                if choice:
                    restore_recovery.settle(target.store(), choice)
                elif recover:
                    self.recover_prior(target)
                else:
                    self.restore(target, kind)
                code = FINISHED
            except Exception:
                if not fail:
                    traceback.print_exc()
            finally:
                os._exit(code)
        os.close(write_end)
        with os.fdopen(read_end) as pipe:
            step_name = pipe.read()
        _, status = os.waitpid(child, 0)
        if os.WIFSIGNALED(status):
            return step_name or "?"
        self.assertEqual(os.waitstatus_to_exitcode(status), REFUSED if fail else FINISHED)
        return None

    def notices(self, target: Deployment) -> dict[str, str | None]:
        found: dict[str, str | None] = {
            "admin": restore_marker.notice("admin", target.config, target.history),
            "ui": restore_marker.notice("ui", target.config),
        }
        try:
            target.store(initialize=True)
            found["history"] = None
        except HistoryStartupError as error:
            found["history"] = error.reason
        return found

    def follow(self, target: Deployment, kind: str, notice: str) -> str:
        """Do what Admin says."""
        if "Restore the same backup again" in notice:
            self.restore(target, kind)
            return "restored again"
        command = re.search(r"enclosure-admin (scripts/rotate_segmented_history\.py .*?--apply)", notice)
        self.assertIsNotNone(command, notice)
        done = subprocess.run(
            [sys.executable, *shlex.split(command.group(1))], cwd=REPOSITORY, capture_output=True, text=True,
            env={**os.environ, **target.environment(), "PYTHONPATH": str(REPOSITORY)},
        )
        # 3: done, and it lists what a kill inside a deletion left for a person to compare (#1196).
        self.assertIn(done.returncode, (0, 3), done.stdout + done.stderr)
        return "command"

    def check_exports_name_the_interruption(self, target: Deployment, step: str) -> None:
        for export in (target.service().export_bundle, target.service().export_debug_bundle):
            with self.assertRaisesRegex(HistoryBackupError, r"restore was interrupted.*(Admin|Restart History)", msg=step):
                export(packaging="tar.zst", included_paths=[HISTORY_DB_KEY])

    def check_next_start(self, target: Deployment, kind: str, step: str) -> tuple[str, str, str]:
        """The state after the kill, what was said, and the state after following it."""
        restore_marker.remove_abandoned_work_folders(target.config, target.history)
        before = f"{target.settings_label()} settings, {target.history_label()} history"
        notices = self.notices(target)
        kept = set(target.temp.iterdir())
        if notices["history"] is not None:
            self.check_exports_name_the_interruption(target, step)
            self.assertEqual(set(target.temp.iterdir()), kept, step)
        else:
            store_backup.require_no_pending_recovery(target.store())  # History was not touched, or is whole.
        if notices["admin"] is None:
            self.assertEqual(set(notices.values()), {None}, step)
            self.assertIn(before, ("old settings, old history", "new settings, new history"), step)
            self.assertEqual(kept, set(), step)
            return before, "nothing", before
        for role, notice in notices.items():
            if notice is None:
                # Between the two markers nothing is replaced yet, or everything is.
                self.assertIn(before, ("old settings, old history", "new settings, new history"), (step, role))
            else:
                self.assertIn("A restore was interrupted", notice, (step, role))
        for attempt in restore_marker.read(target.config) or ():
            for path in restore_marker.earlier_files([attempt]):
                self.assertTrue(path.exists(), (step, path))
        for path in target.root.rglob("*.previous-*"):
            if ".segmented-restore-retired-" in str(path):
                continue  # The restore had finished and was deleting it.
            # Of two interrupted restores only the copy from before the first one counts.
            self.assertIn(str(path).split(".previous-")[0] + ".previous-", notices["admin"], step)
        if kind == "ordinary":
            # The app never starts as a new installation.
            self.assertTrue((target.config / "config.yaml").exists(), step)
            self.assertTrue((target.data / "own" / "bays.json").exists(), step)
        advice = self.follow(target, kind, notices["admin"])
        after = f"{target.settings_label()} settings, {target.history_label()} history"
        self.assertIn(after, ("old settings, old history", "new settings, new history"), step)
        restore_marker.remove_abandoned_work_folders(target.config, target.history)
        self.assertEqual(target.leftovers(), [], step)
        self.assertEqual(set(self.notices(target).values()), {None}, step)
        return before, advice, after

    def kill_everywhere(self, kind: str, **options: Any) -> list[tuple[str, str, str, str]]:
        results = []
        for step in range(1, 1000):
            target = self.install(kind)
            name = self.killed(target, kind, step, **options)
            if name is None:
                expected = "old" if options.get("fail") else "new"
                self.assertEqual((target.settings_label(), target.history_label()), (expected, expected))
                self.assertEqual(target.leftovers(), [])
                self.assertEqual(set(self.notices(target).values()), {None})
                return results
            with self.subTest(kind=kind, step=step, before=name, **options):
                results.append((name, *self.check_next_start(target, kind, f"{step}: {name}")))
        self.fail("The restore never finished.")

    def test_every_change_of_an_ordinary_restore(self) -> None:
        results = self.kill_everywhere("ordinary")
        self.assertTrue(any("mixed" in before for _, before, _, _ in results))

    def test_every_change_of_a_segmented_restore(self) -> None:
        results = self.kill_everywhere("segmented")
        self.assertEqual({advice for *_, advice, _ in results}, {"nothing", "command", "restored again"})

    def leave_wal(self, target: Deployment) -> None:
        subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
writer = sqlite3.connect(sys.argv[1])
writer.execute('PRAGMA journal_mode=WAL')
writer.execute("UPDATE slot_events SET event_type='last write'")
writer.commit()
os._exit(0)
""", target.database], check=True, timeout=10)
        self.assertGreater(Path(f"{target.database}-wal").stat().st_size, 0)

    def damage_log_only(self, target: Deployment, suffix: str) -> None:
        # A valid main file, but SQLite replays a bad page from the log.
        with closing(sqlite3.connect(target.database, isolation_level=None)) as db:
            size, = db.execute("PRAGMA page_size").fetchone()
            if suffix == "-journal":
                db.executescript("PRAGMA journal_mode=DELETE; PRAGMA synchronous=OFF; BEGIN; PRAGMA user_version=42;")
                journal = Path(f"{target.database}-journal")
                data = bytearray(journal.read_bytes())
                db.rollback()
                sector, = struct.unpack_from(">I", data, 20)
                page = sector + 4
                data[page:page + 128] = b"\xff" * 128
                seed, = struct.unpack_from(">I", data, 12)
                checksum = seed + sum(data[page + i] for i in range(size - 200, 0, -200))
                struct.pack_into(">I", data, page + size, checksum & 0xffffffff)
                journal.write_bytes(data)
                return
            root, = db.execute("SELECT rootpage FROM sqlite_master WHERE name='slot_events'").fetchone()
        self.leave_wal(target)
        wal = Path(f"{target.database}-wal")
        data = bytearray(wal.read_bytes())
        # Keep the cumulative SQLite checksum valid so the bad frame is read.
        a, b = struct.unpack_from(">II", data, 24)
        for pos in range(32, len(data), 24 + size):
            if struct.unpack_from(">I", data, pos)[0] == root:
                data[pos + 24:pos + 152] = b"\xff" * 128
            frame = data[pos:pos + 8] + data[pos + 24:pos + 24 + size]
            for x, y in struct.iter_unpack(">II" if data[3] & 1 else "<II", frame):
                a = (a + x + b) & 0xffffffff
                b = (b + y + a) & 0xffffffff
            struct.pack_into(">II", data, pos + 16, a, b)
        wal.write_bytes(data)

    def test_a_copy_is_named_only_once_the_damaged_database_has_moved(self) -> None:
        name = f"{'h' * 190}.db"  # Near the longest one that leaves room for the record's suffix.
        scandir = os.scandir
        for renames, moved in ((1, False), (2, True)):
            target = self.install("ordinary")
            target.database = target.database.rename(target.history / name)
            with patch.dict(os.environ, target.environment()):
                target.database.write_bytes(b"damaged history" * 20)
                self.assertIsNotNone(self.killed(target, "ordinary", renames, calls=()))
                self.assertEqual(target.database.exists(), not moved)
                record, = target.history.glob("*.before-restore-*.pending")
                notes = sorted((record.name, restore_marker.NAME))
                for first in notes:
                    def ordered(path: Any, first: str = first) -> Any:
                        with scandir(path) as entries:
                            return nullcontext(sorted(entries, key=lambda entry: entry.name != first))

                    with self.subTest(moved=moved, first=first), patch("history_service.store.os.scandir", ordered):
                        said = self.notices(target)["history"] or ""
                        self.assertEqual(".before-restore-" in said, moved, said)
                        for export in (target.service().export_bundle, target.service().export_debug_bundle):
                            with self.assertRaises(HistoryBackupError) as raised:
                                export(packaging="tar.zst", included_paths=[HISTORY_DB_KEY])
                            self.assertEqual(str(raised.exception), store_backup.RESTORE_PENDING)
                (target.history / restore_marker.NAME).unlink()
                with self.assertRaises(HistoryBackupError) as raised:
                    target.service().export_bundle(packaging="tar.zst", included_paths=[HISTORY_DB_KEY])
                self.assertEqual(str(raised.exception), store_backup.RESTORE_AGAIN)

    def test_a_retry_keeps_the_main_file_with_its_damaged_log(self) -> None:
        for kind, suffix in (("segmented", "-wal"), ("segmented", "-journal"), ("ordinary", "-wal"), ("ordinary", "-journal")):
            with self.subTest(kind=kind, suffix=suffix):
                target = self.install(kind)
                self.damage_log_only(target, suffix)
                before = {p.name: p.read_bytes() for p in target.history.glob("history.db*")
                          if p.name.endswith((".db", "-wal", "-shm", "-journal"))}
                # Only count the evidence renames. The main file moves last.
                self.assertIsNotNone(self.killed(target, kind, len(before), calls=()))
                record, = target.history.glob("history.db.*before-restore-*.pending")
                stem = record.with_suffix("")
                self.assertTrue(Path(f"{stem}{suffix}").exists())
                self.assertEqual(target.database.read_bytes(), before["history.db"])
                result = self.restore(target, kind)
                if kind == "ordinary":  # The log goes back first, then the whole set gets the name of this restore.
                    main, = (p for p in result["set_aside_history_files"] if Path(p).read_bytes() == before["history.db"])
                    self.assertFalse(list(target.history.glob(f"{stem.name}*")))
                    stem = Path(main)
                expected = {p.replace("history.db", str(stem)): data for p, data in before.items()}
                self.assertCountEqual([p for p in result["set_aside_history_files"] if p.startswith(str(stem))], expected)
                for path, data in expected.items():
                    self.assertEqual(Path(path).read_bytes(), data)
                self.assertEqual(target.history_label(), "new")

    def test_segmented_restore_keeps_and_lists_the_damaged_files(self) -> None:
        for suffixes in (("", "-wal", "-shm"), ("",), ("", "-journal", "-wal", "-shm")):
            with self.subTest(suffixes=suffixes):
                target = self.install("segmented")
                if "-wal" in suffixes:
                    self.leave_wal(target)
                if "-journal" in suffixes:
                    Path(f"{target.database}-journal").write_bytes(b"unfinished")
                target.database.write_bytes(b"damaged history" * 20)
                pause = Path(f"{target.database}.collection-paused")
                pause.touch()
                before = {s: Path(f"{target.database}{s}").read_bytes() for s in suffixes}
                result = self.restore(target, "segmented")
                self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))
                self.assertFalse(pause.exists())
                kept, = target.history.glob("history.db.damaged-before-restore-*Z")
                self.assertCountEqual(damaged_files(result), [f"{kept}{s}" for s in suffixes])
                self.assertEqual({s: Path(f"{kept}{s}").read_bytes() for s in suffixes}, before)
                self.assertEqual(set(self.notices(target).values()), {None})

    def test_ordinary_restore_always_keeps_the_earlier_history(self) -> None:
        for state, change in (
            ("sound", lambda target: None),
            ("open log", self.leave_wal),
            ("paused", lambda target: target.store().record_collection_pause(datetime.now(timezone.utc))),
        ):
            for step in (None, self.base / "app/history/history.db", ".pending"):  # Its rename, and the last step.
                with self.subTest(state=state, step=step):
                    target = self.install("ordinary")
                    change(target)
                    suffixes = [s for s in ("", "-wal") if Path(f"{target.database}{s}").exists()]
                    before = [Path(f"{target.database}{s}").read_bytes() for s in suffixes]
                    with self.assertRaisesRegex(RuntimeError, "made up"), patch.object(
                        _ImportActivationTransaction, "commit", side_effect=RuntimeError("made up")
                    ):
                        self.restore(target, "ordinary")
                    self.assertEqual([Path(f"{target.database}{s}").read_bytes() for s in suffixes], before)
                    if step is not None:  # Killed there. Then the same backup again, as Admin says.
                        self.assertIsNotNone(self.killed(target, "ordinary", step, calls=("unlink",)))
                    said = self.restore(target, "ordinary")["set_aside_history_files"]
                    self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))
                    kept, = (path for path in said if Path(path).read_bytes() == before[0])  # Named, also after the kill.
                    self.assertRegex(kept, r"/history\.db\.before-restore-[0-9a-f]{32}$")
                    self.assertLessEqual({f"{kept}{s}" for s in suffixes}, set(said))
                    again = self.restore(target, "ordinary")["set_aside_history_files"]
                    self.assertEqual(set(said) & set(again), set())
                    self.assertEqual([Path(f"{kept}{s}").read_bytes() for s in suffixes], before)
                    self.assertEqual(set(self.notices(target).values()), {None})

    def test_segmented_restore_always_keeps_the_earlier_history(self) -> None:
        def recovery_notice(target: Deployment, at: str) -> None:
            with closing(sqlite3.connect(target.database)) as db, db:
                db.execute("INSERT INTO history_maintenance_state (name, backup_at, state) VALUES ('quarantine_recovery', ?, 'ready')", (at,))

        for state, change in (
            ("sound", lambda target: None),
            ("paused", lambda target: target.store().record_collection_pause(datetime.now(timezone.utc))),
            ("recovery required", lambda target: recovery_notice(target, "2026-01-01T00:00:00+00:00")),
            ("odd timestamp", lambda target: recovery_notice(target, "0001-01-01T00:00:00+01:00")),
        ):
            for finish in (False, True):  # After a kill between the database and the segments.
                with self.subTest(state=state, finish=finish):
                    target = self.install("segmented")
                    change(target)
                    before = (target.database.read_bytes(), contents(target.segments))
                    if finish:
                        self.assertIsNotNone(self.killed(target, "segmented", "/.segments.previous-", calls=("replace",)))
                        said = restore_recovery.settle(target.store(), "finish")["detail"]
                    else:
                        said = str(self.restore(target, "segmented")["set_aside_history_files"])
                    self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))
                    database, = target.history.glob("history.db.before-restore-*")
                    segments, = target.history.glob("segments.before-restore-*")
                    self.assertEqual((database.read_bytes(), contents(segments)), before)
                    self.assertIn(str(database), said)
                    self.assertIn(str(segments), said)
                    self.assertEqual(set(self.notices(target).values()), {None})
        for name in ("s" * 210, "\u00e9" * 105):  # Longer, and the restore's own names don't fit.
            kept = restore_marker.before_restore(Path(name), "0" * 32).name
            self.assertIn(len(kept.encode()), (254, 255))  # Half a character can't be encoded.

    def test_admin_refuses_a_restore_that_would_delete_backups(self) -> None:
        target = self.install("segmented")
        inside, link = target.segments / "backups", target.root / "link"
        inside.mkdir()
        (inside / "earlier.enc").write_bytes(b"backup")
        link.symlink_to(inside)
        caches = (get_history_settings, route_support.get_history_store, route_support.get_backup_service)
        for cached in caches:
            self.addCleanup(cached.cache_clear)
        for setting, folder in (
            ("SCHEDULED_BACKUP_DIR", inside), ("SCHEDULED_BACKUP_DIR", link), ("SCHEDULED_BACKUP_DIR", os.path.relpath(inside)),
            ("SCHEDULED_BACKUP_DIR", target.history), ("HISTORY_BACKUP_DIR", inside), ("HISTORY_LONG_TERM_BACKUP_DIR", inside),
        ):
            with self.subTest(setting=setting, folder=folder), patch.dict(os.environ, {setting: str(folder)}):
                for cached in caches:
                    cached.cache_clear()
                service = AdminMaintenanceService(route_support.get_backup_service(), Mock(), clean_backup_targets=())
                before = contents(target.root)
                with self.assertRaises(ValueError) as refused:
                    service.import_bundle_from_file(self.archives["segmented"], passphrase=PASSPHRASE)
                for named in (f"{folder} and {target.segments} ", setting, "Nothing was changed"):
                    self.assertIn(named, str(refused.exception))
                self.assertEqual(contents(target.root), before)

    def test_segmented_rollback_recovers_the_last_write_from_the_wal(self) -> None:
        target = self.install("segmented")
        with closing(sqlite3.connect(target.database)) as db:
            page, = db.execute("SELECT rootpage FROM sqlite_master WHERE name='slot_events'").fetchone()
            size, = db.execute("PRAGMA page_size").fetchone()
        self.leave_wal(target)
        # Only the committed WAL has a readable copy of this page. Checking
        # the main file alone would set it aside instead of checkpointing it.
        with target.database.open("r+b") as stream:
            stream.seek((page - 1) * size)
            stream.write(b"X" * 64)
        with patch.object(_ImportActivationTransaction, "commit", side_effect=RuntimeError("made up")):
            self.assertRaisesRegex(RuntimeError, "made up", self.restore, target, "segmented")
        self.assertFalse(Path(f"{target.database}-wal").exists())
        self.assertEqual(rows(target.database), ["last write"])
        self.assertEqual(list(target.history.glob("*.damaged-before-restore-*")), [])

    def test_segmented_clean_stop_needs_no_space_for_a_hot_copy(self) -> None:
        copy = shutil.copyfile
        for empty_wal in (False, True):
            with self.subTest(empty_wal=empty_wal):
                target = self.install("segmented")
                if empty_wal:
                    with closing(sqlite3.connect(target.database)) as db:
                        db.execute("PRAGMA journal_mode=WAL")
                    Path(f"{target.database}-wal").touch()

                def no_hot_copy(source, destination, **kwargs):
                    self.assertNotEqual(Path(source), target.database)
                    return copy(source, destination, **kwargs)

                with patch.object(shutil, "copyfile", no_hot_copy):
                    result = self.restore(target, "segmented")
                self.assertEqual(damaged_files(result), [])
                self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))

    def test_segmented_restore_checkpoints_a_wal_when_the_copy_runs_out_of_space(self) -> None:
        target = self.install("segmented")
        self.leave_wal(target)
        copy = shutil.copyfile

        def full(source, destination, **kwargs):
            if Path(source) == target.database:
                raise OSError(errno.ENOSPC, "No space left on device")
            return copy(source, destination, **kwargs)

        with patch.object(shutil, "copyfile", full), self.assertLogs(level="WARNING") as logs:
            result = self.restore(target, "segmented")
        self.assertIn("checkpoint", " ".join(logs.output).lower())
        self.assertEqual(damaged_files(result), [])
        self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))

    def test_segmented_checkpoint_without_copy_space_preserves_btree_damage(self) -> None:
        copy, usage = shutil.copyfile, shutil.disk_usage
        for fault in (None, errno.ENOSPC, errno.EDQUOT):
            with self.subTest(fault=fault):
                target = self.install("segmented")
                with closing(sqlite3.connect(target.database)) as db:
                    page, = db.execute("SELECT rootpage FROM sqlite_master WHERE name='metric_samples'").fetchone()
                    size, = db.execute("PRAGMA page_size").fetchone()
                self.leave_wal(target)
                offset = (page - 1) * size
                with target.database.open("r+b") as stream:
                    stream.seek(offset)
                    stream.write(b"\xff" * 128)

                def space(path):
                    info = usage(path)
                    return info._replace(free=0) if fault is None and Path(path).name == "rollback" else info

                def fail(source, destination, **kwargs):
                    if Path(source) == target.database:
                        Path(destination).write_bytes(b"partial")
                        raise OSError(fault, "copy full")
                    return copy(source, destination, **kwargs)

                with patch.object(shutil, "disk_usage", space), patch.object(shutil, "copyfile", fail):
                    result = self.restore(target, "segmented")
                kept, = map(Path, damaged_files(result))
                self.assertEqual(kept.read_bytes()[offset:offset + 128], b"\xff" * 128)
                self.assertEqual(rows(kept), ["last write"])
                self.assertEqual(target.history_label(), "new")

    def test_segmented_kill_after_commit_never_sets_aside_the_new_database(self) -> None:
        for step, call in ((".segments.previous-", "replace"), (".pending", "unlink")):
            with self.subTest(step=step):
                target = self.install("segmented")
                earlier = target.history / "history.db.damaged-before-restore-20250101T000000.000000Z"
                earlier.write_bytes(b"completed restore")
                target.database.write_bytes(b"damaged history" * 20)
                self.assertIsNotNone(self.killed(target, "segmented", step, calls=(call,)))
                self.assertEqual(target.history_label(), "new")
                if activation_pending_path(target.database).exists():
                    self.assertEqual(self.follow(target, "segmented", self.notices(target)["admin"] or ""), "command")
                    self.assertEqual(set(self.notices(target).values()), {None})
                result = self.restore(target, "segmented")
                kept, = [p for p in target.history.glob("*.damaged-before-restore-*") if p != earlier]
                self.assertEqual(kept.read_bytes(), b"damaged history" * 20)
                self.assertEqual(damaged_files(result), [str(kept)] if call == "unlink" else [])
                self.assertEqual(target.history_label(), "new")

    def test_segmented_restore_refuses_a_moving_database(self) -> None:
        target = self.install("segmented")
        connect = sqlite3.connect

        def writer(path, **kwargs):
            if str(path).startswith(target.database.as_uri() + "?"):
                with closing(connect(target.database)) as db, db:
                    db.execute("UPDATE slot_events SET event_type = event_type || '!'")
            return connect(path, **kwargs)

        with patch.object(sqlite3, "connect", writer):
            self.assertRaisesRegex(ValueError, "History changed during the check", self.restore, target, "segmented")
        self.assertEqual(rows(target.database), ["old-2!!!"])
        self.assertEqual(list(target.history.glob("*.damaged-before-restore-*")), [])

    def test_segmented_recovery_keeps_the_damaged_set_named_until_retry(self) -> None:
        target = self.install("segmented")
        self.leave_wal(target)
        target.database.write_bytes(b"damaged history" * 20)
        before = [Path(f"{target.database}{s}").read_bytes() for s in ("", "-wal", "-shm")]
        self.assertIsNotNone(self.killed(target, "segmented", ".segments.restore-", calls=("replace",)))
        self.assertEqual(self.follow(target, "segmented", self.notices(target)["admin"] or ""), "command")
        self.assertEqual(target.settings_label(), "old")
        self.assertFalse(target.database.exists())
        notice = self.notices(target)
        self.assertIn("Restore the same backup again", notice["admin"] or "")
        self.assertIsNotNone(notice["history"])
        result = self.restore(target, "segmented")
        self.assertCountEqual([Path(p).read_bytes() for p in damaged_files(result)], before)
        self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))
        self.assertEqual(set(self.notices(target).values()), {None})

    def test_a_restore_that_ends_leaves_no_marker(self) -> None:
        for case in ("succeeds", "fails", "history is busy", "is refused"):
            with self.subTest(case=case):
                target = self.install("ordinary")
                expected = "new" if case == "succeeds" else "old"
                if case == "succeeds":
                    self.restore(target, "ordinary")
                elif case == "fails":
                    with patch.object(_ImportActivationTransaction, "commit", side_effect=RuntimeError("made up")):
                        self.assertRaisesRegex(RuntimeError, "made up", self.restore, target, "ordinary")
                elif case == "history is busy":
                    install = _ImportActivationTransaction._install_history

                    def busy(*args: Any) -> None:
                        with history_write_lock(target.database, blocking=False):
                            install(*args)

                    with patch.object(_ImportActivationTransaction, "_install_history", busy):
                        self.assertRaisesRegex(HistoryWriteLockBusy, "Inspect the backup again", self.restore, target, "ordinary")
                else:
                    # No folder, no marker, so nothing may be replaced either.
                    with patch.object(restore_marker.RestoreMarker, "_put", side_effect=OSError(13, "Permission denied")):
                        self.assertRaisesRegex(ValueError, "Nothing was changed", self.restore, target, "ordinary")
                self.assertEqual((target.settings_label(), target.history_label()), (expected, expected))
                self.assertEqual(target.leftovers(), [])
                self.assertEqual(set(self.notices(target).values()), {None})

    def test_ordinary_restore_refuses_busy_history_with_plain_sentence_and_bounded_wait(self) -> None:
        target = self.install("ordinary")
        with history_write_lock(target.database, blocking=False), patch.object(store_module, "WRITE_LOCK_PATIENCE_SECONDS", 0):
            with self.assertRaisesRegex(HistoryWriteLockBusy, "lock is held"):
                self.restore(target, "ordinary")
        self.assertEqual((target.settings_label(), target.history_label()), ("old", "old"))
        self.assertEqual(target.leftovers(), [])

    def test_every_change_of_the_restore_after_an_interrupted_one(self) -> None:
        # The first one stopped with new settings and the old history.
        first = self.install("ordinary")
        self.assertIsNotNone(self.killed(first, "ordinary", first.database))
        shutil.rmtree(self.base / "first", ignore_errors=True)
        shutil.copytree(first.root, self.base / "first")
        for step in range(1, 1000):
            shutil.rmtree(first.root)
            shutil.copytree(self.base / "first", first.root)
            name = self.killed(first, "ordinary", step)
            if name is None:
                self.assertEqual((first.settings_label(), first.history_label()), ("new", "new"))
                self.assertEqual(first.leftovers(), [])
                return
            with self.subTest(step=step, before=name):
                notice = restore_marker.notice("admin", first.config, first.history)
                kept = re.search(r"/\.config\.yaml\.previous-\w+", notice or "")
                if kept is not None:  # Of both, the notice names the copy from before the first restore.
                    self.assertIn("seconds: 31", (first.config / kept.group().lstrip("/")).read_text())
                self.check_next_start(first, "ordinary", f"{step}: {name}")
        self.fail("The restore never finished.")

    def test_a_failed_or_smaller_second_restore_keeps_the_marker(self) -> None:
        target = self.install("ordinary")
        self.assertIsNotNone(self.killed(target, "ordinary", target.database))
        said = self.notices(target)
        self.assertIsNotNone(said["admin"])
        with patch.object(_ImportActivationTransaction, "commit", side_effect=RuntimeError("made up")):
            self.assertRaisesRegex(RuntimeError, "made up", self.restore, target, "ordinary")
        self.assertEqual(self.notices(target), said)
        smaller = target.service().export_bundle_to_file(
            packaging="tar.zst", encrypt=True, passphrase=PASSPHRASE, included_paths=["config_file"])
        with self.assertRaisesRegex(ValueError, "SSH Keys.*Restore the same backup again.*Nothing was changed"):
            target.service().import_bundle_from_file(smaller.path, passphrase=PASSPHRASE)
        smaller.cleanup()
        self.assertEqual(self.notices(target), said)

    def test_undoing_the_second_restore_does_not_hide_the_first(self) -> None:
        target = self.install("segmented")
        self.assertIsNotNone(self.killed(target, "segmented settings", ".runtime-overrides.yaml.restore-"))
        self.assertEqual(target.settings_label(), "mixed")
        self.assertIsNotNone(self.killed(target, "segmented", ".config.yaml.restore-"))
        self.assertEqual(self.follow(target, "segmented", self.notices(target)["admin"] or ""), "command")
        self.assertEqual((target.settings_label(), target.history_label()), ("mixed", "old"))
        for notice in self.notices(target).values():
            self.assertIn("A restore was interrupted", notice or "")
        self.check_next_start(target, "segmented", "first restore")
        self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))

    def test_an_interrupted_set_is_joined_after_a_move_or_refused(self) -> None:
        """Killed between the log and the database. Apart, the log's last readings would be lost (#2322)."""
        for case in ("moved", "retry fails at its last step", "replaced", "opened", "unreadable"):
            with self.subTest(case=case):
                target = self.install("ordinary")
                self.leave_wal(target)
                before = {s: Path(f"{target.database}{s}").read_bytes() for s in ("", "-wal")}
                self.assertIsNotNone(self.killed(target, "ordinary", target.database))
                record, = target.history.glob("history.db.before-restore-*.pending")
                stem = record.with_suffix("")
                self.assertTrue(Path(f"{stem}-wal").exists())
                if case == "moved":  # New inodes, and the times stay.
                    shutil.copytree(target.history, target.root / "other")
                    shutil.rmtree(target.history)
                    (target.root / "other").rename(target.history)
                elif case.startswith("retry"):
                    unlink = Path.unlink

                    def fail_late(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
                        if path.suffix == ".pending" and path != record:
                            raise OSError(errno.EIO, "made up")
                        return unlink(path, *args, **kwargs)

                    with self.assertRaises(Exception), patch.object(Path, "unlink", fail_late):
                        self.restore(target, "ordinary")
                elif case == "replaced":
                    os.utime(target.database, ns=(1, 1))
                elif case == "opened":
                    Path(f"{target.database}-wal").touch()
                else:
                    record.write_bytes(b"(")
                if case in ("replaced", "opened", "unreadable"):
                    found = {p.name: p.read_bytes() for p in target.history.glob("history.db*")}
                    with self.assertRaisesRegex(ValueError, "Nothing was restored. Copy the History folder first"):
                        self.restore(target, "ordinary")
                    self.assertEqual({p.name: p.read_bytes() for p in target.history.glob("history.db*")}, found)
                    for log in target.history.glob(f"{stem.name}-*"):  # As the message says.
                        log.rename(f"{target.database}{log.name.removeprefix(stem.name)}")
                said = self.restore(target, "ordinary")["set_aside_history_files"]
                kept, = (path for path in said if Path(path).read_bytes() == before[""])
                self.assertEqual(Path(f"{kept}-wal").read_bytes(), before["-wal"])
                self.assertEqual(target.history_label(), "new")

    def test_ordinary_restore_works_where_the_database_cannot_be_locked(self) -> None:
        """A file that this user can't write, and a share without locks. Renaming needs neither."""
        for case, error in (("read-only file", PermissionError(errno.EACCES, "made up")), ("no locks", OSError(errno.ENOLCK, "made up"))):
            with self.subTest(case=case):
                target = self.install("ordinary")
                before = target.database.read_bytes()
                opened, locked = os.open, fcntl.lockf

                def refuse_open(path, flags, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
                    if flags & os.O_RDWR and Path(path) == target.database:
                        raise error
                    return opened(path, flags, *args, **kwargs)

                def refuse_lock(descriptor, command, *args):  # noqa: ANN001, ANN002, ANN202
                    if args:  # Only the check of the database locks a range of bytes.
                        raise error
                    return locked(descriptor, command, *args)

                refused = patch.object(os, "open", refuse_open) if case == "read-only file" else patch.object(fcntl, "lockf", refuse_lock)
                with refused:
                    kept, = self.restore(target, "ordinary")["set_aside_history_files"]
                self.assertEqual(Path(kept).read_bytes(), before)
                self.assertEqual(target.history_label(), "new")

    def test_ordinary_restore_refuses_a_history_that_is_still_open(self) -> None:
        hold = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA journal_mode=WAL")
db.execute("UPDATE slot_events SET event_type='last write'")
print("open", flush=True)
sys.stdin.read()
"""
        target = self.install("ordinary")
        with subprocess.Popen(
            [sys.executable, "-c", hold, target.database], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as other, patch.object(store_module, "WRITE_LOCK_PATIENCE_SECONDS", 0):
            assert other.stdin and other.stdout
            self.assertEqual(other.stdout.readline(), "open\n")
            before = contents(target.root)
            with self.assertRaisesRegex(ValueError, "Another program is still reading History"):
                self.restore(target, "ordinary")
            self.assertEqual(contents(target.root), before)
            other.stdin.close()
        with closing(sqlite3.connect(target.database)) as own, patch.object(store_module, "WRITE_LOCK_PATIENCE_SECONDS", 0):
            own.execute("SELECT count(*) FROM slot_events").fetchone()
            with self.assertRaisesRegex(ValueError, "Another program is still reading History"):
                self.restore(target, "ordinary")
        self.assertEqual(set(rows(target.database)), {"last write"})
        self.restore(target, "ordinary")
        self.assertEqual(target.history_label(), "new")

    def test_a_target_that_cannot_be_replaced_leaves_everything_as_it_was(self) -> None:
        # A file or folder that is itself a mount can be neither renamed nor replaced.
        names = ["config/config.yaml", "config/runtime-overrides.yaml", "data/own/bays.json", "config/ssh", "config/tls",
                 "history/history.db", "history/segments"]
        codes = (errno.EBUSY, errno.EXDEV, errno.EACCES, errno.EROFS)
        cases = [(kind, name, code, links) for kind in ("ordinary", "segmented") for name in names
                 for code in (codes if name == names[0] else codes[:1]) for links in (True, False)
                 if (kind, name) != ("ordinary", names[-1])]
        for kind, name, code, links in cases:
            with self.subTest(kind=kind, target=name, error=errno.errorcode[code], links=links):
                target = self.install(kind)
                before = contents(target.config), contents(target.data)

                def fixed(change: Callable[..., Any]) -> Callable[..., Any]:
                    def call(source: Any, new: Any, *args: Any, **kwargs: Any) -> Any:
                        if str(target.root / name) in (str(source), str(new)):
                            raise OSError(code, os.strerror(code), str(source))
                        return change(source, new, *args, **kwargs)
                    return call

                link = os.link if links else Mock(side_effect=OSError(errno.EXDEV, "made up"))
                with (patch.object(os, "replace", fixed(os.replace)), patch.object(os, "link", link),
                      patch.object(HistoryStore, "_rename_at2", staticmethod(fixed(HistoryStore._rename_at2))),
                      self.assertRaises(OSError)):
                    self.restore(target, kind)
                self.assertEqual((contents(target.config), contents(target.data)), before)
                self.assertEqual(target.history_label(), "old")
                self.assertEqual(target.leftovers(), [])
                self.assertEqual(set(self.notices(target).values()), {None})

    @contextmanager
    def running(self, target: Deployment, kind: str) -> Iterator[None]:
        """Another process is in the middle of this restore, and is killed at the end."""
        ready, stop = os.pipe(), os.pipe()
        child = os.fork()
        if child == 0:  # pragma: no cover - runs only in the child
            try:
                def halt(*_: Any, **__: Any) -> None:
                    os.write(ready[1], b"x")
                    os.read(stop[0], 1)
                    os.kill(os.getpid(), signal.SIGKILL)

                name = "activate_history" if kind == "ordinary" else "activate_segmented_history"
                with patch.object(_ImportActivationTransaction, name, halt):
                    self.restore(target, kind)
            except Exception:
                traceback.print_exc()
            finally:
                os._exit(REFUSED)
        os.close(ready[1])
        try:
            self.assertEqual(os.read(ready[0], 1), b"x", "The restore ended early.")
            yield
        finally:
            os.write(stop[1], b"x")
            os.waitpid(child, 0)
            for end in (ready[0], *stop):
                os.close(end)

    def test_a_second_restore_waits_for_the_running_one(self) -> None:
        for kind in ("ordinary", "segmented"):
            with self.subTest(kind=kind):
                target = self.install(kind)
                with self.running(target, kind):
                    self.assertIsNone(restore_marker.notice("admin", target.config, target.history))
                    before = {name: data for name, data in contents(target.root).items() if not name.startswith("work/")}
                    with self.assertRaisesRegex(ValueError, "Another restore is still running. Wait until it has finished"):
                        self.restore(target, kind)
                    after = {name: data for name, data in contents(target.root).items() if not name.startswith("work/")}
                    self.assertEqual(after, before)
                self.check_next_start(target, kind, "the first one was killed")

    def test_without_file_locks_the_first_restore_keeps_the_marker_of_the_second(self) -> None:
        # Nothing can tell the two apart there, but ending one must not hide the other.
        target = self.install("ordinary")

        def marker() -> restore_marker.RestoreMarker:
            return restore_marker.RestoreMarker(
                config_folder=target.config, history=target.database, segments=None, groups=(), targets=(), labels={})

        with patch.object(restore_marker, "fcntl", None):
            first, second = marker(), marker()
            with first:
                first.write(target.temp)
                mine = dict(restore_marker._held)
                restore_marker._held.clear()  # The second one is another process.
                self.assertIn("A restore was interrupted", restore_marker.notice("ui", target.config) or "")
                with second:
                    second.write(target.temp)
                    theirs = dict(restore_marker._held)
                    restore_marker._held.update(mine)
                    first.finished()
                    self.assertEqual(len(restore_marker._held), 2)
                    self.assertTrue((target.config / restore_marker.NAME).exists())
                    restore_marker._held.update(theirs)
                    second.finished()
                restore_marker._held.update(mine)
        self.assertEqual(target.leftovers(), [])

    def test_advice_with_a_segmented_journal_is_never_refused(self) -> None:
        for marker in ("empty", "cut off", "cannot be read", "about other settings"):
            with self.subTest(marker=marker):
                target = self.install("segmented")
                self.assertIsNotNone(self.killed(target, "segmented history", "/history/segments"))
                markers = [folder / restore_marker.NAME for folder in (target.config, target.history)]
                if marker == "about other settings":
                    # The journal is all that an older version leaves. Then a settings restore is interrupted too.
                    for path in markers:
                        path.unlink()
                    # Recreate the mix left by those releases, before the journal blocked settings too.
                    journal = activation_pending_path(target.database)
                    parked = journal.rename(target.root / "saved-journal")
                    self.assertIsNotNone(self.killed(target, "segmented settings", ".runtime-overrides.yaml.restore-"))
                    parked.rename(journal)
                for path in markers:
                    content = path.read_bytes()
                    if marker == "cannot be read":
                        path.unlink()
                        path.mkdir()
                    elif marker != "about other settings":
                        path.write_bytes(b"" if marker == "empty" else content[:40])
                advice = []
                for _ in range(3):
                    said = self.notices(target)
                    if said["admin"] is None:
                        break
                    self.assertIn("finish or undo it on the server" if not advice else "Restore the same backup again",
                                  said["admin"])
                    if not advice:
                        self.assertIn("finish or undo it on the server", said["history"] or "")
                        self.assertRaisesRegex(ValueError, "on the server", self.restore, target, "segmented")
                    if marker == "cannot be read" and advice:
                        for path in markers:
                            path.rmdir()
                        break
                    advice.append(self.follow(target, "segmented", said["admin"]))
                self.assertEqual(advice[0], "command")
                if marker != "cannot be read":
                    self.assertEqual(advice, ["command", "restored again"])
                    self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))
                    restore_marker.remove_abandoned_work_folders(target.config, target.history)
                    self.assertEqual(target.leftovers(), [])

    def spoil_markers(self, target: Deployment, how: bytes | int | None) -> None:
        for path in (target.config / restore_marker.NAME, target.history / restore_marker.NAME):
            if how is None:
                path.unlink()
            elif isinstance(how, int):
                path.chmod(how)
            else:
                path.write_bytes(how)

    def test_a_damaged_marker_does_not_block_the_advised_restore(self) -> None:
        # The kill leaves runtime-overrides.yaml and its kept copy as two names of one file.
        for how in (b"", b'{"attempts": [{"id"', b'{"version": 99}', b'{"attempts": []}', 0, None):
            for step in range(1, 10):
                target = self.install("segmented")
                self.assertIsNotNone(self.killed(target, "segmented settings", ".runtime-overrides.yaml.restore-", calls=("replace",)))
                overrides = target.config / "runtime-overrides.yaml"
                kept, = target.config.glob(".runtime-overrides.yaml.previous-*")
                self.assertTrue(kept.samefile(overrides))
                self.spoil_markers(target, how)
                # Every change up to the separation and just after it. Once is enough for the last variants.
                name = self.killed(target, "segmented", step) if how == b"" else None
                with self.subTest(marker=how, step=step, before=name):
                    self.assertIn("seconds: 61", kept.read_text())
                    if name is not None:
                        # A damaged marker can't name the kept files, so only the advice counts here.
                        advice = self.follow(target, "segmented", self.notices(target)["admin"] or "")
                        self.assertIn(advice, ("command", "restored again"))
                    if name is None and how != b"" or name is not None and advice == "command":
                        self.restore(target, "segmented")
                    self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))
                    self.assertEqual(set(self.notices(target).values()), {None})
                    self.assertIn("seconds: 61", kept.read_text())
                if name is None:
                    break

    def test_late_hard_link_refusal_preserves_earlier_links_and_markers(self) -> None:
        target = self.install("segmented")
        self.assertIsNotNone(self.killed(target, "segmented settings", ".config.yaml.restore-", calls=("replace",)))
        config = target.config / "config.yaml"
        kept, = target.config.glob(".config.yaml.previous-*")
        self.assertTrue(kept.samefile(config))
        os.link(target.config / "runtime-overrides.yaml", target.temp / "other")
        marker = target.config / restore_marker.NAME
        before = marker.stat()
        with self.assertRaisesRegex(ValueError, "hard link.*Nothing was changed"):
            self.restore(target, "segmented")
        self.assertTrue(kept.samefile(config))
        self.assertTrue(os.path.samestat(before, marker.stat()))

    def test_settings_cannot_replace_files_under_a_legacy_journal(self) -> None:
        target = self.install("segmented")
        self.assertIsNotNone(self.killed(target, "segmented history", "/history/segments"))
        self.spoil_markers(target, None)  # v0.24.7 left only the activation journal.
        before = contents(target.config)
        with self.assertRaisesRegex(ValueError, "on the server"):
            self.restore(target, "segmented settings")
        self.assertEqual(contents(target.config), before)
        # A nightly rotation that stopped touches no settings, so it doesn't stand in their way.
        journal = activation_pending_path(target.database)
        journal.write_text(json.dumps({**json.loads(journal.read_text()), "operation": "rotate", "journal_version": 1}), encoding="utf-8")
        self.restore(target, "segmented settings")
        self.assertNotEqual(contents(target.config), before)
        self.assertTrue(journal.exists())

    def recover_prior(self, target: Deployment) -> None:
        from history_service.segment_rotation import recover_pending_rotation

        result = recover_pending_rotation(source=target.database, segments_directory=target.segments, apply=True)
        self.assertEqual(result["recovery_state"], "prior-generation-restored")

    def test_killed_recovery_does_not_block_the_next_one(self) -> None:
        for damaged in (False, True):
            for step in range(1, 200):
                target = self.install("segmented")
                self.assertIsNotNone(self.killed(target, "segmented", "/history/segments", calls=("replace",)))
                seal, = target.config.glob(".truenas-jbod-ui-import-seal-*")
                change = self.killed(target, "segmented", step, calls=CHANGES, recover=True)
                if change is None:
                    break
                with self.subTest(step=step, change=change, damaged=damaged):
                    if damaged:
                        self.spoil_markers(target, b"")
                    if activation_pending_path(target.database).exists():
                        self.assertTrue(seal.exists())
                        self.recover_prior(target)
                    self.restore(target, "segmented")
                    self.assertFalse(seal.exists())
                    self.assertIsNotNone(self.killed(target, "segmented", "/history/segments", calls=("replace",)))
                    self.recover_prior(target)
            else:
                self.fail("Recovery never finished")

    def test_a_restore_in_place_can_be_finished_or_undone_also_when_killed_again(self) -> None:
        def stopped() -> Deployment:
            # Everything is in place. The next change would delete the first earlier file.
            target = self.install("segmented")
            self.assertIsNotNone(self.killed(target, "segmented", "/.history.db.previous-", calls=("replace",)))
            return target

        for choice, expected in (("finish", "new"), ("undo", "old")):
            for step in range(1, 200):
                target = stopped()
                name = self.killed(target, "segmented", step, choice=choice)
                with self.subTest(choice=choice, step=step, before=name):
                    if activation_pending_path(target.database).exists():
                        self.assertIn(choice, [item["choice"] for item in restore_recovery.examine(target.store())["choices"]])
                        restore_recovery.settle(target.store(), choice)
                    self.assertEqual((target.settings_label(), target.history_label()), (expected, expected))
                if name is None:
                    self.assertEqual(set(self.notices(target).values()), {None})
                    break
            else:
                self.fail("It never ended.")
        # What the interrupted restore or a person had stopped is not started, so the answer names it.
        for before, step in (
            ({"ui": False, "history": False}, "the main UI and History now: they were already stopped"),
            ({"ui": True, "history": False}, "Start History now: it was already stopped"),
            ({"ui": True, "history": True}, ""),
            (None, "can't tell whether the main UI and History are running"),
        ):
            states = dict(before or {})
            runtime = Mock()
            runtime.unstopped_container_keys = lambda keys, states=states: [key for key in keys if states.get(key)]
            runtime.running_container_keys = runtime.unstopped_container_keys
            runtime.stop_container = lambda key, states=states: states.update({key: False})
            runtime.start_container = lambda key, states=states: states.update({key: True})
            runtime.status_payload = lambda states=states, before=before: {
                "available": before is not None,
                "containers": [{"key": key, "running": states.get(key)} for key in ("ui", "history")],
            }
            target = stopped()
            with self.subTest(before=before):
                result, _ = AdminMaintenanceService(target.service(), runtime, clean_backup_targets=()).settle_interrupted_restore(
                    target.store(), "finish", confirm_unpaused=before is None)
                self.assertEqual(states, before or {})
                self.assertIn(step, result["next_step"])
                self.assertEqual(bool(step), bool(result["next_step"]))
        # The restored copy stays if the earlier History could not take its place.
        target = stopped()
        segment, = target.history.glob(".segments.previous-*/segment-*.sqlite3")
        segment.unlink()
        with self.assertRaises(ValueError):
            restore_recovery.settle(target.store(), "undo")
        self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))
        # Nor does a damaged earlier database take its place.
        for damage in ("empty", "broken", "log beside it", "FIFO beside it", "-wal", "-journal"):
            target = self.install("segmented")
            data = bytearray(target.database.read_bytes())
            data[4096:] = b"\xff" * (len(data) - 4096)
            if damage in ("empty", "broken"):
                target.database.write_bytes(b"" if damage == "empty" else data)
            # As when it got damaged right after the restore checked it.
            with self.subTest(damage=damage), patch("history_service.system_backup.segmented_damage", return_value=None):
                self.assertIsNotNone(self.killed(target, "segmented", "/.history.db.previous-", calls=("replace",)))
                if damage == "log beside it":
                    earlier, = target.history.glob(".history.db.previous-*")
                    Path(f"{earlier}-shm").write_bytes(b"index")
                    self.assertIn("undo", [item["choice"] for item in restore_recovery.examine(target.store())["choices"]])
                    Path(f"{earlier}-wal").write_bytes(struct.pack(">I", 0x377F0682) + bytes(28))
                if damage == "FIFO beside it":
                    earlier, = target.history.glob(".history.db.previous-*")
                    os.mkfifo(f"{earlier}-wal")
                unreadable = nullcontext()
                if damage.startswith("-"):
                    earlier, = target.history.glob(".history.db.previous-*")
                    Path(f"{earlier}{damage}").write_bytes(b"log")
                    real_open = os.open

                    def refuse(path: Any, *args: Any, **kwargs: Any) -> int:
                        # Root can read a file without permissions, so this stands for it.
                        if str(path) == f"{earlier}{damage}":
                            raise PermissionError(errno.EACCES, "Permission denied", str(path))
                        return real_open(path, *args, **kwargs)

                    unreadable = patch.object(os, "open", refuse)
                before = contents(target.root)
                with unreadable:
                    self.assertEqual([item["choice"] for item in restore_recovery.examine(target.store())["choices"]], ["finish"])
                    with self.assertRaises(ValueError):
                        restore_recovery.settle(target.store(), "undo")
                self.assertEqual(contents(target.root), before)

    def test_settings_retry_after_marker_damage_does_not_block_recovery(self) -> None:
        target = self.install("segmented")
        self.assertIsNotNone(self.killed(target, "segmented", "/history/segments", calls=("replace",)))
        self.assertIsNotNone(self.killed(target, "segmented", "-import-seal-", calls=("unlink",), recover=True))
        self.assertFalse(activation_pending_path(target.database).exists())
        seal, = target.config.glob(".truenas-jbod-ui-import-seal-*")
        self.spoil_markers(target, b"")
        self.restore(target, "segmented settings")
        with self.subTest(after="settings"):
            self.assertFalse(seal.exists())
        self.restore(target, "segmented")
        self.assertIsNotNone(self.killed(target, "segmented", "/history/segments", calls=("replace",)))
        self.recover_prior(target)

    def test_retry_with_populated_known_hosts_does_not_block_recovery(self) -> None:
        target = self.install("segmented")
        hosts = target.data / "sub" / "known_hosts"
        hosts.parent.mkdir()
        hosts.write_bytes(b"# synthetic")
        with (target.config / "config.yaml").open("a") as config:
            config.write(f"ssh:\n  known_hosts_path: {hosts}\n")
        artifact = target.service().export_bundle_to_file(
            packaging="tar.zst", encrypt=True, passphrase=PASSPHRASE,
            included_paths=["config_file", "known_hosts", HISTORY_DB_KEY],
        )
        self.addCleanup(artifact.cleanup)
        hosts.unlink()
        with patch.dict(self.archives, {"pins": artifact.path}):
            self.assertIsNotNone(self.killed(target, "pins", "-import-seal-", calls=("unlink",)))
            seal, = target.config.glob(".truenas-jbod-ui-import-seal-*")
            self.assertEqual(len(json.loads(seal.read_bytes())["folders"]), 2)
            self.assertFalse(list(hosts.parent.glob(".truenas-jbod-ui-import-seal-*")))
            before = hosts.stat()
            self.restore(target, "pins")  # Now occupied, the file stays out of the retry's targets.
            self.assertTrue(os.path.samestat(before, hosts.stat()))
            self.assertIsNotNone(self.killed(target, "pins", "/history/segments", calls=("replace",)))
            self.recover_prior(target)
            self.assertFalse(seal.exists())

    def test_unnamed_first_seal_stays_recoverable_by_v02411(self) -> None:
        target = self.install("segmented")
        journal = activation_pending_path(target.database)
        self.assertIsNotNone(self.killed(target, "segmented", journal.name + ".next-", calls=("replace",)))
        seal, = target.config.glob(".truenas-jbod-ui-import-seal-*")
        self.assertEqual(json.loads(journal.read_bytes())["journal_version"], 1)
        self.assertIsNotNone(self.killed(target, "segmented", journal, calls=("replace",), recover=True))
        self.assertTrue(journal.exists())
        self.assertEqual(json.loads(seal.read_bytes())["decision"], "pending")
        self.recover_prior(target)

    def test_finished_does_not_sweep_seals_needed_by_a_journal(self) -> None:
        target = self.install("segmented")
        self.assertIsNotNone(self.killed(target, "segmented", "/history/segments", calls=("replace",)))
        seal, = target.config.glob(".truenas-jbod-ui-import-seal-*")
        marker = restore_marker.RestoreMarker(
            config_folder=target.config, history=target.database, segments=target.segments, groups=(),
            targets=(target.database, target.config / "config.yaml"), labels={},
        )
        marker.interrupted = True
        marker.finished()
        self.assertTrue(seal.exists())
        self.recover_prior(target)

    def test_interrupted_retries_do_not_hide_a_seal_after_marker_damage(self) -> None:
        target = self.install("segmented")
        self.assertIsNotNone(self.killed(target, "segmented", "-import-seal-", calls=("unlink",)))
        self.spoil_markers(target, b"")
        for _ in range(2):  # Kill between the two markers, before the old seal goes.
            self.assertIsNotNone(self.killed(target, "segmented", 2))
        seals = list(target.config.glob(".truenas-jbod-ui-import-seal-*"))
        self.assertTrue(seals)
        self.restore(target, "segmented")
        self.assertFalse(any(path.exists() for path in seals))
        self.assertIsNotNone(self.killed(target, "segmented", "/history/segments", calls=("replace",)))
        self.recover_prior(target)

    def test_a_foreign_hard_link_is_named_and_left_alone(self) -> None:
        for place in ("config/.runtime-overrides.yaml.previous-mine", "work/mine.yaml"):
            with self.subTest(place=place):
                target = self.install("segmented")
                self.assertIsNotNone(self.killed(target, "segmented settings", ".runtime-overrides.yaml.restore-", calls=("replace",)))
                overrides, foreign = target.config / "runtime-overrides.yaml", target.root / place
                os.link(overrides, foreign)
                self.spoil_markers(target, b"")
                said = f"{overrides} has a second name (a hard link): "
                said += str(foreign) if foreign.parent == target.config else "in another folder"
                with self.assertRaisesRegex(ValueError, f"{re.escape(said)}.*Nothing was changed"):
                    self.restore(target, "segmented")
                self.assertTrue(foreign.samefile(overrides))
                self.assertEqual(overrides.stat().st_nlink, 3)  # The kept link was not split either.
                self.assertIn("A restore was interrupted", self.notices(target)["admin"] or "")
                foreign.unlink()
                self.restore(target, "segmented")
                self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))

    def test_a_vanishing_sibling_does_not_abort_second_names(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            target = folder / "runtime-overrides.yaml"
            linked = folder / ".runtime-overrides.yaml.previous-00000000000000000000000000000001"
            vanishing = folder / "ephemeral.tmp"
            target.write_text("seconds: 61\n", encoding="utf-8")
            os.link(target, linked)
            vanishing.write_text("gone soon\n", encoding="utf-8")
            real_lstat = Path.lstat

            def lstat_with_vanishing(path: Path) -> os.stat_result:
                if path == vanishing:
                    vanishing.unlink(missing_ok=True)
                    raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(path))
                return real_lstat(path)

            with patch.object(Path, "lstat", lstat_with_vanishing):
                self.assertEqual(restore_marker._second_names(target), [linked])

    def test_interrupted_restore_wins_over_lost_history(self) -> None:
        from admin_service import main as admin_main, route_support, routes as admin_routes
        from app.services.backup_health import backup_archive_problems
        from history_service import lost_history
        from history_service.backup_archive.policy import load_backup_policy
        from history_service.backup_scheduler.main import build_scheduler
        from history_service.config import get_history_settings
        from tests.test_backup_integration import asgi_call

        target = self.install("ordinary")
        from history_service import main as history_main

        archive_root = target.root / "archive"
        status_file = target.root / "status" / "backup-archive.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)
        status_file.parent.chmod(0o2750)
        passphrase_file = target.root / "backup.pass"
        passphrase_file.write_text("synthetic-passphrase", encoding="utf-8")
        passphrase_file.chmod(0o600)
        env = {
            "BACKUP_ARCHIVE_DIR": str(archive_root / "local"),
            "BACKUP_ARCHIVE_STATE_DIR": str(archive_root / "state"),
            "BACKUP_JOURNAL_PATH": str(archive_root / "journal" / "config-changes.jsonl"),
            "BACKUP_ARCHIVE_STATUS_FILE": str(status_file),
            "BACKUP_ARCHIVE_PASSPHRASE_FILE": str(passphrase_file),
            "BACKUP_FULL_ENABLED": "true",
            "BACKUP_FULL_SCHEDULE": "0 3 * * *",
            "APP_GID": str(os.getgid()),
            "HISTORY_BACKUP_DIR": str(target.history / "backups"),
            "HISTORY_LONG_TERM_BACKUP_DIR": "",
            "SCHEDULED_BACKUP_STATUS_FILE": "",
        }
        with patch.dict(os.environ, env):
            get_history_settings.cache_clear()
            self.addCleanup(get_history_settings.cache_clear)
            with closing(build_scheduler(load_backup_policy(target.config / "config.yaml", os.environ))) as scheduler:
                scheduler.run_now("full")
                # Interrupt a restore and simulate history.db being absent mid-restore.
                self.assertIsNotNone(self.killed(target, "ordinary", target.database))
                for suffix in ("", "-wal", "-shm"):
                    Path(f"{target.database}{suffix}").unlink(missing_ok=True)

                # History stays closed with the restore notice BEFORE look_before_start / record_start can create a DB.
                with patch.object(lost_history, "look_before_start", side_effect=AssertionError("must not run")):
                    with self.assertRaisesRegex(HistoryStartupError, "A restore was interrupted"):
                        history_main.open_history_runtime(attempts=1)
                self.assertFalse(target.database.exists())

                # Even if backup-archive.json still carried an older lost_history entry, main health suppresses it
                # immediately, and the scheduler's next 60s tick clears it on disk too.
                status_payload = json.loads(status_file.read_text(encoding="utf-8"))
                stale_loss = {"backup_at": "2026-01-01T00:00:00+00:00"}
                status_file.write_text(json.dumps({**status_payload, "lost_history": stale_loss}), encoding="utf-8")
                scheduler._published_loss = stale_loss
                self.assertEqual(backup_archive_problems(status_file), [])
                scheduler.next_full_at = None
                scheduler._monotonic = lambda: time.monotonic() + 120
                scheduler.tick()
                self.assertIsNone(json.loads(status_file.read_text(encoding="utf-8")).get("lost_history"))

                # known_loss is suppressed, Admin /api/admin/backups suppresses lost History and Start over,
                # and POST /api/admin/history/start-over is refused.
                self.assertIsNone(lost_history.known_loss(target.store(), get_history_settings()))
                self.assertRaisesRegex(
                    lost_history.StartOverRefused, "A restore was interrupted", lost_history.start_over, target.store()
                )
                route_support.get_history_store.cache_clear()
                self.addCleanup(route_support.get_history_store.cache_clear)
                stale = SimpleNamespace(
                    status=200,
                    payload={**json.loads(json.dumps(scheduler.library())), "lost_history": stale_loss},
                )
                with (
                    patch.object(admin_routes, "get_backup_scheduler_client", lambda: SimpleNamespace(request=lambda *_a, **_k: stale)),
                    patch.object(admin_main, "_request_origin_allowed", return_value=True),
                    patch.object(admin_main, "_basic_auth_matches", return_value=True),
                ):
                    status_code, body = asgi_call(admin_main.app, "GET", "/api/admin/backups", None, {"origin": "http://test"})
                    library = json.loads(body)
                    self.assertEqual(status_code, 200)
                    self.assertFalse(library["can_start_over"])
                    self.assertNotIn("The earlier History is gone", " ".join(library["problems"]))
                    so_status, so_body = asgi_call(
                        admin_main.app, "POST", "/api/admin/history/start-over", {"confirm": True}, {"origin": "http://test"}
                    )
                    self.assertEqual(so_status, 409)
                    self.assertIn("A restore was interrupted", json.loads(so_body)["detail"])

                # Follow the advice: restore the same backup again. Neither notice remains.
                self.restore(target, "ordinary")
                _, opened = history_main.open_history_runtime(attempts=1)
                self.assertIsNone(lost_history.known_loss(opened, get_history_settings()))
                scheduler._monotonic = lambda: time.monotonic() + 240
                scheduler.tick()
                self.assertEqual(backup_archive_problems(status_file), [])
                self.assertEqual(set(self.notices(target).values()), {None})

    def test_a_damaged_marker_does_not_keep_old_restore_records(self) -> None:
        target = self.install("segmented")
        self.assertIsNotNone(self.killed(target, "segmented", "-import-seal-", calls=("unlink",)))
        self.spoil_markers(target, b"")
        unrelated = target.config / ".truenas-jbod-ui-import-seal-00000000000000000000000000000001"
        unrelated.write_bytes(b"not a restore record")
        self.restore(target, "segmented")
        self.assertFalse(unrelated.exists())  # A damaged marker leaves only the reserved name to go by.
        # The one that was just being deleted lies in a folder that only the recovery command reports.
        left = [name for name in target.leftovers() if "import-seal" in name and "-retired-" not in name]
        self.assertEqual(left, [])

    def test_a_read_only_history_folder_shows_the_notice_and_its_own_problem(self) -> None:
        from history_service import main

        target = self.install("ordinary")
        self.assertIsNotNone(self.killed(target, "ordinary settings", ".runtime-overrides.yaml.restore-"))
        before = sorted(target.root.rglob("*"))
        target.history.chmod(0o555)
        self.addCleanup(target.history.chmod, 0o755)
        problem = "Cannot write to the history folder."
        with (patch.object(main, "store", None), patch.object(main, "collector", None),
              patch.object(main, "startup_failure_reason", problem)):
            health = asyncio.run(main.healthz())
            page = asyncio.run(main._refuse_while_storage_is_unavailable(
                SimpleNamespace(url=SimpleNamespace(path="/")), Mock()))
        for response in (health, page):
            self.assertEqual(response.status_code, 503)
            self.assertIn("A restore was interrupted", response.body.decode())
            self.assertIn(problem, response.body.decode())
        self.assertIn("A restore was interrupted", restore_marker.notice("admin", target.config, target.history) or "")
        self.assertEqual(sorted(target.root.rglob("*")), before)

    def test_history_that_is_already_open_closes_and_opens_again(self) -> None:
        reads = ("counts", "estimated_counts", "list_scopes")
        for kind in ("ordinary", "segmented"):
            target = self.install(kind)
            store = target.store(initialize=True)
            for read in reads:
                getattr(store, read)()
            self.assertIsNotNone(self.killed(target, f"{kind} settings", ".runtime-overrides.yaml.restore-"))
            for read in reads:
                with self.subTest(kind=kind, read=read), self.assertRaisesRegex(
                        HistoryStartupError, "Open Admin and restore the same backup again"):
                    getattr(store, read)()
            self.restore(target, f"{kind} settings")
            for read in reads:
                getattr(store, read)()

    def test_the_restore_that_repairs_also_ends_the_pause_after_damage(self) -> None:
        for first in ("pause", "interruption"):
            with self.subTest(first=first):
                target = self.install("ordinary")
                store = target.store()
                paused = datetime(2025, 1, 3, tzinfo=timezone.utc)
                if first == "pause":
                    store.record_collection_pause(paused)
                self.assertIsNotNone(self.killed(target, "ordinary", ".runtime-overrides.yaml.restore-"))
                if first == "interruption":
                    store.record_collection_pause(paused)
                self.assertTrue(store.read_collection_pause()[0])
                self.check_next_start(target, "ordinary", first)
                self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))
                self.assertFalse(store.read_collection_pause()[0])

    def test_a_second_restore_that_cannot_leave_its_marker_removes_no_record(self) -> None:
        target = self.install("segmented")
        self.assertIsNotNone(self.killed(target, "segmented", "-import-seal-", calls=("unlink",)))
        self.assertFalse(activation_pending_path(target.database).exists())
        records = [name for name in target.leftovers() if "import-seal" in name]
        self.assertTrue(records)
        with patch.object(restore_marker, "_write", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            self.assertRaisesRegex(ValueError, "Nothing was changed", self.restore, target, "segmented")
        self.assertEqual([name for name in target.leftovers() if "import-seal" in name], records)

    def test_a_running_restore_is_not_an_interrupted_one(self) -> None:
        target = self.install("ordinary")
        said = []
        activate = _ImportActivationTransaction.activate_history

        def look(*args: Any) -> None:
            # Another process, as the main UI and History are.
            code = ("import sys; from pathlib import Path; from history_service import restore_marker as m;"
                    "print([(Path(p) / m.NAME).exists() and m.notice('ui', Path(p)) for p in sys.argv[1:]])")
            said.append(subprocess.run([sys.executable, "-c", code, target.config, target.history], cwd=REPOSITORY,
                                       capture_output=True, text=True, check=True).stdout.strip())
            activate(*args)

        with patch.object(_ImportActivationTransaction, "activate_history", look):
            self.restore(target, "ordinary")
        self.assertEqual(said, ["[None, None]"])

    def test_a_marker_that_cannot_be_read_still_counts(self) -> None:
        target = self.install("ordinary")
        for content in (b"", b"{", b'{"attempts": [{"id": "../x"}]}'):
            with self.subTest(content=content):
                for folder in (target.config, target.history):
                    (folder / restore_marker.NAME).write_bytes(content)
                for notice in self.notices(target).values():
                    self.assertIn("A restore was interrupted.", notice or "")
        abandoned = target.temp / "truenas-jbod-ui-import-aaaa.job"
        abandoned.mkdir()
        restore_marker.remove_abandoned_work_folders(target.config, target.history)
        self.assertTrue(abandoned.exists())  # It may be the one the marker named.
        self.restore(target, "ordinary")
        self.assertEqual(set(self.notices(target).values()), {None})

    def test_the_main_page_does_not_look_like_a_new_installation(self) -> None:
        from app import routes

        target = self.install("segmented")
        self.assertIsNotNone(self.killed(target, "segmented", ".config.yaml.restore-"))
        self.assertFalse((target.config / "config.yaml").exists())
        endpoint = next(route.endpoint for route in routes.build_router().routes if route.name == "index")
        request = SimpleNamespace(state=SimpleNamespace())
        with patch.object(routes, "get_settings", return_value=Settings(config_file=str(target.config / "config.yaml"))):
            response = asyncio.run(endpoint(request))
        self.assertEqual(response.status_code, 503)
        page = response.body.decode()
        self.assertIn("A restore was interrupted", page)
        self.assertRegex(page, r"\.config\.yaml\.previous-[0-9a-f]{32}")

    def test_pre_change_refusals_keep_the_inspection_receipt(self) -> None:
        from admin_service.services.backup_receipts import BackupInspectionReceiptStore
        from admin_service.services.maintenance import AdminMaintenanceService
        from history_service.migration_lock import HistoryWriteLockBusy, history_write_lock

        runtime = SimpleNamespace(require_restore_quiescence=lambda *_args, **_kwargs: None)

        def run_with_receipt(
            service: AdminMaintenanceService, receipts: BackupInspectionReceiptStore, archive: Path, receipt: str
        ) -> dict[str, Any]:
            admission = receipts.begin_admission(receipt, expected_encryption_mode="encrypted")
            checked = ""

            def use(*, check_only: bool = False) -> None:
                receipts.consume_digest(
                    receipt, checked, expected_encryption_mode="encrypted", admission=admission, check_only=check_only
                )

            def check(digest: str, _mode: str) -> None:
                nonlocal checked
                checked = digest
                use(check_only=True)

            try:
                return service.import_bundle_from_file(
                    archive, passphrase=PASSPHRASE, expected_encrypted=True, stop_services=False,
                    confirm_unpaused=True, admission_callback=check, starting_callback=use,
                )[0]
            finally:
                receipts.release_admission(admission)

        for kind in ("ordinary", "segmented"):
            with self.subTest(case="busy_lock", kind=kind):
                target = self.install(kind)
                backup_service = target.service()
                maintenance = AdminMaintenanceService(backup_service, runtime, clean_backup_targets=("ui", "history"))
                receipts = BackupInspectionReceiptStore()
                archive = self.archives[kind]
                digest = backup_service.preflight_import_bundle_file(archive, passphrase=PASSPHRASE, expected_encrypted=True)
                receipt = receipts.issue_digest(digest, observed_encryption_mode="encrypted")["receipt"]
                with (
                    history_write_lock(target.database, blocking=False),
                    patch.object(store_module, "WRITE_LOCK_PATIENCE_SECONDS", 0),
                    self.assertRaises(HistoryWriteLockBusy),
                ):
                    run_with_receipt(maintenance, receipts, archive, receipt)
                # A health check holds the same lock for a moment: the restore waits for it.
                health_check = history_write_lock(target.database, blocking=False)
                health_check.__enter__()
                waits: list[float] = []

                def sleep(seconds: float) -> None:
                    waits.append(seconds)
                    if len(waits) == 3:
                        health_check.__exit__(None, None, None)

                with patch.object(store_module.time, "sleep", sleep):
                    self.assertTrue(run_with_receipt(maintenance, receipts, archive, receipt)["ok"])
                self.assertEqual(len(waits), 3)
                with self.assertRaisesRegex(ValueError, "already used"):
                    run_with_receipt(maintenance, receipts, archive, receipt)

        with self.subTest(case="running_restore"):
            target = self.install("ordinary")
            backup_service = target.service()
            maintenance = AdminMaintenanceService(backup_service, runtime, clean_backup_targets=("ui", "history"))
            receipts = BackupInspectionReceiptStore()
            archive = self.archives["ordinary settings"]
            digest = backup_service.preflight_import_bundle_file(archive, passphrase=PASSPHRASE, expected_encrypted=True)
            receipt = receipts.issue_digest(digest, observed_encryption_mode="encrypted")["receipt"]
            with restore_marker.RestoreMarker(
                config_folder=target.config, history=target.database, segments=None,
                groups=("config_file",), targets=(target.config / "config.yaml",), labels={"config_file": "Config"},
            ), self.assertRaisesRegex(ValueError, "Nothing was changed"):
                run_with_receipt(maintenance, receipts, archive, receipt)
            self.assertTrue(run_with_receipt(maintenance, receipts, archive, receipt)["ok"])

        with self.subTest(case="interrupted_restore_needs_history"):
            target = self.install("ordinary")
            backup_service = target.service()
            maintenance = AdminMaintenanceService(backup_service, runtime, clean_backup_targets=("ui", "history"))
            receipts = BackupInspectionReceiptStore()
            archive = self.archives["ordinary settings"]
            digest = backup_service.preflight_import_bundle_file(archive, passphrase=PASSPHRASE, expected_encrypted=True)
            receipt = receipts.issue_digest(digest, observed_encryption_mode="encrypted")["receipt"]
            with restore_marker.RestoreMarker(
                config_folder=target.config, history=target.database, segments=None,
                groups=("config_file", HISTORY_DB_KEY),
                targets=(target.config / "config.yaml", target.database),
                labels={"config_file": "Config", HISTORY_DB_KEY: "History"},
            ) as marker:
                marker.write(target.temp)
            try:
                with self.assertRaisesRegex(ValueError, "Nothing was changed"):
                    run_with_receipt(maintenance, receipts, archive, receipt)
            finally:
                for folder in (target.config, target.history):
                    (folder / restore_marker.NAME).unlink(missing_ok=True)
            self.assertTrue(run_with_receipt(maintenance, receipts, archive, receipt)["ok"])

    def _run_with_receipt(
        self,
        maintenance: Any,
        receipts: Any,
        archive: Path,
        receipt: str,
        *,
        stop_services: bool = False,
        confirm_unpaused: bool = True,
    ) -> dict[str, Any]:
        admission = receipts.begin_admission(receipt, expected_encryption_mode="encrypted")
        checked = ""

        def use(*, check_only: bool = False) -> None:
            receipts.consume_digest(
                receipt, checked, expected_encryption_mode="encrypted", admission=admission, check_only=check_only
            )

        def check(found_digest: str, _mode: str) -> None:
            nonlocal checked
            checked = found_digest
            use(check_only=True)

        try:
            return maintenance.import_bundle_from_file(
                archive, passphrase=PASSPHRASE, expected_encrypted=True, stop_services=stop_services,
                restart_services=stop_services, confirm_unpaused=confirm_unpaused,
                admission_callback=check, starting_callback=use,
            )[0]
        finally:
            receipts.release_admission(admission)

    def _mountinfo_file(self, *paths: Path) -> Path:
        def encode(path: Path) -> str:
            text = os.path.normpath(str(path))
            return text.replace("\\", "\\134").replace(" ", "\\040").replace("\t", "\\011").replace("\n", "\\012")

        lines = ["31 1 252:0 / / rw,relatime shared:1 - ext4 /dev/root rw"]
        for index, path in enumerate(paths, start=40):
            lines.append(f"{index} 31 252:0 / {encode(path)} rw,relatime shared:{index} - ext4 /dev/root rw")
        mountinfo = self.base / "mountinfo"
        mountinfo.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return mountinfo

    def test_single_mount_target_refuses_before_pause_receipt_and_marker(self) -> None:
        from admin_service import main as admin_main, routes as admin_routes
        from admin_service.services.backup_receipts import BackupInspectionReceiptStore
        from admin_service.services.maintenance import AdminMaintenanceService
        from history_service.system_backup import KNOWN_HOSTS_KEY
        from tests.test_admin_maintenance import FakeRuntimeService

        # Mounted parent folders stay allowed for both ordinary and segmented restores.
        for kind in ("ordinary", "segmented"):
            with self.subTest(case="mounted_parent_folders", kind=kind):
                target = self.install(kind)
                mountinfo = self._mountinfo_file(target.config, target.data, target.history)
                with patch.object(restore_marker, "_MOUNTINFO", mountinfo):
                    self.assertTrue(self.restore(target, kind)["ok"])
                self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))

        # Unreadable mountinfo (Windows, macOS, restricted envs) goes on as today.
        with self.subTest(case="unreadable_mountinfo"):
            target = self.install("ordinary")
            with patch.object(restore_marker, "_MOUNTINFO", self.base / "missing-mountinfo"):
                self.assertTrue(self.restore(target, "ordinary")["ok"])

        # Restoring without the mounted part succeeds.
        with self.subTest(case="restore_without_mounted_part"):
            target = self.install("ordinary")
            mountinfo = self._mountinfo_file(target.config / "config.yaml")
            with patch.object(restore_marker, "_MOUNTINFO", mountinfo):
                self.assertTrue(self.restore(target, "ordinary history")["ok"])
            self.assertEqual((target.settings_label(), target.history_label()), ("old", "new"))

        # Every target kind mounted on its own (and a mounted file inside a target dir) is refused.
        target = self.install("ordinary")
        (target.config / "profiles.yaml").write_text("profiles: []\n", encoding="utf-8")
        (target.data / "known_hosts").write_text("example.test ssh-ed25519 AAAA\n", encoding="utf-8")
        (target.config / "ssh/old_key").write_bytes(os.urandom(48))
        (target.config / "tls/old.pem").write_bytes(os.urandom(48))
        full_with_all = target.service().export_bundle_to_file(
            packaging="tar.zst", encrypt=True, passphrase=PASSPHRASE,
            included_paths=[*default_backup_included_paths(), SSH_KEYS_KEY, TLS_TRUST_KEY, KNOWN_HOSTS_KEY],
        )
        all_archive = Path(shutil.copy(full_with_all.path, self.base / "all-targets.archive"))
        full_with_all.cleanup()
        cases = [
            ("ordinary", all_archive, target.config / "config.yaml", target.config, "Config", True),
            ("ordinary", all_archive, target.config / "runtime-overrides.yaml", target.config, "Runtime Overrides", True),
            ("ordinary", all_archive, target.config / "profiles.yaml", target.config, "Profiles", True),
            ("ordinary", all_archive, target.data / "own" / "bays.json", target.data / "own", "Mappings", True),
            ("ordinary", all_archive, target.data / "known_hosts", target.data, "Known Hosts", True),
            ("ordinary", all_archive, target.config / "ssh", target.config, "SSH Keys", False),
            ("ordinary", all_archive, target.config / "ssh" / "old_key", target.config, "SSH Keys", True),
            ("ordinary", all_archive, target.config / "tls", target.config, "TLS Trust", False),
            ("ordinary", all_archive, target.database, target.history, "History DB", True),
            ("segmented", self.archives["segmented"], target.history / "segments", target.history, "History DB", False),
        ]
        for kind, archive_path, mounted, expected_folder, label, is_file_mount in cases:
            with self.subTest(kind=kind, mounted=mounted.name):
                live = self.install(kind)
                if archive_path == all_archive:
                    (live.config / "profiles.yaml").write_text("profiles: []\n", encoding="utf-8")
                    (live.data / "known_hosts").write_text("example.test ssh-ed25519 AAAA\n", encoding="utf-8")
                mount_path = live.root / mounted.relative_to(target.root)
                folder_path = live.root / expected_folder.relative_to(target.root)
                mountinfo = self._mountinfo_file(mount_path)
                if label == "Known Hosts":
                    # A populated pin file stays in place, even on its own writable mount.
                    current = os.urandom(48)
                    mount_path.write_bytes(current)
                    with patch.object(restore_marker, "_MOUNTINFO", mountinfo):
                        result = live.service().import_bundle_from_file(archive_path, passphrase=PASSPHRASE)
                    self.assertTrue(mount_path.read_bytes() == current)
                    self.assertIn(label, result["key_notice"])
                    continue
                called: list[str] = []
                with (
                    patch.object(restore_marker, "_MOUNTINFO", mountinfo),
                    self.assertRaises(ValueError) as refused,
                ):
                    live.service().import_bundle_from_file(
                        archive_path, passphrase=PASSPHRASE, starting_callback=lambda: called.append("started"),
                    )
                message = str(refused.exception)
                self.assertIn(str(mount_path), message)
                self.assertIn(str(folder_path), message)
                if is_file_mount:
                    self.assertIn("instead of the single file", message)
                self.assertIn(f"without {label}", message)
                self.assertIn("Nothing was changed.", message)
                self.assertEqual(called, [])
                self.assertEqual(live.leftovers(), [])
                self.assertEqual(set(self.notices(live).values()), {None})

        # Octal escapes (\040) and symlinked path resolution are handled cleanly.
        with self.subTest(case="octal_escape_and_symlink"):
            spaced = self.base / "my config"
            spaced.mkdir(exist_ok=True)
            cfg = spaced / "config.yaml"
            cfg.write_text("app:\n  refresh_interval_seconds: 31\n", encoding="utf-8")
            link = self.base / "link-config"
            link.unlink(missing_ok=True)
            link.symlink_to(spaced)
            mountinfo = self._mountinfo_file(cfg)
            self.assertIn(r"my\040config", mountinfo.read_text(encoding="utf-8"))
            with patch.object(restore_marker, "_MOUNTINFO", mountinfo):
                with self.assertRaisesRegex(ValueError, r"my config.*Nothing was changed"):
                    restore_marker.require_replaceable_targets(
                        [(cfg, "file", "Config")], folders=(spaced,),
                    )
                with self.assertRaisesRegex(ValueError, r"link-config.*Nothing was changed"):
                    restore_marker.require_replaceable_targets(
                        [(link / "config.yaml", "file", "Config")], folders=(spaced,),
                    )

        # AdminMaintenanceService refuses BEFORE pausing History/UI and keeps the receipt valid;
        # Admin HTTP answers 400 (not 500) and keeps the receipt valid.
        with self.subTest(case="admin_refusal_no_pause_receipt_kept"):
            live = self.install("ordinary")
            backup_service = live.service()
            runtime = FakeRuntimeService(["ui", "history"])
            maintenance = AdminMaintenanceService(backup_service, runtime, clean_backup_targets=("ui", "history"))
            receipts = BackupInspectionReceiptStore()
            archive = self.archives["ordinary"]
            digest = backup_service.preflight_import_bundle_file(archive, passphrase=PASSPHRASE, expected_encrypted=True)
            receipt = receipts.issue_digest(digest, observed_encryption_mode="encrypted")["receipt"]
            mountinfo = self._mountinfo_file(live.config / "config.yaml")

            with (
                patch.object(restore_marker, "_MOUNTINFO", mountinfo),
                self.assertRaisesRegex(ValueError, r"config\.yaml.*instead of the single file.*Nothing was changed"),
            ):
                self._run_with_receipt(maintenance, receipts, archive, receipt, stop_services=True, confirm_unpaused=False)
            self.assertEqual(runtime.calls, [])
            self.assertEqual(live.leftovers(), [])

            # Admin HTTP route returns 400 (not 500) and preserves the receipt.
            async def post_raw(path: str, payload: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
                sent, status_code, chunks = False, 0, []

                async def receive() -> dict[str, Any]:
                    nonlocal sent
                    body = payload if not sent else b""
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}

                async def send(message: dict[str, Any]) -> None:
                    nonlocal status_code
                    if message["type"] == "http.response.start":
                        status_code = int(message["status"])
                    elif message["type"] == "http.response.body":
                        chunks.append(message.get("body", b""))

                scope = {
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                    "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
                    "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
                    "client": ("127.0.0.1", 12345), "server": ("test", 8082),
                }
                await admin_main.app(scope, receive, send)
                return status_code, b"".join(chunks)

            with (
                patch.object(restore_marker, "_MOUNTINFO", mountinfo),
                patch.object(admin_main, "_request_origin_allowed", return_value=True),
                patch.object(admin_main, "_basic_auth_matches", return_value=True),
                patch.object(admin_routes, "get_backup_receipt_store", return_value=receipts),
                patch.object(admin_routes, "get_maintenance_service", return_value=maintenance),
                patch.object(admin_routes, "get_backup_service", return_value=backup_service),
            ):
                status, body = asyncio.run(post_raw(
                    "/api/admin/backup/import", archive.read_bytes(),
                    {
                        "origin": "http://test", "content-type": "application/octet-stream",
                        "x-backup-passphrase": PASSPHRASE, "x-backup-expected-encryption": "encrypted",
                        "x-backup-inspection-receipt": receipt,
                    },
                ))
            self.assertEqual(status, 400)
            detail = json.loads(body)["detail"]
            self.assertIn(str(live.config / "config.yaml"), detail)
            self.assertIn("Nothing was changed.", detail)
            self.assertEqual(runtime.calls, [])

            # Once the folder is mounted instead of the single file, the same receipt succeeds.
            folder_mountinfo = self._mountinfo_file(live.config, live.history)
            with patch.object(restore_marker, "_MOUNTINFO", folder_mountinfo):
                self.assertTrue(
                    self._run_with_receipt(maintenance, receipts, archive, receipt, stop_services=True, confirm_unpaused=False)["ok"]
                )
            self.assertEqual((live.settings_label(), live.history_label()), ("new", "new"))

    def test_interrupted_note_with_single_mount_gives_way_out_without_circle(self) -> None:
        for kind in ("ordinary", "segmented"):
            with self.subTest(kind=kind):
                target = self.install(kind)
                # Leave a note as an earlier build did when Admin was killed while staging (fault 1: no journal yet).
                if kind == "ordinary":
                    self.assertIsNotNone(self.killed(target, kind, 3))
                else:
                    self.assertIsNotNone(self.killed(target, kind, ".history.db.restore-", calls=("open",)))
                self.assertTrue((target.config / restore_marker.NAME).exists())
                self.assertTrue((target.history / restore_marker.NAME).exists())

                mountinfo = self._mountinfo_file(target.config / "config.yaml")
                with patch.object(restore_marker, "_MOUNTINFO", mountinfo):
                    admin_notice = restore_marker.notice("admin", target.config, target.history) or ""
                    self.assertIn("A restore was interrupted", admin_notice)
                    self.assertIn(str(target.config / "config.yaml"), admin_notice)
                    self.assertIn(str(target.config), admin_notice)
                    self.assertIn("restore the same backup again", admin_notice)
                    with self.assertRaises(ValueError) as refused:
                        self.restore(target, kind)
                    detail = str(refused.exception)
                    self.assertIn(str(target.config / "config.yaml"), detail)
                    self.assertIn(str(target.config), detail)
                    self.assertIn("restore the same backup again", detail)
                    self.assertIn("Nothing was changed.", detail)
                    self.assertNotIn("without Config", detail)

                # History notice names the mounted history file when history.db itself is mounted.
                hist_mountinfo = self._mountinfo_file(target.database)
                with patch.object(restore_marker, "_MOUNTINFO", hist_mountinfo):
                    history_notice = restore_marker.notice("history", target.history) or ""
                    self.assertIn(str(target.database), history_notice)
                    self.assertIn(str(target.history), history_notice)
                    self.assertIn("open Admin and restore the same backup again", history_notice)

                # Mount the folder instead and follow the advised restore -> clean recovery.
                folder_mountinfo = self._mountinfo_file(target.config, target.history)
                with patch.object(restore_marker, "_MOUNTINFO", folder_mountinfo):
                    self.assertTrue(self.restore(target, kind)["ok"])
                restore_marker.remove_abandoned_work_folders(target.config, target.history)
                self.assertEqual((target.settings_label(), target.history_label()), ("new", "new"))
                self.assertEqual(target.leftovers(), [])
                self.assertEqual(set(self.notices(target).values()), {None})

    def test_readonly_config_folder_with_writable_history_leaves_no_marker_even_on_kill(self) -> None:
        from admin_service.services.backup_receipts import BackupInspectionReceiptStore
        from admin_service.services.maintenance import AdminMaintenanceService

        for kind in ("ordinary", "segmented"):
            with self.subTest(kind=kind):
                target = self.install(kind)
                # A folder already read-only at preflight is skipped. Losing write
                # access after admission must still refuse before the first marker.
                claim = restore_marker._claim

                def lose_access(folder, **kwargs):
                    if folder == target.config:
                        folder.chmod(0o555)
                    return claim(folder, **kwargs)

                try:
                    # Run in a child, refuse, assert no marker was ever placed in history, then SIGKILL immediately.
                    read_end, write_end = os.pipe()
                    child = os.fork()
                    if child == 0:  # pragma: no cover - runs only in the child
                        try:
                            marker_written: list[str] = []
                            real_replace = os.replace

                            def spy_replace(src: Any, dst: Any) -> None:
                                if Path(dst).name == restore_marker.NAME:
                                    marker_written.append(str(dst))
                                real_replace(src, dst)

                            with patch.object(os, "replace", spy_replace), patch.object(restore_marker, "_claim", lose_access):
                                try:
                                    self.restore(target, kind)
                                    payload = {"refused": False, "error": "", "written": marker_written}
                                except ValueError as exc:
                                    payload = {"refused": True, "error": str(exc), "written": marker_written}
                            os.write(write_end, json.dumps(payload).encode())
                            os.kill(os.getpid(), signal.SIGKILL)
                        except BaseException as exc:
                            os.write(write_end, json.dumps({"refused": False, "error": repr(exc), "written": []}).encode())
                            os._exit(REFUSED)
                    os.close(write_end)
                    with os.fdopen(read_end) as pipe:
                        outcome = json.loads(pipe.read())
                    _, status = os.waitpid(child, 0)
                    self.assertTrue(os.WIFSIGNALED(status), outcome)
                    self.assertTrue(outcome["refused"], outcome)
                    self.assertIn("Nothing was changed.", outcome["error"])
                    self.assertEqual(outcome["written"], [])
                    self.assertFalse((target.history / restore_marker.NAME).exists())
                    self.assertEqual(target.leftovers(), [])
                    self.assertEqual(set(self.notices(target).values()), {None})

                    # History-only restore still works while config folder is read-only.
                    self.assertTrue(self.restore(target, f"{kind} history")["ok"])
                    self.assertEqual((target.settings_label(), target.history_label()), ("old", "new"))
                    self.assertEqual(set(self.notices(target).values()), {None})
                finally:
                    target.config.chmod(0o755)

        # Receipt stays valid when refused for read-only config folder, and mid-write failure cleans up folder 1.
        with self.subTest(case="receipt_kept_and_mid_write_rollback"):
            target = self.install("ordinary")
            backup_service = target.service()
            runtime = SimpleNamespace(require_restore_quiescence=lambda *_a, **_k: None)
            maintenance = AdminMaintenanceService(backup_service, runtime, clean_backup_targets=("ui", "history"))
            receipts = BackupInspectionReceiptStore()
            archive = self.archives["ordinary"]
            digest = backup_service.preflight_import_bundle_file(archive, passphrase=PASSPHRASE, expected_encrypted=True)
            receipt = receipts.issue_digest(digest, observed_encryption_mode="encrypted")["receipt"]

            try:
                with patch.object(restore_marker, "_claim", lose_access), self.assertRaisesRegex(ValueError, "Nothing was changed"):
                    self._run_with_receipt(maintenance, receipts, archive, receipt)
            finally:
                target.config.chmod(0o755)
            self.assertFalse((target.history / restore_marker.NAME).exists())
            self.assertTrue(self._run_with_receipt(maintenance, receipts, archive, receipt)["ok"])

            # Mid-write failure on the second folder cleans up the first folder inside write().
            target2 = self.install("ordinary")
            real_put = restore_marker.RestoreMarker._put
            calls = 0

            def fail_second(marker_self: Any, folder: Path, attempts: Any) -> None:
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_put(marker_self, folder, attempts)

            with (
                patch.object(restore_marker.RestoreMarker, "_put", fail_second),
                restore_marker.RestoreMarker(
                    config_folder=target2.config, history=target2.database, segments=None,
                    groups=("config_file", HISTORY_DB_KEY),
                    targets=(target2.config / "config.yaml", target2.database),
                    labels={"config_file": "Config", HISTORY_DB_KEY: "History DB"},
                ) as marker,
            ):
                with self.assertRaisesRegex(ValueError, "Nothing was changed"):
                    marker.write(target2.temp)
                self.assertFalse((target2.config / restore_marker.NAME).exists())
                self.assertFalse((target2.history / restore_marker.NAME).exists())
            self.assertEqual(set(self.notices(target2).values()), {None})


class RepositoryConfigFolderTests(unittest.TestCase):
    def test_the_test_runner_refuses_a_restore_into_the_checkout(self) -> None:
        from scripts import run_test_shard

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for config, refused in ((REPOSITORY / "config", True), (root, False)):
                marker = restore_marker.RestoreMarker(
                    config_folder=config, history=root / "history.db", segments=None, groups=(), targets=(), labels={})
                with self.subTest(config=config), run_test_shard.own_config_folder_required():
                    if refused:
                        self.assertRaisesRegex(AssertionError, "APP_CONFIG_PATH", marker.__enter__)
                    else:
                        with marker:
                            marker.write(root)
                    self.assertEqual((root / restore_marker.NAME).exists(), not refused)
            self.assertFalse((REPOSITORY / "config" / restore_marker.NAME).exists())


class AbandonedWorkFolderTests(unittest.TestCase):
    def test_only_folders_without_a_job_go(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(tempfile, "tempdir", directory):
            root = Path(directory)
            held = work_folders.make("truenas-jbod-ui-export-")
            named = root / "truenas-jbod-ui-import-named.job"
            stay = [held, named, root / "truenas-jbod-ui-host-prep", root / "someone-elses", root / "tmpabcd"]
            stay.append(root / "truenas-jbod-ui-export-running_old_release")
            go = [root / name for name in (
                "truenas-jbod-ui-import-a.job", "truenas-jbod-ui-export-b.job", "truenas-jbod-ui-file-import-c.job",
                "truenas-jbod-ui-admitted-import-d.job", "truenas-jbod-ui-json-keys-old_release",
            )]
            for folder in {*stay, *go} - {held}:
                folder.mkdir()
                (folder / "history.sqlite3").write_text("made up")
            old = time.time() - work_folders.UNLOCKED_KEEP_SECONDS - 60
            os.utime(go[-1], (old, old))
            nested = go[3] / "extracted"
            nested.mkdir()
            (nested / "key").write_text("made up")
            nested.chmod(0o500)
            go[3].chmod(0o500)
            (root / "truenas-jbod-ui-export-link.job").symlink_to(root / "someone-elses")
            self.assertEqual(work_folders.remove_abandoned({named}), len(go))
            self.assertEqual({path for path in go if path.exists()}, set())
            self.assertEqual([path for path in stay if not path.exists()], [])
            shutil.rmtree(held)

    def test_unfinished_backups_go_only_after_a_day(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            now = time.time()
            old = now - work_folders.UNLOCKED_KEEP_SECONDS - 60
            future = now + 3600
            full = "jbod-scheduled-backup-20261226T000000Z-1234abcd.tar.zst.enc"
            cfg = "jbod-scheduled-backup-20261226T000000Z-5678ef01.7z"
            go = [
                (root / f".{full}.{'a' * 32}.tmp", b"x" * 120),
                (root / f".{cfg}.{'b' * 32}.tmp", b"c" * 30),
                (root / f"{full}.partial", b"p" * 50),
                (root / f"{cfg}.partial", b"q" * 20),
            ]
            for path, data in go:
                path.write_bytes(data)
                os.utime(path, (old, old))
            fresh = root / f".{full}.{'c' * 32}.tmp"
            fresh.write_bytes(b"fresh")
            fut = root / f".{full}.{'d' * 32}.tmp"
            fut.write_bytes(b"future")
            os.utime(fut, (future, future))
            foreign = root / "notes.tmp"
            foreign.write_bytes(b"foreign")
            os.utime(foreign, (old, old))
            finished = root / full
            finished.write_bytes(b"finished")
            os.utime(finished, (old, old))
            pending = root / f".{full}.{'e' * 32}.tmp"
            pending.write_bytes(b"pending")
            os.utime(pending, (old, old))
            link = root / f".{full}.{'f' * 32}.tmp"
            link.symlink_to(finished)
            with self.assertLogs(work_folders.logger, level="INFO") as logs:
                result = work_folders.remove_abandoned_backups(root, keep={pending.name})
            self.assertEqual(result, (4, 220))
            self.assertEqual([p for p, _ in go if p.exists()], [])
            for path in (fresh, fut, foreign, finished, pending, link):
                self.assertTrue(path.exists() or path.is_symlink(), path)
            self.assertEqual(finished.read_bytes(), b"finished")
            self.assertIn("Removed 4 unfinished backup files (220 bytes)", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
