"""An imported history publication stays bound to the checked private copy.

The private copy must have one name, and the descriptor published by rename
must still contain the bytes accepted after SQLite and member checks. Every
fixture is synthetic and lives in a temporary directory.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Callable
from unittest.mock import patch

from history_service import store as store_module
from history_service.store import HistoryStore, VALIDATED_MEMBER_CHANGED_MESSAGE
from history_service.system_backup import SystemBackupService
from tests import test_import_validated_member as validated
from tests import test_restore_refusal_cleanup as refusal
from tests.test_restore_history_schema_gate import _write_bundle


class ImportPublicationBindingTests(refusal._ImportRootCleanup):
    """The checked private copy is the exact single-link file published."""

    _service = refusal.RollbackSnapshotTimestampBoundTests._service
    _artifact = refusal.RollbackSnapshotTimestampBoundTests._artifact
    ORDINARY = validated.ORDINARY
    IMPORTED_ROWS = validated.ImportInstallsTheValidatedMemberTests.IMPORTED_ROWS

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self._directory.name)
        self.artifact = self._artifact()
        live_dir = self.root / "live-history"
        live_dir.mkdir()
        self.live = refusal._history_database(
            live_dir / "history.sqlite3",
            [validated.ORDINARY],
        )
        self.target = self._service(self.root / "target", self.live)
        self.original_dump = refusal._dump(self.live)
        self.original_rows = refusal._metric_rows(self.live)
        self.publication_seen = False

    def _import(
        self,
        change_private_copy: Callable[[Path, int], None] | None,
    ) -> None:
        real_publish = HistoryStore._publish_replacement

        def change_then_publish(
            store: HistoryStore,
            temp_path: Path,
            target_path: Path,
            **kwargs,
        ) -> None:
            if target_path == self.live and kwargs.get("expected_content") is not None and not self.publication_seen:
                descriptor = kwargs.get("temp_descriptor")
                self.assertIsInstance(descriptor, int)
                if not isinstance(descriptor, int):
                    self.fail("history publication did not retain its descriptor")
                before = os.fstat(descriptor)
                self.publication_seen = True
                if change_private_copy is not None:
                    change_private_copy(temp_path, descriptor)
                after = os.fstat(descriptor)
                self.assertEqual(
                    (after.st_dev, after.st_ino),
                    (before.st_dev, before.st_ino),
                    "the private publication descriptor changed identity",
                )
            real_publish(store, temp_path, target_path, **kwargs)

        with patch.object(HistoryStore, "_publish_replacement", change_then_publish):
            self.target.import_bundle_from_file(
                self.artifact.path,
                passphrase=refusal.PASSPHRASE,
            )

    def _rewrite_metric_in_place(self, path: Path, *, suffix: str) -> None:
        replacement = self.root / f"changed-private-copy-{suffix}.sqlite3"
        shutil.copyfile(path, replacement)
        with closing(sqlite3.connect(replacement)) as connection:
            connection.execute("UPDATE metric_samples SET value_integer = 777")
            connection.commit()
        replacement_bytes = replacement.read_bytes()
        self.assertEqual(len(replacement_bytes), path.stat().st_size)
        with path.open("r+b") as handle:
            handle.write(replacement_bytes)
            handle.truncate()

    def _assert_refused_unchanged(
        self,
        refused: Exception,
        *,
        publication_seen: bool | None = True,
    ) -> None:
        if publication_seen is not None:
            self.assertIs(self.publication_seen, publication_seen)
        self.assertEqual(str(refused), VALIDATED_MEMBER_CHANGED_MESSAGE)
        self.assertEqual(refusal._dump(self.live), self.original_dump)
        self.assertEqual(refusal._metric_rows(self.live), self.original_rows)

    def _assert_refused_absent(self, refused: Exception) -> None:
        self.assertTrue(self.publication_seen, "history publication was never reached")
        self.assertEqual(str(refused), VALIDATED_MEMBER_CHANGED_MESSAGE)
        self.assertFalse(os.path.lexists(self.live), "a refused first publication left live history")

    def test_clean_private_copy_is_published(self) -> None:
        member, = self.artifact.manifest["files"]
        digest = (member["size_bytes"], member["sha256"])
        real_hash = HistoryStore._hash_private_publication_descriptor
        observations = []

        def record_hash(descriptor):
            observed = real_hash(descriptor)
            observations.append((self.publication_seen, observed))
            return observed

        with (
            patch.object(store_module, "MAX_IMPORT_COUNTED_ROWS", 2, create=True),
            patch.object(HistoryStore, "_hash_private_publication_descriptor", staticmethod(record_hash)),
            patch.object(HistoryStore, "_recount_restored_table_counts",
                         wraps=HistoryStore._recount_restored_table_counts) as recount,
        ):
            self._import(None)
        self.assertTrue(self.publication_seen)
        self.assertEqual(refusal._metric_rows(self.live), self.IMPORTED_ROWS)
        recount.assert_not_called()
        self.assertEqual(observations, [(True, digest), (True, digest)])  # Before and after rename.

    def test_full_export_before_counter_initialization_round_trips(self) -> None:
        source = refusal._history_database(self.root / "unseeded.sqlite3", [self.ORDINARY] * 2)
        exporter = self._service(self.root / "exporter", source)
        with closing(sqlite3.connect(source)) as db:
            db.execute("DELETE FROM history_table_counts")
            db.commit()
        exporter.store = HistoryStore(str(source), initialize=False)
        artifact = exporter.export_bundle_to_file(packaging="zip")
        self.addCleanup(artifact.cleanup)
        with patch.object(HistoryStore, "_synchronize_table_counts", wraps=HistoryStore._synchronize_table_counts) as sync:
            self.target.import_bundle_from_file(artifact.path)
        sync.assert_not_called()
        self.assertEqual(refusal._metric_rows(self.live), self.IMPORTED_ROWS)
        with closing(sqlite3.connect(self.live)) as db:
            self.assertEqual(dict(db.execute("SELECT table_name, row_count FROM history_table_counts")),
                             {"slot_events": 0, "metric_samples": 2, "metric_rollups": 0})

    def test_admin_import_seeds_pre_counter_backup_before_history_starts(self) -> None:
        from admin_service import route_support
        from admin_service.services.maintenance import AdminMaintenanceService

        schema = Path(__file__).parent / "fixtures" / "history_released_schemas" / "v0.21.2.sql"
        source = self.root / "pre-counter.sqlite3"
        with closing(sqlite3.connect(source)) as db:
            db.executescript(schema.read_text(encoding="utf-8"))
            db.execute("INSERT INTO metric_samples (observed_at, system_id, enclosure_key, slot, "
                       "slot_label, metric_name, value_integer) VALUES (?, 'system', 'enclosure', 0, 'slot', 'temp', 30)",
                       (self.ORDINARY,))
            db.commit()
        archive = self.root / "pre-counter.zip"
        _write_bundle(archive, source.read_bytes(), segmented=False)
        with patch.object(route_support, "get_history_settings", return_value=self.target.history_settings):
            self.target.store = route_support.get_history_store.__wrapped__()
        admin = AdminMaintenanceService(self.target, None, clean_backup_targets=())
        with patch.object(HistoryStore, "_initialize_schema", side_effect=AssertionError("admin ran schema startup")):
            admin.import_bundle_from_file(archive)
        with closing(sqlite3.connect(self.live)) as db:
            self.assertTrue(HistoryStore._has_table(db, "history_table_counts"))
            self.assertFalse(HistoryStore._has_table(db, "metric_rollups"))  # startup still owns migrations
            self.assertEqual(dict(db.execute("SELECT table_name, row_count FROM history_table_counts")),
                             {"slot_events": 0, "metric_samples": 1, "metric_rollups": 0})
        self.assertEqual(refusal._metric_rows(self.live), [(self.ORDINARY, 0, 30)])
        real_sync = HistoryStore._synchronize_table_counts
        startup_counts = []

        def track_sync(db):
            counted = real_sync(db)
            startup_counts.append(counted)
            return counted

        with patch.object(HistoryStore, "_synchronize_table_counts", staticmethod(track_sync)):
            HistoryStore(str(self.live), recover_unreadable_database=False)
        self.assertEqual(startup_counts, [[]])

    def test_admin_import_pre_counter_backup_installs_triggers_and_survives_mutations_and_reimport(self) -> None:
        from admin_service import route_support
        from admin_service.services.maintenance import AdminMaintenanceService

        schema = Path(__file__).parent / "fixtures" / "history_released_schemas" / "v0.21.2.sql"
        source = self.root / "pre-counter-triggers.sqlite3"
        with closing(sqlite3.connect(source)) as db:
            db.executescript(schema.read_text(encoding="utf-8"))
            db.execute(
                "INSERT INTO metric_samples (observed_at, system_id, enclosure_key, slot, "
                "slot_label, metric_name, value_integer) VALUES (?, 'system', 'enclosure', 0, 'slot', 'temp', 30)",
                (self.ORDINARY,),
            )
            db.execute(
                "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, "
                "slot_label, event_type, details_json) VALUES (?, 'system', 'enclosure', 0, 'slot', 'change', '{}')",
                (self.ORDINARY,),
            )
            db.commit()
        archive = self.root / "pre-counter-triggers.zip"
        _write_bundle(archive, source.read_bytes(), segmented=False)
        with patch.object(route_support, "get_history_settings", return_value=self.target.history_settings):
            self.target.store = route_support.get_history_store.__wrapped__()
        admin = AdminMaintenanceService(self.target, None, clean_backup_targets=())
        with patch.object(HistoryStore, "_initialize_schema", side_effect=AssertionError("admin ran schema startup")):
            admin.import_bundle_from_file(archive)

        with closing(sqlite3.connect(self.live)) as db:
            triggers = dict(
                db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name").fetchall()
            )
            self.assertEqual(
                set(triggers),
                {
                    "count_slot_events_insert",
                    "count_slot_events_delete",
                    "count_metric_samples_insert",
                    "count_metric_samples_delete",
                },
            )
            self.assertFalse(HistoryStore._has_table(db, "metric_rollups"))
            # Mutate before history startup: triggers must keep history_table_counts exact.
            db.execute("DELETE FROM metric_samples")
            db.execute(
                "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, "
                "slot_label, event_type, details_json) VALUES (?, 'system', 'enclosure', 1, 'slot', 'change', '{}')",
                (self.ORDINARY,),
            )
            db.commit()
            self.assertEqual(
                dict(db.execute("SELECT table_name, row_count FROM history_table_counts")),
                {"slot_events": 2, "metric_samples": 0, "metric_rollups": 0},
            )

        # Re-exporting and re-importing before history startup must not hit ImportCountError.
        reexport = self.target.export_bundle_to_file(packaging="zip")
        self.addCleanup(reexport.cleanup)
        admin.import_bundle_from_file(reexport.path)
        with closing(sqlite3.connect(self.live)) as db:
            self.assertEqual(
                dict(db.execute("SELECT table_name, row_count FROM history_table_counts")),
                {"slot_events": 2, "metric_samples": 0, "metric_rollups": 0},
            )

        # Starting history service finishes schema migration idempotently without recounting,
        # and trigger SQL matches a fresh database byte-for-byte.
        fresh = self.root / "fresh-reference.sqlite3"
        HistoryStore(str(fresh), recover_unreadable_database=False)
        with closing(sqlite3.connect(fresh)) as db:
            expected_triggers = dict(
                db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name").fetchall()
            )
        real_sync = HistoryStore._synchronize_table_counts
        startup_counts = []

        def track_sync(db):
            counted = real_sync(db)
            startup_counts.append(counted)
            return counted

        with patch.object(HistoryStore, "_synchronize_table_counts", staticmethod(track_sync)):
            HistoryStore(str(self.live), recover_unreadable_database=False)
        self.assertEqual(startup_counts, [[]])
        with closing(sqlite3.connect(self.live)) as db:
            self.assertEqual(
                dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name").fetchall()),
                expected_triggers,
            )

    def test_admin_import_unseeded_backup_with_missing_triggers_keeps_counts_exact_on_delete(self) -> None:
        source = refusal._history_database(self.root / "unseeded-no-triggers.sqlite3", [self.ORDINARY] * 2)
        with closing(sqlite3.connect(source)) as db:
            db.execute("DELETE FROM history_table_counts")
            for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
                db.execute(f"DROP TRIGGER {name}")
            db.commit()
        archive = self.root / "unseeded-no-triggers.zip"
        _write_bundle(archive, source.read_bytes(), segmented=False)
        self.target.store = HistoryStore(str(self.live), initialize=False, recover_unreadable_database=False)
        self.target.import_bundle_from_file(archive)

        summary = self.target.store.delete_system_history("synthetic-system")
        self.assertEqual(summary["metric_sample_count"], 2)
        with closing(sqlite3.connect(self.live)) as db:
            self.assertEqual(
                dict(db.execute("SELECT table_name, row_count FROM history_table_counts")),
                {"slot_events": 0, "metric_samples": 0, "metric_rollups": 0},
            )
        reexport = self.target.export_bundle_to_file(packaging="zip")
        self.addCleanup(reexport.cleanup)
        self.target.import_bundle_from_file(reexport.path)

    def test_admin_import_seeded_backup_with_missing_triggers_installs_triggers(self) -> None:
        # A backup exported after an earlier admin restore can already hold
        # accurate history_table_counts rows (so validated_import_counts returns ())
        # while still missing count triggers.
        source = refusal._history_database(self.root / "seeded-no-triggers.sqlite3", [self.ORDINARY])
        with closing(sqlite3.connect(source)) as db:
            for name, in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
                db.execute(f"DROP TRIGGER {name}")
            db.commit()
        archive = self.root / "seeded-no-triggers.zip"
        _write_bundle(archive, source.read_bytes(), segmented=False)
        self.target.store = HistoryStore(str(self.live), initialize=False, recover_unreadable_database=False)
        self.target.import_bundle_from_file(archive)

        summary = self.target.store.delete_system_history("synthetic-system")
        self.assertEqual(summary["metric_sample_count"], 1)
        with closing(sqlite3.connect(self.live)) as db:
            self.assertEqual(
                dict(db.execute("SELECT table_name, row_count FROM history_table_counts")),
                {"slot_events": 0, "metric_samples": 0, "metric_rollups": 0},
            )
        reexport = self.target.export_bundle_to_file(packaging="zip")
        self.addCleanup(reexport.cleanup)
        self.target.import_bundle_from_file(reexport.path)

    def test_initialize_false_open_of_pre_counter_database_does_not_write(self) -> None:
        schema = Path(__file__).parent / "fixtures" / "history_released_schemas" / "v0.21.2.sql"
        legacy = self.root / "readonly-pre-counter.sqlite3"
        with closing(sqlite3.connect(legacy)) as db:
            db.executescript(schema.read_text(encoding="utf-8"))
            db.commit()
        before = legacy.read_bytes()
        os.chmod(legacy, 0o444)
        self.addCleanup(os.chmod, legacy, 0o600)

        store = HistoryStore(str(legacy), initialize=False, recover_unreadable_database=False)
        with store._read_connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM metric_samples").fetchone()[0], 0)
            self.assertFalse(HistoryStore._has_table(db, "history_table_counts"))
            self.assertEqual(
                db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall(),
                [],
            )
        self.assertEqual(legacy.read_bytes(), before)

    def test_import_refuses_large_counter_name_without_loading_it(self) -> None:
        source = refusal._history_database(self.root / "large-name.sqlite3", [self.ORDINARY])
        with closing(sqlite3.connect(source)) as db:
            db.execute("INSERT INTO history_table_counts VALUES (?, 0)", ("x" * 65_536,))
            # Loading the name for the IN comparison would raise SQLITE_TOOBIG.
            # Admission should instead refuse the row without fetching its text.
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4096)
            with self.assertRaisesRegex(store_module.ImportCountError, "row counts do not match"):
                store_module.validated_import_counts(db)

    def test_import_refuses_partial_or_nonstandard_unseeded_counters(self) -> None:
        changes = (
            "DELETE FROM history_table_counts WHERE table_name = 'metric_samples'",
            "DELETE FROM history_table_counts; CREATE INDEX counts_extra ON history_table_counts(row_count)",
            "DELETE FROM history_table_counts; CREATE TRIGGER counts_extra AFTER INSERT ON history_table_counts "
            "BEGIN SELECT 1; END",
        )
        for i, sql in enumerate(changes):
            with self.subTest(i=i):
                source = refusal._history_database(self.root / f"counts-{i}.sqlite3", [self.ORDINARY])
                with closing(sqlite3.connect(source)) as db:
                    db.executescript(sql)
                with self.assertRaisesRegex(ValueError, "row counts do not match"):
                    SystemBackupService._validate_history_member(source)

    def test_import_refuses_a_disagreeing_stored_count(self) -> None:
        member = refusal._history_database(self.root / "member.sqlite3", [self.ORDINARY] * 2)
        with closing(sqlite3.connect(member)) as connection:
            connection.execute("UPDATE history_table_counts SET row_count = 1 WHERE table_name = 'metric_samples'")
            connection.commit()
        bundle = self.root / "counts.zip"
        _write_bundle(bundle, member.read_bytes(), segmented=False)
        with self.assertRaisesRegex(ValueError, "row counts do not match"):
            self.target.import_bundle_from_file(bundle)
        self.assertEqual(refusal._dump(self.live), self.original_dump)

    def test_import_row_budget_stops_before_scanning_the_whole_table(self) -> None:
        member = refusal._history_database(self.root / "member.sqlite3", [self.ORDINARY] * 2048)
        # Count SQLite VM work, not elapsed time. A full scan of the fixture
        # costs more than the entire allowance below, even for a constant column.
        instructions = 0
        selects = []
        real_connect = sqlite3.connect

        def track(*args, **kwargs):
            connection = real_connect(*args, **kwargs)

            def tick():
                nonlocal instructions
                instructions += 10
                return 0

            connection.set_progress_handler(tick, 10)
            connection.set_trace_callback(selects.append)
            return connection

        with (
            patch.object(store_module, "MAX_IMPORT_COUNTED_ROWS", 3, create=True),
            patch.object(sqlite3, "connect", track),
            self.assertRaisesRegex(ValueError, "row budget"),
        ):
            SystemBackupService._validate_history_member(member)
        self.assertLess(instructions, 2000)
        # SQLite's Count opcode can walk a whole b-tree in one VM step.
        # Rule it out too: a small progress count by itself is not proof.
        with closing(real_connect(member)) as connection:
            for query in selects:
                opcodes = [row[1] for row in connection.execute("EXPLAIN " + query)]
                self.assertNotIn("Count", opcodes)

    def test_import_shares_the_row_budget_across_tables(self) -> None:
        member = refusal._history_database(self.root / "member.sqlite3", [self.ORDINARY] * 2)
        with closing(sqlite3.connect(member)) as connection:
            connection.execute(
                "INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, slot_label, "
                "event_type, details_json) VALUES (?, 'system', 'enclosure', 1, 'slot-1', 'change', '{}')",
                (self.ORDINARY,),
            )
            connection.commit()
        bundle = self.root / "budget.zip"
        _write_bundle(bundle, member.read_bytes(), segmented=False)
        with (
            patch.object(store_module, "MAX_IMPORT_COUNTED_ROWS", 2, create=True),
            self.assertRaisesRegex(ValueError, "row budget"),
        ):
            self.target.import_bundle_from_file(bundle)
        self.assertEqual(refusal._dump(self.live), self.original_dump)

    def test_multiply_linked_private_copy_is_refused(self) -> None:
        alias = self.root / "private-copy-alias.sqlite3"

        def add_link(temp_path: Path, descriptor: int) -> None:
            os.link(temp_path, alias)
            self.assertEqual(os.fstat(descriptor).st_nlink, 2)

        with self.assertRaises(ValueError) as refused:
            self._import(add_link)
        self._assert_refused_unchanged(refused.exception)

    def test_private_copy_changed_after_checks_is_refused(self) -> None:
        def rewrite_in_place(temp_path: Path, descriptor: int) -> None:
            self._rewrite_metric_in_place(temp_path, suffix="before-publish")
            self.assertEqual(temp_path.stat().st_size, os.fstat(descriptor).st_size)
            SystemBackupService._validate_history_member(temp_path)

        with self.assertRaises(ValueError) as refused:
            self._import(rewrite_in_place)
        self._assert_refused_unchanged(refused.exception)
        self.assertNotIn(777, [row[2] for row in refusal._metric_rows(self.live)])

    def test_private_copy_changed_during_member_checks_is_refused(self) -> None:
        real_check = SystemBackupService._check_history_structure

        def check_then_change(connection: sqlite3.Connection, **kwargs) -> None:
            real_check(connection, **kwargs)
            database_path = str(connection.execute("PRAGMA database_list").fetchone()[2])
            if database_path.endswith(".restore"):
                connection.execute("UPDATE metric_samples SET value_integer = 777")
                connection.commit()

        with (
            patch.object(SystemBackupService, "_check_history_structure", check_then_change),
            self.assertRaisesRegex(sqlite3.OperationalError, "readonly"),
        ):
            self._import(None)
        self.assertFalse(self.publication_seen)
        self.assertEqual(refusal._dump(self.live), self.original_dump)

    def test_private_copy_changed_before_publish_hash_is_refused(self) -> None:
        # A failed pre-rename comparison must not install even briefly; the
        # post-rename comparison and rollback are separate guards.
        real_hash = HistoryStore._hash_private_publication_descriptor
        real_rename = HistoryStore._rename_at2
        candidate = []
        renamed = []

        def mismatch(descriptor):
            size, digest = real_hash(descriptor)
            if self.publication_seen and not renamed:
                return size, "different digest"
            return size, digest

        def record_rename(source, target, **kwargs):
            if source in candidate and target == self.live:
                renamed.append(target)
            return real_rename(source, target, **kwargs)

        with (
            patch.object(HistoryStore, "_hash_private_publication_descriptor", staticmethod(mismatch)),
            patch.object(HistoryStore, "_rename_at2", staticmethod(record_rename)),
            self.assertRaises(ValueError) as refused,
        ):
            self._import(lambda path, _: candidate.append(path))
        self._assert_refused_unchanged(refused.exception)
        self.assertTrue(candidate)
        self.assertFalse(renamed)

    def test_live_file_rewritten_after_rename_is_rolled_back(self) -> None:
        real_rename = HistoryStore._rename_at2
        changed = False

        def rename_then_change(source_path: Path, target_path: Path, *, flags: int) -> None:
            nonlocal changed
            real_rename(source_path, target_path, flags=flags)
            if target_path == self.live and not changed:
                changed = True
                self._rewrite_metric_in_place(target_path, suffix="after-rename")

        with (
            patch.object(HistoryStore, "_rename_at2", side_effect=rename_then_change),
            self.assertRaises(ValueError) as refused,
        ):
            self._import(None)
        self.assertTrue(changed, "the post-rename rewrite hook did not run")
        self._assert_refused_unchanged(refused.exception)

    def test_live_file_linked_after_rename_is_rolled_back(self) -> None:
        real_rename = HistoryStore._rename_at2
        alias = self.root / "published-copy-alias.sqlite3"
        linked = False

        def rename_then_link(source_path: Path, target_path: Path, *, flags: int) -> None:
            nonlocal linked
            real_rename(source_path, target_path, flags=flags)
            if target_path == self.live and not linked:
                linked = True
                os.link(target_path, alias)

        with (
            patch.object(HistoryStore, "_rename_at2", side_effect=rename_then_link),
            self.assertRaises(ValueError) as refused,
        ):
            self._import(None)
        self.assertTrue(linked, "the post-rename link hook did not run")
        self._assert_refused_unchanged(refused.exception)

    def test_live_path_swapped_during_post_rename_hash_is_refused(self) -> None:
        real_hash = HistoryStore._hash_private_publication_descriptor
        original_copy = self.root / "original-live-copy.sqlite3"
        parked = self.root / "published-copy-parked.sqlite3"
        shutil.copyfile(self.live, original_copy)
        swapped = False

        def hash_then_swap_path(descriptor: int) -> tuple[int, str]:
            nonlocal swapped
            digest = real_hash(descriptor)
            descriptor_path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
            if descriptor_path == self.live and not swapped:
                swapped = True
                os.replace(self.live, parked)
                os.replace(original_copy, self.live)
            return digest

        with (
            patch.object(
                HistoryStore,
                "_hash_private_publication_descriptor",
                staticmethod(hash_then_swap_path),
            ),
            self.assertRaises(ValueError) as refused,
        ):
            self._import(None)
        self.assertTrue(swapped, "the live-path swap hook did not run")
        self.assertEqual(str(refused.exception), VALIDATED_MEMBER_CHANGED_MESSAGE)
        self.assertEqual(refusal._dump(self.live), self.original_dump)
        self.assertEqual(refusal._metric_rows(self.live), self.original_rows)

    def _remove_live_generation(self) -> None:
        # Read-only fixture inspection can leave an empty WAL and its SHM.
        # These tests must reach first publication, not orphan protection.
        self.live.unlink()
        for suffix in ("-wal", "-shm"):
            Path(f"{self.live}{suffix}").unlink(missing_ok=True)

    def test_first_restore_refuses_orphaned_sidecars_without_deleting_them(self) -> None:
        self._remove_live_generation()
        wal = Path(f"{self.live}-wal")
        wal.write_bytes(b"prior generation")
        with self.assertRaisesRegex(ValueError, "sidecars"):
            self._import(None)
        self.assertFalse(self.publication_seen)
        self.assertEqual(wal.read_bytes(), b"prior generation")

    def test_absent_live_file_rewritten_after_rename_is_removed(self) -> None:
        self._remove_live_generation()
        real_rename = HistoryStore._rename_at2
        changed = False

        def rename_then_change(source_path: Path, target_path: Path, *, flags: int) -> None:
            nonlocal changed
            real_rename(source_path, target_path, flags=flags)
            if target_path == self.live and not changed:
                changed = True
                self._rewrite_metric_in_place(target_path, suffix="absent-after-rename")

        with (
            patch.object(HistoryStore, "_rename_at2", side_effect=rename_then_change),
            self.assertRaises(ValueError) as refused,
        ):
            self._import(None)
        self.assertTrue(changed, "the absent-target rewrite hook did not run")
        self._assert_refused_absent(refused.exception)

    def test_absent_live_file_linked_after_rename_is_removed(self) -> None:
        self._remove_live_generation()
        real_rename = HistoryStore._rename_at2
        alias = self.root / "absent-published-copy-alias.sqlite3"
        linked = False

        def rename_then_link(source_path: Path, target_path: Path, *, flags: int) -> None:
            nonlocal linked
            real_rename(source_path, target_path, flags=flags)
            if target_path == self.live and not linked:
                linked = True
                os.link(target_path, alias)

        with (
            patch.object(HistoryStore, "_rename_at2", side_effect=rename_then_link),
            self.assertRaises(ValueError) as refused,
        ):
            self._import(None)
        self.assertTrue(linked, "the absent-target link hook did not run")
        self._assert_refused_absent(refused.exception)

    def test_metadata_change_during_hash_is_refused(self) -> None:
        real_hash = store_module.hash_descriptor
        metadata_changed = False

        def hash_then_touch(descriptor, metadata, *, changed):
            nonlocal metadata_changed
            digest = real_hash(descriptor, metadata, changed=changed)
            private_path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
            if not metadata_changed and private_path.name.endswith(".restore"):
                metadata_changed = True
                current = private_path.stat()
                os.utime(
                    private_path,
                    ns=(current.st_atime_ns, current.st_mtime_ns + 1_000_000_000),
                )
            return digest

        with (
            patch.object(store_module, "hash_descriptor", side_effect=hash_then_touch),
            self.assertRaises(ValueError) as refused,
        ):
            self._import(None)
        self.assertTrue(metadata_changed, "the hash-time metadata hook did not run")
        self._assert_refused_unchanged(refused.exception, publication_seen=None)
