"""Restore refusal and cleanup (#1273, #1287, #1292).

Every fixture is synthetic and lives in a temporary directory.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

import history_service.store as store_module
from history_service.config import HistorySettings
from history_service.segment_catalog import activation_pending_path
from history_service.segment_rotation import recover_pending_rotation
from history_service.segmented_restore import record_file as record_restore_file
from history_service.segmented_restore import record_tree as record_restore_tree
from history_service.store import SCHEMA, HistoryStore
from history_service.system_backup import (
    CONFIG_FILE_KEY,
    HISTORY_DB_KEY,
    KNOWN_HOSTS_KEY,
    MAPPING_FILE_KEY,
    RUNTIME_OVERRIDES_FILE_KEY,
    TLS_TRUST_KEY,
    SystemBackupService,
    _ImportActivationTransaction,
)
from tests.test_interrupted_restore_recovery import (
    CANDIDATE_MAPPING,
    CANDIDATE_RUNTIME,
    CANDIDATE_TLS,
    CRASH_EXIT,
    FINISHED_EXIT,
    PASSPHRASE,
    PRIOR_RUNTIME,
    PRIOR_TLS,
    UNEXPECTED_EXIT,
    _create_history,
    _Deployment,
    _deployment,
    _hot_events,
    _tree_snapshot,
)

_ORIGINAL_RMTREE = shutil.rmtree


def _catalog_generation(segments: Path) -> str:
    return json.loads((segments / "catalog.json").read_text(encoding="utf-8"))["generation_id"]


def _import_workspaces() -> set[Path]:
    # A hard-exited import child cannot clean up its own workspaces.
    temp = Path(tempfile.gettempdir())
    return set(temp.glob("truenas-jbod-ui-import-*")) | set(
        temp.glob("truenas-jbod-ui-file-import-*")
    )


class _ImportRootCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self._import_roots_before = _import_workspaces()
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)

    def tearDown(self) -> None:
        for import_root in _import_workspaces() - self._import_roots_before:
            shutil.rmtree(import_root, ignore_errors=True)


class KnownHostsAdmissionTests(unittest.TestCase):
    def test_symlinked_pin_folder_does_not_block_rotation_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            hot, segments = _create_history(root / "history", "prior")
            orphan = segments / f".{_catalog_generation(segments)}.catalog.rollback.json"
            shutil.copyfile(segments / "catalog.json", orphan)
            config = root / "config.yaml"
            (root / "pins").symlink_to(root, target_is_directory=True)
            config.write_text(json.dumps({"ssh": {"known_hosts_path": str(root / "pins" / "trust")}}))
            with patch.dict(os.environ, APP_CONFIG_PATH=str(config)):
                receipt = recover_pending_rotation(source=hot, segments_directory=segments, apply=False)
            self.assertEqual(receipt["recovery_state"], "orphan-rollbacks-ready-to-remove")
            self.assertTrue(orphan.exists())

    def test_check_local_and_restored_pin_paths_before_issuing_identity_or_activating(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            config = source / "config.yaml"
            pins = source / "pins"
            pins.write_bytes(b"synthetic")
            config.write_text(json.dumps({"ssh": {"known_hosts_path": str(pins)}}))
            settings = HistorySettings(sqlite_path=str(root / "history.db"), backup_dir=str(root / "backups"))
            service = SystemBackupService(settings, HistoryStore(settings.sqlite_path))
            with patch.dict(os.environ, APP_CONFIG_PATH=str(config)):
                artifact = service.export_scheduled_bundle_to_file(
                    included_paths=[CONFIG_FILE_KEY, KNOWN_HOSTS_KEY], passphrase=PASSPHRASE,
                )
                self.addCleanup(artifact.cleanup)
                self.assertTrue(service.inspect_bundle_file(artifact.path, passphrase=PASSPHRASE)["ok"])
            target = root / "config.yaml"
            with (
                patch.dict(os.environ, APP_CONFIG_PATH=str(target)),
                patch.object(service, "_activate_import_bundle") as activate,
            ):
                with self.assertRaisesRegex(ValueError, r"ssh\.known_hosts_path.*pins"):
                    service.inspect_bundle_file(artifact.path, passphrase=PASSPHRASE)
                target.write_text(json.dumps({"ssh": {"known_hosts_path": str(root / "pins")}}))
                for check in (
                    service.inspect_bundle_file, service.preflight_import_bundle_file, service.import_bundle_from_file,
                ):
                    with self.subTest(check=check.__name__):
                        with self.assertRaisesRegex(ValueError, r"ssh\.known_hosts_path.*pins"):
                            check(artifact.path, passphrase=PASSPHRASE)
                activate.assert_not_called()


class InterruptedStagedTreeCleanupTests(_ImportRootCleanup):
    """#1273: a crash while rollback deletes the unconsumed staged segment tree."""

    artifact: Any = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._class_directory = tempfile.TemporaryDirectory()
        source = _deployment(Path(cls._class_directory.name) / "source", "candidate")
        source.runtime.write_bytes(CANDIDATE_RUNTIME)
        source.mapping.write_bytes(CANDIDATE_MAPPING)
        source.tls.mkdir()
        (source.tls / CANDIDATE_TLS[0]).write_bytes(b"synthetic candidate trust\n")
        cls.artifact = source.service.export_bundle_to_file(
            packaging="tar.zst",
            encrypt=True,
            passphrase=PASSPHRASE,
            included_paths=[
                HISTORY_DB_KEY,
                RUNTIME_OVERRIDES_FILE_KEY,
                MAPPING_FILE_KEY,
                TLS_TRUST_KEY,
            ],
        )

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.artifact is not None:
            cls.artifact.cleanup()
        cls._class_directory.cleanup()

    def _target(self) -> _Deployment:
        target = _deployment(Path(self._directory.name) / "target", "prior")
        target.runtime.write_bytes(PRIOR_RUNTIME)
        target.tls.mkdir()
        (target.tls / PRIOR_TLS[0]).write_bytes(b"synthetic prior trust\n")
        self.prior_generation_id = _catalog_generation(target.segments)
        return target

    def _import_in_child(
        self,
        target: _Deployment,
        install_fault: Callable[[], list[Any]],
    ) -> int:
        pid = os.fork()
        if pid == 0:  # pragma: no cover - runs only in the child
            code = UNEXPECTED_EXIT
            try:
                for active in install_fault():
                    active.start()
                target.service.import_bundle_from_file(
                    self.artifact.path,
                    passphrase=PASSPHRASE,
                )
                code = FINISHED_EXIT
            except BaseException:
                code = UNEXPECTED_EXIT
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status)

    def _recover(self, target: _Deployment, *, apply: bool) -> dict[str, Any]:
        config_path = str(target.runtime.parent / "config.yaml")
        with patch.dict(os.environ, {"APP_CONFIG_PATH": config_path}):
            return recover_pending_rotation(
                source=target.hot,
                segments_directory=target.segments,
                apply=apply,
            )

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork to model process loss")
    def test_crash_inside_staged_segment_tree_delete_recovers_the_prior_generation(
        self,
    ) -> None:
        target = self._target()
        staged_prefix = f".{target.segments.name}.restore-"

        def install_fault() -> list[Any]:
            def fail_configuration_folder(*_args: Any, **_kwargs: Any) -> None:
                raise RuntimeError("synthetic configuration folder activation failure")

            def delete_one_file_then_exit(path: Any, *args: Any, **kwargs: Any) -> None:
                if Path(path).name.startswith(staged_prefix):
                    # Process loss part-way through deleting the staged tree:
                    # one file is gone, the rest remain.
                    for child in sorted(Path(path).rglob("*")):
                        if child.is_file() and not child.is_symlink():
                            child.unlink()
                            break
                    os._exit(CRASH_EXIT)
                _ORIGINAL_RMTREE(path, *args, **kwargs)

            return [
                patch.object(
                    _ImportActivationTransaction,
                    "activate_directory",
                    fail_configuration_folder,
                ),
                patch("shutil.rmtree", delete_one_file_then_exit),
            ]

        exit_code = self._import_in_child(target, install_fault)

        # The child stopped inside the staged-tree delete, after history was
        # staged and journaled and before history was activated.
        self.assertEqual(exit_code, CRASH_EXIT)
        marker = activation_pending_path(target.hot)
        self.assertTrue(marker.exists())
        journal = json.loads(marker.read_text(encoding="utf-8"))
        staged_name = journal["segments"]["staged_name"]
        self.assertTrue(staged_name.startswith(staged_prefix))
        self.assertEqual(_hot_events(target.hot), ["prior-hot"])
        self.assertEqual(_catalog_generation(target.segments), self.prior_generation_id)
        staged = target.segments.parent / staged_name

        dry_run = self._recover(target, apply=False)
        self.assertEqual(dry_run["recovery_state"], "prior-generation-ready-to-restore")
        self.assertTrue(marker.exists())

        result = self._recover(target, apply=True)

        self.assertEqual(result["recovery_state"], "prior-generation-restored")
        self.assertFalse(marker.exists())
        self.assertFalse(staged.exists())
        self.assertEqual(target.runtime.read_bytes(), PRIOR_RUNTIME)
        self.assertFalse(target.mapping.exists())
        self.assertEqual(sorted(os.listdir(target.tls)), PRIOR_TLS)
        self.assertEqual(_hot_events(target.hot), ["prior-hot"])
        self.assertEqual(_catalog_generation(target.segments), self.prior_generation_id)
        # History starts on the recovered generation.
        store = HistoryStore(
            str(target.hot),
            recover_unreadable_database=False,
            segment_catalog_path=target.segments / "catalog.json",
        )
        self.assertEqual(store._segmented_reader().counts()["event_count"], 2)

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork to model process loss")
    def test_malformed_configuration_target_kind_is_refused_and_changes_nothing(
        self,
    ) -> None:
        # #1287, same class: a whole-import journal's target kind is also a
        # discriminator tested for set membership.
        target = self._target()

        def hard_exit(*_args: Any, **_kwargs: Any) -> None:
            os._exit(CRASH_EXIT)

        exit_code = self._import_in_child(
            target,
            lambda: [
                patch.object(
                    _ImportActivationTransaction, "activate_segmented_history", hard_exit
                )
            ],
        )
        self.assertEqual(exit_code, CRASH_EXIT)
        marker = activation_pending_path(target.hot)
        original = marker.read_bytes()
        # Control: the journal as written reaches the prior-generation result.
        dry_run = self._recover(target, apply=False)
        self.assertEqual(dry_run["recovery_state"], "prior-generation-ready-to-restore")
        for value in ("not-a-kind", [], {}):
            journal = json.loads(original)
            self.assertTrue(journal["targets"])
            journal["targets"][0]["kind"] = value
            marker.write_bytes(
                json.dumps(journal, sort_keys=True, separators=(",", ":")).encode("utf-8")
            )
            marker.chmod(0o600)
            before = _tree_snapshot(target.root)
            for apply in (False, True):
                with self.subTest(value=value, apply=apply):
                    with self.assertRaises(ValueError) as refused:
                        self._recover(target, apply=apply)
                    self.assertEqual(getattr(refused.exception, "reason", None), "journal-invalid")
                    self.assertIn("a target kind is not recognised.", str(refused.exception))
                    self.assertEqual(_tree_snapshot(target.root), before)


class MalformedJournalDiscriminatorTests(_ImportRootCleanup):
    """#1287: malformed phase and prior-kind fields refuse without a TypeError."""

    def _history_only_journal(self) -> tuple[Path, Path, dict[str, Any]]:
        root = Path(self._directory.name)
        source, segments = _create_history(root / "live", "prior")
        candidate_source, candidate_segments = _create_history(root / "candidate", "candidate")
        transaction_id = "restore-test-0001"
        staged_hot = source.parent / f".{source.name}.restore-{transaction_id}"
        staged_segments = segments.parent / f".{segments.name}.restore-{transaction_id}"
        shutil.copy2(candidate_source, staged_hot)
        shutil.copytree(candidate_segments, staged_segments)
        journal = {
            "journal_version": 1,
            "operation": "segmented-restore",
            "transaction_id": transaction_id,
            "phase": "prepared",
            "generation_id": _catalog_generation(candidate_segments),
            "hot": {
                "target_name": source.name,
                "staged_name": staged_hot.name,
                "previous_name": f".{source.name}.previous-{transaction_id}",
                "prior": record_restore_file(source),
                "candidate": record_restore_file(staged_hot),
            },
            "segments": {
                "target_name": segments.name,
                "staged_name": staged_segments.name,
                "previous_name": f".{segments.name}.previous-{transaction_id}",
                "prior": record_restore_tree(segments),
                "candidate": record_restore_tree(staged_segments),
            },
        }
        shutil.rmtree(root / "candidate")
        return source, segments, journal

    @staticmethod
    def _write_journal(source: Path, journal: dict[str, Any]) -> None:
        marker = activation_pending_path(source)
        marker.write_bytes(
            json.dumps(journal, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        marker.chmod(0o600)

    def test_malformed_discriminators_are_refused_and_change_nothing(self) -> None:
        source, segments, journal = self._history_only_journal()
        root = Path(self._directory.name)

        # Control: the well-formed journal reaches the prior-generation result.
        self._write_journal(source, journal)
        control = recover_pending_rotation(
            source=source, segments_directory=segments, apply=False
        )
        self.assertEqual(control["recovery_state"], "prior-generation-ready-to-restore")

        cases: list[tuple[str, Callable[[dict[str, Any], Any], None], Any, str]] = []
        phase_message = "Segmented restore phase is invalid."
        record_message = "Segmented restore journal artifact record is invalid."

        def set_phase(payload: dict[str, Any], value: Any) -> None:
            payload["phase"] = value

        def set_hot_kind(payload: dict[str, Any], value: Any) -> None:
            payload["hot"]["prior"]["kind"] = value

        def set_segments_kind(payload: dict[str, Any], value: Any) -> None:
            payload["segments"]["prior"]["kind"] = value

        def set_operation(payload: dict[str, Any], value: Any) -> None:
            payload["operation"] = value

        # Control: an unknown string already takes the validation-error path.
        cases.append(("phase", set_phase, "not-a-phase", phase_message))
        cases.append(
            ("operation", set_operation, "not-an-operation", "History activation journal is invalid.")
        )
        for value in ([], {}):
            cases.append(
                ("operation", set_operation, value, "History activation journal is invalid.")
            )
            cases.append(("phase", set_phase, value, phase_message))
            cases.append(("hot.prior.kind", set_hot_kind, value, record_message))
            cases.append(("segments.prior.kind", set_segments_kind, value, record_message))

        for field, mutate, value, message in cases:
            malformed = json.loads(json.dumps(journal))
            mutate(malformed, value)
            self._write_journal(source, malformed)
            before = _tree_snapshot(root)
            for apply in (False, True):
                with self.subTest(field=field, value=value, apply=apply):
                    with self.assertRaises(ValueError) as refused:
                        recover_pending_rotation(
                            source=source, segments_directory=segments, apply=apply
                        )
                    self.assertEqual(str(refused.exception), message)
                    self.assertEqual(_tree_snapshot(root), before)


def _history_database(path: Path, timestamps: list[str]) -> Path:
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA)
        HistoryStore._synchronize_table_counts(connection)
        for index, observed_at in enumerate(timestamps):
            connection.execute(
                """
                INSERT INTO metric_samples (
                    observed_at, system_id, enclosure_key, slot, slot_label,
                    metric_name, value_integer
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    observed_at,
                    "synthetic-system",
                    "synthetic-enclosure",
                    index,
                    f"slot-{index}",
                    "temperature_c",
                    30 + index,
                ),
            )
    connection.close()
    return path


class RestoreTimestampSizeTests(_ImportRootCleanup):
    """#1292: restore admission refuses runaway timestamp text."""

    ORDINARY = "2025-01-01T00:00:00+00:00"
    MEGABYTE = 1024 * 1024
    PADDED = ORDINARY + " " * MEGABYTE
    LONG_FRACTION = "2025-01-01T00:00:00." + "1" * MEGABYTE + "+00:00"
    NANOSECONDS = "2025-01-01T00:00:00.123456789+00:00"

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self._directory.name)

    def test_long_fraction_fixture_is_a_parseable_timestamp(self) -> None:
        from datetime import datetime

        self.assertIsNotNone(datetime.fromisoformat(self.LONG_FRACTION).tzinfo)

    def test_history_member_validation_refuses_oversized_timestamps(self) -> None:
        control = _history_database(
            self.root / "control.sqlite3", [self.ORDINARY, self.NANOSECONDS]
        )
        SystemBackupService._validate_history_member(control)
        for label, value in (("padded", self.PADDED), ("fraction", self.LONG_FRACTION)):
            with self.subTest(label=label):
                candidate = _history_database(
                    self.root / f"{label}.sqlite3", [self.ORDINARY, value]
                )
                with self.assertRaises(ValueError) as refused:
                    SystemBackupService._validate_history_member(candidate)
                self.assertIn("metric_samples.observed_at", str(refused.exception))
                self.assertIn("Nothing was restored", str(refused.exception))

    def test_slot_event_timestamp_is_bounded_too(self) -> None:
        candidate = _history_database(self.root / "events.sqlite3", [self.ORDINARY])
        with sqlite3.connect(candidate) as connection:
            connection.execute(
                """
                INSERT INTO slot_events (
                    observed_at, system_id, enclosure_key, slot,
                    slot_label, event_type, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (self.PADDED, "synthetic-system", "synthetic-enclosure", 1, "slot-1", "x", "{}"),
            )
        connection.close()
        with self.assertRaises(ValueError) as refused:
            SystemBackupService._validate_history_member(candidate)
        self.assertIn("slot_events.observed_at", str(refused.exception))

    def test_direct_restore_refuses_and_leaves_live_history_byte_identical(self) -> None:
        live = self.root / "live" / "history.sqlite3"
        live.parent.mkdir()
        store = HistoryStore(str(live), recover_unreadable_database=False)
        control = _history_database(
            self.root / "control.sqlite3", [self.ORDINARY, self.NANOSECONDS]
        )
        store.restore_backup(control)
        with closing(sqlite3.connect(f"{live.as_uri()}?mode=ro", uri=True)) as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM metric_samples").fetchone()[0],
                2,
            )
        for label, value in (("padded", self.PADDED), ("fraction", self.LONG_FRACTION)):
            with self.subTest(label=label):
                candidate = _history_database(
                    self.root / f"{label}.sqlite3", [self.ORDINARY, value]
                )
                before = _tree_snapshot(live.parent)
                with self.assertRaises(ValueError) as refused:
                    store.restore_backup(candidate)
                self.assertIn("metric_samples.observed_at", str(refused.exception))
                self.assertEqual(_tree_snapshot(live.parent), before)


def _metric_rows(path: Path) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        return connection.execute(
            "SELECT observed_at, slot, value_integer FROM metric_samples ORDER BY id"
        ).fetchall()


def _dump(path: Path) -> list[str]:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        return list(connection.iterdump())


class _UnsegmentedBackupService(SystemBackupService):
    def _load_app_settings(self):  # type: ignore[override]
        return self.app_settings


class RollbackSnapshotTimestampBoundTests(_ImportRootCleanup):
    """#1292: the bound guards incoming backups, never the import's own rollback.

    Earlier versions admitted longer timestamp text, so a live history can
    already hold some. A failed import must still return that history.
    """

    ORDINARY = RestoreTimestampSizeTests.ORDINARY
    OVERSIZED = ORDINARY + " " * 300

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self._directory.name)

    def _service(self, root: Path, history: Path) -> _UnsegmentedBackupService:
        from history_service.config import HistorySettings
        from tests.test_interrupted_restore_recovery import _settings

        return _UnsegmentedBackupService(
            HistorySettings(
                sqlite_path=str(history),
                backup_dir=str(root / "backups"),
                startup_grace_seconds=0,
            ),
            HistoryStore(str(history), recover_unreadable_database=False),
            _settings(root),
        )

    def _artifact(self) -> Any:
        source_history = _history_database(
            self.root / "source.sqlite3", [self.ORDINARY, self.ORDINARY]
        )
        source = self._service(self.root / "source", source_history)
        artifact = source.export_bundle_to_file(
            packaging="tar.zst",
            encrypt=True,
            passphrase=PASSPHRASE,
            included_paths=[HISTORY_DB_KEY],
        )
        self.addCleanup(artifact.cleanup)
        return artifact

    def test_failed_import_restores_a_live_history_with_an_oversized_timestamp(
        self,
    ) -> None:
        artifact = self._artifact()
        live_dir = self.root / "live-history"
        live_dir.mkdir()
        live = _history_database(live_dir / "history.sqlite3", [self.OVERSIZED])
        target = self._service(self.root / "target", live)
        original_rows = _metric_rows(live)
        self.assertEqual(original_rows, [(self.OVERSIZED, 0, 30)])
        original_dump = _dump(live)

        activated: list[bool] = []
        real_activate = _ImportActivationTransaction.activate_history

        def activate_then_mark(transaction, store, member_key):
            real_activate(transaction, store, member_key)
            activated.append(True)

        def fail_after_history_activation():
            if activated:
                raise RuntimeError("injected settings reload failure")
            return target.app_settings

        with patch.object(
            _ImportActivationTransaction, "activate_history", activate_then_mark
        ), patch.object(
            target, "_load_app_settings", side_effect=fail_after_history_activation
        ):
            with self.assertRaises(RuntimeError) as failed:
                target.import_bundle_from_file(artifact.path, passphrase=PASSPHRASE)

        self.assertEqual(activated, [True])
        self.assertIn("injected settings reload failure", str(failed.exception))
        self.assertNotIn("Rollback failed", str(failed.exception))
        # The rollback restores the original SQL contents (rows and full
        # dump), not identical file bytes: the SQLite copy rewrites header
        # fields such as the change counter, as it always has.
        self.assertEqual(_metric_rows(live), original_rows)
        self.assertEqual(_dump(live), original_dump)
        # The imported history was published and is now gone again.
        self.assertNotIn((self.ORDINARY, 0, 30), _metric_rows(live))

    def test_public_restore_refuses_an_oversized_backup_however_it_is_called(
        self,
    ) -> None:
        (self.root / "live").mkdir()
        live = _history_database(self.root / "live" / "history.sqlite3", [self.ORDINARY])
        store = HistoryStore(str(live), recover_unreadable_database=False)
        candidate = _history_database(
            self.root / "candidate.sqlite3", [self.ORDINARY, self.OVERSIZED]
        )
        original_dump = _dump(live)
        attempts: list[Callable[[], None]] = [
            lambda: store.restore_backup(candidate),
            lambda: store.restore_backup(source_path=candidate),
            lambda: store.restore_backup(candidate, rollback_snapshot=True),  # type: ignore[call-arg]
            lambda: store.restore_backup(candidate, True),  # type: ignore[call-arg]
        ]
        for index, attempt in enumerate(attempts):
            with self.subTest(attempt=index):
                with self.assertRaises((ValueError, TypeError)):
                    attempt()
                self.assertEqual(_dump(live), original_dump)
                self.assertNotIn((self.OVERSIZED, 0, 30), _metric_rows(live))

    def test_rollback_restore_only_accepts_the_snapshot_the_store_created(self) -> None:
        (self.root / "live").mkdir()
        live = _history_database(self.root / "live" / "history.sqlite3", [self.ORDINARY])
        store = HistoryStore(str(live), recover_unreadable_database=False)
        candidate = _history_database(
            self.root / "candidate.sqlite3", [self.ORDINARY, self.OVERSIZED]
        )
        original_dump = _dump(live)
        restore_snapshot: Callable[[Path], None] | None = getattr(
            store, "_restore_rollback_snapshot", None
        )
        assert restore_snapshot is not None, "the store has no private rollback restore"
        create_snapshot: Callable[[Path], Path] = getattr(store, "_create_rollback_snapshot")

        # A backup the store did not create as a rollback snapshot is refused.
        with self.assertRaises(ValueError):
            restore_snapshot(candidate)
        self.assertEqual(_dump(live), original_dump)

        # An ordinary store backup is not a rollback snapshot either.
        plain_backup = store.create_backup(self.root / "plain", retention_count=1)
        assert plain_backup is not None
        with self.assertRaises(ValueError):
            restore_snapshot(plain_backup)

        # A registered snapshot whose file was replaced is refused.
        snapshot = create_snapshot(self.root / "rollback-a")
        os.replace(candidate, snapshot)
        with self.assertRaises(ValueError):
            restore_snapshot(snapshot)
        self.assertEqual(_dump(live), original_dump)
        self.assertNotIn((self.OVERSIZED, 0, 30), _metric_rows(live))

        # The store's own snapshot restores once, with its original contents.
        snapshot = create_snapshot(self.root / "rollback-b")
        replacement = _history_database(self.root / "replacement.sqlite3", [self.ORDINARY] * 3)
        store.restore_backup(replacement)
        self.assertEqual(len(_metric_rows(live)), 3)
        restore_snapshot(snapshot)
        self.assertEqual(_dump(live), original_dump)
        with self.assertRaises(ValueError):
            restore_snapshot(snapshot)

    def test_incoming_backup_with_an_oversized_timestamp_is_still_refused(self) -> None:
        live = self.root / "live" / "history.sqlite3"
        live.parent.mkdir()
        store = HistoryStore(str(live), recover_unreadable_database=False)
        candidate = _history_database(
            self.root / "candidate.sqlite3", [self.ORDINARY, self.OVERSIZED]
        )
        before = live.read_bytes()
        with self.assertRaises(ValueError) as refused:
            store.restore_backup(candidate)
        self.assertIn("metric_samples.observed_at", str(refused.exception))
        self.assertEqual(live.read_bytes(), before)
        with self.assertRaises(ValueError):
            SystemBackupService._validate_history_member(candidate)


class RollbackSnapshotContentBoundTests(_ImportRootCleanup):
    """#1292: a rollback restores only the over-long timestamps its snapshot held.

    The allowance is counted on the store's private copy before the snapshot
    is published and checked on the private restore copy before it is
    published, so what the snapshot path later holds cannot widen it.
    """

    ORDINARY = RestoreTimestampSizeTests.ORDINARY
    OVERSIZED = RollbackSnapshotTimestampBoundTests.OVERSIZED
    # Same length as OVERSIZED, different content.
    FOREIGN = "2024-01-01T00:00:00+00:00" + " " * 300

    _service = RollbackSnapshotTimestampBoundTests._service
    _artifact = RollbackSnapshotTimestampBoundTests._artifact

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self._directory.name)

    def _store_with_snapshot(self) -> tuple[Path, HistoryStore, Path, list[str], list[str]]:
        """A live history holding one over-long timestamp, its rollback
        snapshot, then an imported history published over it."""
        (self.root / "live").mkdir()
        live = _history_database(self.root / "live" / "history.sqlite3", [self.OVERSIZED])
        store = HistoryStore(str(live), recover_unreadable_database=False)
        original_dump = _dump(live)
        snapshot = store._create_rollback_snapshot(self.root / "rollback")
        assert snapshot is not None
        store.restore_backup(
            _history_database(self.root / "imported.sqlite3", [self.ORDINARY, self.ORDINARY])
        )
        imported_dump = _dump(live)
        self.assertNotEqual(imported_dump, original_dump)
        return live, store, snapshot, original_dump, imported_dump

    @contextmanager
    def _inside_restore_lock(self, action: Callable[[], None]):
        """Run ``action`` once, after the snapshot identity check, while the
        rollback restore holds the real history write lock."""
        real_lock = store_module.history_write_lock
        armed = [True]

        @contextmanager
        def wrapped(file_path: Path, *, blocking: bool):
            with real_lock(file_path, blocking=blocking):
                if armed:
                    armed.clear()
                    action()
                yield

        with patch.object(store_module, "history_write_lock", wrapped):
            yield
        self.assertEqual(armed, [], "the rollback restore never took the lock")

    def _assert_refused_and_unchanged(
        self, refused: Any, live: Path, imported_dump: list[str]
    ) -> None:
        message = str(refused.exception)
        self.assertIn("metric_samples.observed_at", message)
        self.assertIn("that the snapshot did not hold", message)
        self.assertEqual(_dump(live), imported_dump)
        self.assertNotIn((self.FOREIGN, 0, 30), _metric_rows(live))

    def test_untampered_snapshot_restores_its_over_long_timestamp(self) -> None:
        live, store, snapshot, original_dump, _ = self._store_with_snapshot()
        store._restore_rollback_snapshot(snapshot)
        self.assertEqual(_dump(live), original_dump)
        self.assertEqual(_metric_rows(live), [(self.OVERSIZED, 0, 30)])

    def test_identical_copy_swapped_in_after_the_identity_check_restores(self) -> None:
        # Control for the injector below: it reaches the restore, and only
        # the content decides.
        live, store, snapshot, original_dump, _ = self._store_with_snapshot()
        copy = self.root / "copy.sqlite3"
        shutil.copyfile(snapshot, copy)
        with self._inside_restore_lock(lambda: os.replace(copy, snapshot)):
            store._restore_rollback_snapshot(snapshot)
        self.assertEqual(_dump(live), original_dump)

    def test_snapshot_replaced_after_the_identity_check_is_refused(self) -> None:
        live, store, snapshot, _, imported_dump = self._store_with_snapshot()
        foreign = _history_database(self.root / "foreign.sqlite3", [self.FOREIGN])
        with self._inside_restore_lock(lambda: os.replace(foreign, snapshot)):
            with self.assertRaises(ValueError) as refused:
                store._restore_rollback_snapshot(snapshot)
        self._assert_refused_and_unchanged(refused, live, imported_dump)

    def test_snapshot_rewritten_in_place_with_size_and_mtime_kept_is_refused(self) -> None:
        live, store, snapshot, _, imported_dump = self._store_with_snapshot()
        rewritten = self.root / "rewritten.sqlite3"
        shutil.copyfile(snapshot, rewritten)
        with closing(sqlite3.connect(rewritten)) as connection:
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute(
                "UPDATE metric_samples SET observed_at = ? WHERE observed_at = ?",
                (self.FOREIGN, self.OVERSIZED),
            )
            connection.commit()
        content = rewritten.read_bytes()
        before = os.stat(snapshot)
        self.assertEqual(len(content), before.st_size)
        with open(snapshot, "r+b") as handle:
            handle.write(content)
            handle.truncate()
        os.utime(snapshot, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = os.stat(snapshot)
        self.assertEqual(
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns),
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns),
        )
        with self.assertRaises(ValueError) as refused:
            store._restore_rollback_snapshot(snapshot)
        self._assert_refused_and_unchanged(refused, live, imported_dump)

    def _plant_wal(self, snapshot: Path) -> None:
        """Leave a write-ahead log next to the snapshot that changes its rows."""
        work = self.root / "wal-work"
        work.mkdir()
        copy = work / "copy.sqlite3"
        shutil.copyfile(snapshot, copy)
        connection = sqlite3.connect(copy)
        try:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal"
            )
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute(
                "UPDATE metric_samples SET observed_at = ? WHERE observed_at = ?",
                (self.FOREIGN, self.OVERSIZED),
            )
            connection.commit()
            shutil.copyfile(f"{copy}-wal", f"{snapshot}-wal")
        finally:
            connection.close()

    def test_planted_wal_sidecar_is_refused(self) -> None:
        live, store, snapshot, _, imported_dump = self._store_with_snapshot()
        self._plant_wal(snapshot)
        with self.assertRaises(ValueError) as refused:
            store._restore_rollback_snapshot(snapshot)
        self._assert_refused_and_unchanged(refused, live, imported_dump)

    def test_more_copies_of_the_held_value_than_the_snapshot_held_are_refused(self) -> None:
        live, store, snapshot, _, imported_dump = self._store_with_snapshot()
        repeated = _history_database(
            self.root / "repeated.sqlite3", [self.OVERSIZED, self.OVERSIZED]
        )
        with self._inside_restore_lock(lambda: os.replace(repeated, snapshot)):
            with self.assertRaises(ValueError) as refused:
                store._restore_rollback_snapshot(snapshot)
        self._assert_refused_and_unchanged(refused, live, imported_dump)
        self.assertNotIn((self.OVERSIZED, 1, 31), _metric_rows(live))

    def test_allowance_is_counted_before_the_snapshot_is_published(self) -> None:
        (self.root / "live").mkdir()
        live = _history_database(self.root / "live" / "history.sqlite3", [self.OVERSIZED])
        store = HistoryStore(str(live), recover_unreadable_database=False)
        rollback_dir = self.root / "rollback"
        foreign = _history_database(self.root / "foreign.sqlite3", [self.FOREIGN])
        real_publish = HistoryStore._publish_replacement

        def publish_then_swap(
            instance: HistoryStore, temp_path: Path, target_path: Path, **kwargs: Any
        ) -> None:
            real_publish(instance, temp_path, target_path, **kwargs)
            if Path(target_path).parent == rollback_dir:
                os.replace(foreign, target_path)

        with patch.object(HistoryStore, "_publish_replacement", publish_then_swap):
            snapshot = store._create_rollback_snapshot(rollback_dir)
        assert snapshot is not None
        self.assertFalse(foreign.exists(), "the swap after publication did not run")
        store.restore_backup(_history_database(self.root / "imported.sqlite3", [self.ORDINARY]))
        imported_dump = _dump(live)
        with self.assertRaises(ValueError) as refused:
            store._restore_rollback_snapshot(snapshot)
        self._assert_refused_and_unchanged(refused, live, imported_dump)

    def test_failed_import_with_a_changed_snapshot_fails_closed_and_keeps_it(self) -> None:
        artifact = self._artifact()
        live_dir = self.root / "live-history"
        live_dir.mkdir()
        live = _history_database(live_dir / "history.sqlite3", [self.OVERSIZED])
        target = self._service(self.root / "target", live)
        snapshots: list[Path] = []
        real_create = HistoryStore._create_rollback_snapshot

        def record_snapshot(store: HistoryStore, backup_dir: Path) -> Path | None:
            snapshot = real_create(store, backup_dir)
            if snapshot is not None:
                snapshots.append(Path(snapshot))
            return snapshot

        activated_dumps: list[list[str]] = []
        real_activate = _ImportActivationTransaction.activate_history

        def activate_then_tamper(transaction, store, member_key):
            real_activate(transaction, store, member_key)
            self._plant_wal(snapshots[-1])
            activated_dumps.append(_dump(live))

        def fail_after_history_activation():
            if activated_dumps:
                raise RuntimeError("injected settings reload failure")
            return target.app_settings

        with patch.object(
            HistoryStore, "_create_rollback_snapshot", record_snapshot
        ), patch.object(
            _ImportActivationTransaction, "activate_history", activate_then_tamper
        ), patch.object(
            target, "_load_app_settings", side_effect=fail_after_history_activation
        ):
            with self.assertRaises(RuntimeError) as failed:
                target.import_bundle_from_file(artifact.path, passphrase=PASSPHRASE)

        message = str(failed.exception)
        self.assertIn("Import activation rollback is incomplete", message)
        self.assertIn("that the snapshot did not hold", message)
        self.assertEqual(len(snapshots), 1)
        # The snapshot stays as recovery material and the history the import
        # published is left as it was, without the snapshot's changed rows.
        self.assertTrue(snapshots[0].is_file())
        self.assertEqual(_dump(live), activated_dumps[0])
        self.assertEqual(
            _metric_rows(live), [(self.ORDINARY, 0, 30), (self.ORDINARY, 1, 31)]
        )


class DamagedHistoryRestoreTests(_ImportRootCleanup):
    """Allow FULL restore when the live v1 history database is corrupt (#1963)."""

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self._directory.name)

    def _make_history_with_rows(self, db_path: Path, system_id: str, count: int = 60) -> HistoryStore:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        store = HistoryStore(db_path, initialize=True)
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executemany(
                "INSERT INTO metric_samples "
                "(observed_at, system_id, enclosure_key, slot, slot_label, metric_name, value_integer, device_name, serial) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "2026-01-01T00:00:00+00:00",
                        system_id,
                        f"enc-{index}",
                        index,
                        f"Slot {index}",
                        "temperature_c",
                        30 + (index % 15),
                        f"da{index}",
                        f"SER-{system_id}-{index:04d}",
                    )
                    for index in range(count)
                ],
            )
            conn.commit()
        return store

    def _make_backup(self, label: str = "backup"):
        src_dir = self.root / f"src-{label}"
        src_dir.mkdir(parents=True, exist_ok=True)
        config_path = src_dir / "config.yaml"
        config_path.write_text(
            f"default_system_id: {label}\nsystems:\n  - id: {label}\n    label: {label}\n",
            encoding="utf-8",
        )
        db_path = src_dir / "history.sqlite3"
        store = self._make_history_with_rows(db_path, label, count=20)
        settings = HistorySettings(database_path=str(db_path), backup_dir=str(src_dir / "backups"))
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config_path)}):
            service = SystemBackupService(settings, store)
            artifact = service.export_bundle_to_file(
                packaging="tar.zst",
                encrypt=False,
                included_paths=[CONFIG_FILE_KEY, HISTORY_DB_KEY],
            )
        self.addCleanup(artifact.cleanup)
        return artifact

    def _make_target(self, name: str):
        tgt_dir = self.root / f"tgt-{name}"
        tgt_dir.mkdir(parents=True, exist_ok=True)
        config_path = tgt_dir / "config.yaml"
        original_config = "default_system_id: live\nsystems:\n  - id: live\n    label: live\n"
        config_path.write_text(original_config, encoding="utf-8")
        db_path = tgt_dir / "history.sqlite3"
        self._make_history_with_rows(db_path, "live", count=80)
        settings = HistorySettings(database_path=str(db_path), backup_dir=str(tgt_dir / "backups"))
        return tgt_dir, config_path, original_config, db_path, settings

    def _corrupt_pages(self, db_path: Path) -> None:
        raw = bytearray(db_path.read_bytes())
        page_size = 4096
        for page in range(1, len(raw) // page_size):
            offset = page * page_size
            raw[offset : offset + 512] = b"\xff" * 512
        db_path.write_bytes(raw)

    def _leave_uncheckpointed_wal(self, db_path: Path) -> None:
        script = (
            "import os, sqlite3\n"
            f"conn = sqlite3.connect({str(db_path)!r})\n"
            "conn.execute('PRAGMA journal_mode=WAL')\n"
            "conn.execute('PRAGMA wal_autocheckpoint=0')\n"
            "conn.execute(\"UPDATE metric_samples SET device_name = 'wal-live' WHERE slot = 0\")\n"
            "conn.commit()\n"
            "os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", script], check=True)

    def _assert_restored_db_ok(self, db_path: Path, expected_system: str = "backup") -> None:
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
            systems = {row[0] for row in conn.execute("SELECT DISTINCT system_id FROM metric_samples")}
            self.assertEqual(systems, {expected_system})
            count = conn.execute("SELECT count(*) FROM metric_samples").fetchone()[0]
            self.assertEqual(count, 20)

    def test_damaged_pages_with_sidecars_sets_aside_all_three_and_restores(self) -> None:
        artifact = self._make_backup()
        tgt_dir, config_path, _orig, db_path, settings = self._make_target("pages-wal")
        self._leave_uncheckpointed_wal(db_path)
        self._corrupt_pages(db_path)
        wal_path = Path(f"{db_path}-wal")
        shm_path = Path(f"{db_path}-shm")
        self.assertGreater(wal_path.stat().st_size, 0)
        self.assertGreater(shm_path.stat().st_size, 0)
        db_bytes = db_path.read_bytes()
        wal_bytes = wal_path.read_bytes()

        restore_store = HistoryStore(db_path, initialize=False)
        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config_path)}):
            result = SystemBackupService(settings, restore_store).import_bundle_from_file(artifact.path)

        self.assertTrue(result["restored_history_database"])
        set_aside = [Path(item) for item in result["set_aside_history_files"]]
        self.assertEqual(len(set_aside), 3)
        self.assertEqual(set_aside[0].read_bytes(), db_bytes)
        self.assertEqual(set_aside[1].read_bytes(), wal_bytes)
        self.assertTrue(set_aside[2].is_file())
        self.assertGreater(set_aside[2].stat().st_size, 0)
        self.assertTrue(set_aside[1].name.endswith("-wal"))
        self.assertTrue(set_aside[2].name.endswith("-shm"))
        self.assertFalse(any(".broken-" in path.name for path in set_aside))
        self.assertFalse(restore_store.quarantine_recovery_status()["history_recovery_required"])
        self._assert_restored_db_ok(db_path)

    def test_truncated_and_bad_header_files_are_set_aside_and_restored(self) -> None:
        artifact = self._make_backup()
        for mode in ("truncated", "bad_magic", "bad_header_encoding"):
            with self.subTest(mode=mode):
                _tgt_dir, config_path, _orig, db_path, settings = self._make_target(mode)
                raw = bytearray(db_path.read_bytes())
                if mode == "truncated":
                    damaged_bytes = bytes(raw[: len(raw) // 2])
                elif mode == "bad_magic":
                    raw[:16] = b"NOT-A-SQLITE-DB!"
                    damaged_bytes = bytes(raw)
                else:
                    # Header offset 56 corrupts text encoding and triggers SQLITE_CORRUPT
                    # with "malformed database schema (...)" rather than the usual text.
                    raw[56:60] = b"\xff\xff\xff\xff"
                    damaged_bytes = bytes(raw)
                db_path.write_bytes(damaged_bytes)

                restore_store = HistoryStore(db_path, initialize=False)
                with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config_path)}):
                    result = SystemBackupService(settings, restore_store).import_bundle_from_file(artifact.path)

                self.assertTrue(result["restored_history_database"])
                set_aside = [Path(item) for item in result["set_aside_history_files"]]
                self.assertGreaterEqual(len(set_aside), 1)
                self.assertEqual(set_aside[0].read_bytes(), damaged_bytes)
                for path in set_aside:
                    self.assertTrue(path.is_file())
                self.assertFalse(any(".broken-" in path.name for path in set_aside))
                self.assertFalse(restore_store.quarantine_recovery_status()["history_recovery_required"])
                self._assert_restored_db_ok(db_path)

    def test_non_corruption_snapshot_failures_still_refuse_without_renaming(self) -> None:
        artifact = self._make_backup()
        failures: list[tuple[str, Any]] = [
            ("locked", sqlite3.OperationalError("database is locked")),
            ("full", sqlite3.OperationalError("database or disk is full")),
            ("ioerr", sqlite3.OperationalError("disk I/O error")),
            ("permission", PermissionError("denied")),
            ("none", None),
        ]
        for label, outcome in failures:
            with self.subTest(label=label):
                tgt_dir, config_path, orig_config, db_path, settings = self._make_target(f"refuse-{label}")
                wal_path = Path(f"{db_path}-wal")
                shm_path = Path(f"{db_path}-shm")
                wal_path.write_bytes(b"live-wal")
                shm_path.write_bytes(b"live-shm")
                db_bytes = db_path.read_bytes()
                restore_store = HistoryStore(db_path, initialize=False)

                kwargs = (
                    {"return_value": None}
                    if outcome is None
                    else {"side_effect": outcome}
                )
                with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config_path)}), patch.object(
                    HistoryStore, "_create_rollback_snapshot", **kwargs
                ):
                    with self.assertRaises(Exception):
                        SystemBackupService(settings, restore_store).import_bundle_from_file(artifact.path)

                self.assertEqual(db_path.read_bytes(), db_bytes)
                self.assertEqual(wal_path.read_bytes(), b"live-wal")
                self.assertEqual(shm_path.read_bytes(), b"live-shm")
                self.assertEqual(list(tgt_dir.glob("*.damaged-before-restore-*")), [])
                self.assertEqual(config_path.read_text(encoding="utf-8"), orig_config)

    def test_failure_after_set_aside_before_publish_restores_damaged_files(self) -> None:
        artifact = self._make_backup()
        tgt_dir, config_path, orig_config, db_path, settings = self._make_target("fail-before-publish")
        self._leave_uncheckpointed_wal(db_path)
        self._corrupt_pages(db_path)
        wal_path = Path(f"{db_path}-wal")
        shm_path = Path(f"{db_path}-shm")
        db_bytes = db_path.read_bytes()
        wal_bytes = wal_path.read_bytes()
        restore_store = HistoryStore(db_path, initialize=False)

        with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config_path)}), patch.object(
            HistoryStore, "restore_validated_member", side_effect=RuntimeError("injected pre-publish failure")
        ):
            with self.assertRaisesRegex(RuntimeError, "injected pre-publish failure"):
                SystemBackupService(settings, restore_store).import_bundle_from_file(artifact.path)

        self.assertEqual(db_path.read_bytes(), db_bytes)
        self.assertEqual(wal_path.read_bytes(), wal_bytes)
        self.assertTrue(shm_path.is_file())
        self.assertGreater(shm_path.stat().st_size, 0)
        self.assertEqual(list(tgt_dir.glob("*.damaged-before-restore-*")), [])
        self.assertEqual(config_path.read_text(encoding="utf-8"), orig_config)

    def test_failure_after_publish_restores_exact_damaged_files(self) -> None:
        artifact = self._make_backup()
        for with_sidecars in (True, False):
            with self.subTest(with_sidecars=with_sidecars):
                tgt_dir, config_path, orig_config, db_path, settings = self._make_target(
                    f"fail-after-publish-{with_sidecars}"
                )
                wal_path = Path(f"{db_path}-wal")
                shm_path = Path(f"{db_path}-shm")
                wal_bytes = b""
                if with_sidecars:
                    self._leave_uncheckpointed_wal(db_path)
                    self._corrupt_pages(db_path)
                    wal_bytes = wal_path.read_bytes()
                else:
                    # Bad magic prevents mode=ro from creating WAL/SHM sidecars.
                    raw = bytearray(db_path.read_bytes())
                    raw[:16] = b"NOT-A-SQLITE-DB!"
                    db_path.write_bytes(raw)
                db_bytes = db_path.read_bytes()
                restore_store = HistoryStore(db_path, initialize=False)
                service = SystemBackupService(settings, restore_store)
                real_restore_member = HistoryStore.restore_validated_member
                published: list[bool] = []

                def publish_then_create_sidecars(store_self, *args, **kwargs):
                    real_restore_member(store_self, *args, **kwargs)
                    # Simulate a newly restored DB already having fresh sidecars.
                    wal_path.write_bytes(b"new-restored-wal")
                    shm_path.write_bytes(b"new-restored-shm")
                    published.append(True)

                real_load = service._load_app_settings

                def fail_after_publish():
                    if published:
                        raise RuntimeError("injected post-publish failure")
                    return real_load()

                with patch.dict(os.environ, {"APP_CONFIG_PATH": str(config_path)}), patch.object(
                    HistoryStore, "restore_validated_member", publish_then_create_sidecars
                ), patch.object(
                    service, "_load_app_settings", side_effect=fail_after_publish
                ):
                    with self.assertRaisesRegex(RuntimeError, "injected post-publish failure"):
                        service.import_bundle_from_file(artifact.path)

                self.assertEqual(db_path.read_bytes(), db_bytes)
                if with_sidecars:
                    self.assertEqual(wal_path.read_bytes(), wal_bytes)
                    self.assertTrue(shm_path.is_file())
                    self.assertNotEqual(shm_path.read_bytes(), b"new-restored-shm")
                else:
                    self.assertFalse(wal_path.exists())
                    self.assertFalse(shm_path.exists())
                self.assertEqual(list(tgt_dir.glob("*.damaged-before-restore-*")), [])
                self.assertEqual(list(tgt_dir.glob("*.rollback-discard-*")), [])
                self.assertEqual(config_path.read_text(encoding="utf-8"), orig_config)


if __name__ == "__main__":
    unittest.main()
