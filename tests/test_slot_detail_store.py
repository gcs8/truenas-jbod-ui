from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.config import PathConfig, Settings, SystemConfig, TrueNASConfig
from app.services.inventory_registry import InventoryRegistry
from app.services.slot_detail_store import SlotDetailCacheEntry, SlotDetailStore


INVALID_UTF8_CACHE_BYTES = (b"\xff", b'{"slot_details": "\xe2\x82')


class SlotDetailStoreBatchConflictTests(unittest.TestCase):
    def test_batch_reloads_under_lock_and_does_not_overwrite_conflicting_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SlotDetailStore(str(Path(directory) / "details.json"))
            first = SlotDetailCacheEntry(system_id="invented-a", slot=0, identifiers=["disk-a"])
            second = first.model_copy(update={"slot": 1})
            store.save_entries([first, second])
            baseline = store.load_all()
            replacement = first.model_copy(update={"identifiers": ["disk-replaced"]})
            other = first.model_copy(update={"system_id": "invented-b"})
            # Real competing write after the batch's read snapshot.
            with ThreadPoolExecutor(max_workers=1) as worker:
                worker.submit(store.save_entries, [replacement, other]).result(timeout=5)
            changed = second.model_copy(update={
                "updated_at": "2030-01-01T00:00:00+00:00", "slot_fields": {"model": "changed-model"},
            })
            with patch.object(store, "load_all", wraps=store.load_all) as load:
                store.save_entries([first, changed], expected_entries=baseline)
                self.assertEqual(load.call_count, 1)
            self.assertEqual(store.get_entry("invented-a", None, 0), replacement)
            self.assertEqual(store.get_entry("invented-a", None, 1), changed)
            self.assertEqual(store.get_entry("invented-b", None, 0), other)

    def test_restamped_row_does_not_fence_a_concurrent_batch(self):
        # #448: a writer that rewrote a slot with only a new updated_at (a
        # snapshot restamping every row because another slot changed) has not
        # changed that slot, so a batch that read it before must still land.
        with tempfile.TemporaryDirectory() as directory:
            store = SlotDetailStore(str(Path(directory) / "details.json"))
            first = SlotDetailCacheEntry(system_id="invented-a", slot=0, identifiers=["disk-a"],
                                         updated_at="2026-01-01T00:00:00+00:00")
            second = first.model_copy(update={"slot": 1})
            store.save_entries([first, second])
            baseline = store.load_all()
            restamped = first.model_copy(update={"updated_at": "2026-01-02T00:00:00+00:00"})
            second_changed = second.model_copy(update={
                "identifiers": ["disk-b"], "updated_at": "2026-01-02T00:00:00+00:00",
            })
            store.save_entries([restamped, second_changed])
            smart = first.model_copy(update={
                "smart_fields": {"temperature": 33}, "smart_updated_at": "2026-01-03T00:00:00+00:00",
                "updated_at": "2026-01-03T00:00:00+00:00",
            })
            store.save_entries([smart], expected_entries=baseline)
            self.assertEqual(store.get_entry("invented-a", None, 0), smart)
            # A real change by the other writer still fences.
            store.save_entries([second], expected_entries=baseline)
            self.assertEqual(store.get_entry("invented-a", None, 1), second_changed)


class SlotDetailStoreSaveTests(unittest.TestCase):
    @staticmethod
    def _entry(**updates) -> SlotDetailCacheEntry:
        fields = dict(
            system_id="system-a", enclosure_id="enc-1", slot=0,
            identifiers=["disk-a"], slot_fields={"model": "model-a"},
            smart_fields={"temperature": 30}, updated_at="2026-01-01T00:00:00+00:00",
        )
        fields.update(updates)
        return SlotDetailCacheEntry.model_validate(fields)

    def test_save_operation_counts_and_exact_persisted_payloads(self) -> None:
        original = self._entry()
        changed = self._entry(smart_fields={"temperature": 31})
        other = self._entry(system_id="system-b")
        cases = [
            ("empty", [], 0, 0),
            ("identical", [self._entry()], 1, 0),
            ("changed", [changed], 1, 1),
            # #448 item 2: the row stamp alone is not a change.
            ("timestamp-only", [self._entry(updated_at="2026-01-01T00:00:01+00:00")], 1, 0),
            ("smart-stamp", [self._entry(smart_updated_at="2026-01-01T00:00:01+00:00")], 1, 1),
            ("smart-stale", [self._entry(smart_stale=True)], 1, 1),
            ("identity-unknown", [self._entry(identity_unknown=True)], 1, 1),
            ("replacement", [self._entry(identifiers=["disk-b"])], 1, 1),
            ("slot-fields", [self._entry(slot_fields={"model": "model-b"})], 1, 1),
            ("duplicate-restored", [changed, self._entry()], 1, 0),
            ("duplicate-changed", [self._entry(), changed], 1, 1),
            ("multi-system", [changed, other], 1, 1),
            ("multi-system-identical", [other, self._entry()], 1, 0),
        ]
        for name, batch, loads, writes in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "slot_detail_cache.json"
                store = SlotDetailStore(str(path))
                store.save_entries([original, other])
                before = path.read_bytes()
                before_stat = path.stat()
                expected = json.loads(before)["slot_details"]
                if writes:
                    for entry in batch:
                        expected[store._slot_key(entry.system_id, entry.enclosure_id, entry.slot)] = entry.model_dump(mode="json")
                with (
                    patch.object(store, "load_all", wraps=store.load_all) as load,
                    patch.object(store, "_write", wraps=store._write) as write,
                    patch.object(Path, "replace", autospec=True, side_effect=Path.replace) as replace,
                ):
                    store.save_entries(batch)
                self.assertEqual((load.call_count, write.call_count, replace.call_count), (loads, writes, writes))
                self.assertEqual(json.loads(path.read_bytes())["slot_details"], expected)
                if not writes:
                    self.assertEqual(path.read_bytes(), before)
                    self.assertEqual(path.stat().st_mtime_ns, before_stat.st_mtime_ns)
                    self.assertEqual(path.stat().st_ino, before_stat.st_ino)
                with patch.object(store, "_write", wraps=store._write) as write:
                    store.save_entries(batch)
                write.assert_not_called()

    def test_timestamp_only_entry_rides_along_with_a_real_change(self) -> None:
        # When another entry in the batch really changed, the file is written
        # and every entry in it carries the stamp the caller gave it.
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json"))
            store.save_entries([self._entry(), self._entry(slot=1)])
            stamp = "2026-02-02T00:00:00+00:00"
            stamped = self._entry(updated_at=stamp)
            changed = self._entry(slot=1, smart_fields={"temperature": 40}, updated_at=stamp)
            store.save_entries([stamped, changed])
            self.assertEqual(store.get_entry("system-a", "enc-1", 0), stamped)
            self.assertEqual(store.get_entry("system-a", "enc-1", 1), changed)

    def test_empty_save_does_not_create_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "slot_detail_cache.json"
            store = SlotDetailStore(str(path))
            with patch.object(store, "load_all", wraps=store.load_all) as load:
                store.save_entries([])
            load.assert_not_called()
            self.assertFalse(path.exists())

    def test_json_type_changes_are_not_python_equality_noops(self) -> None:
        for previous, following in [(True, 1), (1, 1.0)]:
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "slot_detail_cache.json"
                store = SlotDetailStore(str(path))
                store.save_entries([self._entry(smart_fields={"value": previous})])
                with patch.object(store, "_write", wraps=store._write) as write:
                    store.save_entries([self._entry(smart_fields={"value": following})])
                self.assertEqual(write.call_count, 1)
                saved = next(iter(store.load_all().values())).smart_fields["value"]
                self.assertIs(type(saved), type(following))

    def test_concurrent_system_batches_preserve_unrelated_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json"))
            store.save_entries([self._entry(system_id="untouched")])
            ready = threading.Barrier(2)

            def save(system_id):
                ready.wait(timeout=5)
                store.save_entries([self._entry(system_id=system_id)])

            with (
                patch.object(store, "load_all", wraps=store.load_all) as load,
                patch.object(store, "_write", wraps=store._write) as write,
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                futures = [pool.submit(save, system_id) for system_id in ("system-a", "system-b")]
                for future in futures:
                    future.result(timeout=10)
            self.assertEqual((load.call_count, write.call_count), (2, 2))
            self.assertEqual(
                {entry.system_id for entry in store.load_all().values()},
                {"untouched", "system-a", "system-b"},
            )

    def test_full_identity_changes_with_same_slot_key_are_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json"))
            store.save_entries([self._entry(system_id=None, enclosure_id=None)])
            explicit = self._entry(system_id="default_system", enclosure_id="default")
            with patch.object(store, "_write", wraps=store._write) as write:
                store.save_entries([explicit])
            self.assertEqual(write.call_count, 1)
            self.assertEqual(list(store.load_all().values()), [explicit])

    def test_dictionary_order_does_not_change_sorted_json_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json"))
            store.save_entries([self._entry(smart_fields={"a": 1, "b": {"c": 2, "d": 3}})])
            with patch.object(store, "_write", wraps=store._write) as write:
                store.save_entries([self._entry(smart_fields={"b": {"d": 3, "c": 2}, "a": 1})])
            write.assert_not_called()

    def test_merge_load_and_write_stay_under_existing_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json"))
            real_load, real_write = store.load_all, store._write

            def locked_load():
                self.assertTrue(store._lock.locked())
                return real_load()

            def locked_write(entries):
                self.assertTrue(store._lock.locked())
                return real_write(entries)

            with (
                patch.object(store, "load_all", side_effect=locked_load),
                patch.object(store, "_write", side_effect=locked_write) as write,
            ):
                store.save_entries([self._entry()])
                store.save_entries([self._entry(system_id="system-b")])
                store.save_entries([self._entry()])
            self.assertEqual(write.call_count, 2)
            self.assertEqual(len(store.load_all()), 2)


class SlotDetailStoreMappingFieldTests(unittest.TestCase):
    """#909: a cache written before the fix must not keep a cleared note on disk."""

    LEGACY = {
        "system_id": "system-a", "enclosure_id": "enc-1", "slot": 0,
        "identifiers": ["disk-a"], "identity_unknown": True,
        "slot_fields": {
            "model": "model-a",
            "notes": "temporary operator note",
            "mapping_source": "manual",
            "operator_context": {"notes": ["ownership note"]},
        },
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    def _legacy_file(self, temp_dir: str) -> Path:
        path = Path(temp_dir) / "slot_detail_cache.json"
        path.write_text(json.dumps({"version": 1, "slot_details": {"system-a:enc-1:0": self.LEGACY}}), encoding="utf-8")
        return path

    def test_loading_drops_mapping_owned_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            entry = SlotDetailStore(str(self._legacy_file(temp_dir))).get_entry("system-a", "enc-1", 0)
        assert entry is not None
        self.assertEqual(entry.slot_fields, {"model": "model-a"})

    def test_an_unchanged_identity_unknown_entry_is_still_scrubbed_on_disk(self) -> None:
        # The identity-unknown branch can hand back the stored entry unchanged.
        # Saving it must still rewrite a file that holds the old keys.
        with tempfile.TemporaryDirectory() as temp_dir:
            path = self._legacy_file(temp_dir)
            store = SlotDetailStore(str(path))
            stored = store.get_entry("system-a", "enc-1", 0)
            assert stored is not None
            store.save_entries([stored])
            text = path.read_text(encoding="utf-8")
        self.assertNotIn("temporary operator note", text)
        self.assertNotIn("ownership note", text)
        self.assertIn("model-a", text)

    def test_registry_start_scrubs_entries_that_are_never_rebuilt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = self._legacy_file(temp_dir)
            removed = SlotDetailStore(str(path)).prune_unknown_systems({"system-a"})
            text = path.read_text(encoding="utf-8")
            reloaded = SlotDetailStore(str(path)).load_all()
        self.assertEqual(removed, 0)
        self.assertNotIn("temporary operator note", text)
        self.assertEqual(len(reloaded), 1)
        # A clean file is not rewritten again.
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json"))
            store.save_entries([SlotDetailCacheEntry.model_validate({**self.LEGACY, "slot_fields": {"model": "m"}})])
            with patch.object(store, "_write", wraps=store._write) as write:
                store.prune_unknown_systems({"system-a"})
            write.assert_not_called()


class SlotDetailStorePruneTests(unittest.TestCase):
    @staticmethod
    def _entry(system_id: str, slot: int) -> SlotDetailCacheEntry:
        return SlotDetailCacheEntry(
            system_id=system_id,
            enclosure_id="enc-1",
            slot=slot,
            identifiers=[f"disk-{slot}"],
            slot_fields={"model": f"model-{slot}"},
        )

    def test_prune_unknown_systems_removes_only_unknown_rows_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "slot_detail_cache.json"
            store = SlotDetailStore(str(path))
            store.save_entries(
                [
                    self._entry("old-id", 0),
                    self._entry("old-id", 1),
                    self._entry("new-id", 0),
                ]
            )

            removed = store.prune_unknown_systems({"new-id"})

            self.assertEqual(removed, 2)
            remaining = SlotDetailStore(str(path)).load_all()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(next(iter(remaining.values())).system_id, "new-id")

    def test_prune_unknown_systems_does_not_rewrite_when_every_owner_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json"))
            store.save_entries([self._entry("new-id", 0)])

            with patch.object(store, "_write", wraps=store._write) as write:
                removed = store.prune_unknown_systems({"new-id"})

            self.assertEqual(removed, 0)
            write.assert_not_called()

    def test_prune_unknown_systems_preserves_malformed_cache_bytes(self) -> None:
        malformed_payloads = [
            json.dumps(payload).encode("utf-8") for payload in (
                [],
                {"slot_details": []},
                {"slot_details": {"bad": {"system_id": "new-id", "slot": "not-an-integer"}}},
            )
        ] + list(INVALID_UTF8_CACHE_BYTES)
        for payload in malformed_payloads:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "slot_detail_cache.json"
                original = payload
                path.write_bytes(original)
                store = SlotDetailStore(str(path))

                removed = store.prune_unknown_systems({"new-id"})

                self.assertEqual(removed, 0)
                self.assertEqual(path.read_bytes(), original)
                entry = self._entry("new-id", 3)
                store.save_entries([entry])
                self.assertEqual(list(SlotDetailStore(str(path)).load_all().values()), [entry])

    def test_load_all_rejects_malformed_container_shapes_without_raising(self) -> None:
        malformed_payloads = [
            json.dumps(payload).encode("utf-8") for payload in (
                None,
                [],
                {"slot_details": []},
                {"slot_details": "not-a-mapping"},
            )
        ] + list(INVALID_UTF8_CACHE_BYTES)
        for payload in malformed_payloads:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "slot_detail_cache.json"
                path.write_bytes(payload)

                self.assertEqual(SlotDetailStore(str(path)).load_all(), {})

    def test_load_all_drops_only_invalid_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "slot_detail_cache.json"
            path.write_text(
                json.dumps(
                    {
                        "slot_details": {
                            "system-a:enc-1:0": self._entry("system-a", 0).model_dump(mode="json"),
                            "system-a:enc-1:1": {"system_id": "system-a", "slot": "not-an-integer"},
                            "system-a:enc-1:2": self._entry("system-a", 2).model_dump(mode="json"),
                        }
                    }
                ),
                encoding="utf-8",
            )

            loaded = SlotDetailStore(str(path)).load_all()

            self.assertEqual(list(loaded), ["system-a:enc-1:0", "system-a:enc-1:2"])
            self.assertEqual([entry.slot for entry in loaded.values()], [0, 2])

    def test_save_entries_self_heals_malformed_content(self) -> None:
        malformed_payloads = [
            json.dumps(payload).encode("utf-8") for payload in (
                [],
                {"slot_details": []},
                {"slot_details": {"bad": {"system_id": "system-a", "slot": "bad"}}},
            )
        ] + list(INVALID_UTF8_CACHE_BYTES)
        for payload in malformed_payloads:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "slot_detail_cache.json"
                path.write_bytes(payload)
                store = SlotDetailStore(str(path))

                store.save_entries([self._entry("system-a", 3)])

                loaded = SlotDetailStore(str(path)).load_all()
                self.assertEqual(list(loaded), ["system-a:enc-1:3"])
                self.assertEqual(loaded["system-a:enc-1:3"].slot, 3)

    def test_registry_prunes_unknown_system_rows_and_logs_the_count(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            slot_detail_path = root / "slot_detail_cache.json"
            store = SlotDetailStore(str(slot_detail_path))
            store.save_entries(
                [
                    self._entry("old-id", 0),
                    self._entry("old-id", 1),
                    self._entry("new-id", 0),
                ]
            )
            settings = Settings(
                systems=[SystemConfig(id="new-id", truenas=TrueNASConfig(platform="core"))],
                default_system_id="new-id",
                paths=PathConfig(
                    mapping_file=str(root / "slot_mappings.json"),
                    sas_fabric_alias_file=str(root / "sas_fabric_aliases.json"),
                    log_file=str(root / "app.log"),
                    profile_file=str(root / "profiles.yaml"),
                    slot_detail_cache_file=str(slot_detail_path),
                ),
            )

            with self.assertLogs("app.services.inventory_registry", level="INFO") as captured:
                registry = InventoryRegistry(settings)

            self.assertIsNotNone(registry)
            remaining = SlotDetailStore(str(slot_detail_path)).load_all()
            self.assertEqual([entry.system_id for entry in remaining.values()], ["new-id"])
            self.assertEqual(len(captured.records), 1)
            self.assertIn("Pruned 2 stale slot-detail cache rows", captured.records[0].getMessage())


class SlotDetailStoreCacheAndCompactJsonTests(unittest.TestCase):
    @staticmethod
    def _entry(slot: int = 0, **updates) -> SlotDetailCacheEntry:
        fields = dict(
            system_id="system-a",
            enclosure_id="enc-1",
            slot=slot,
            identifiers=[f"disk-{slot}"],
            slot_fields={"model": f"model-{slot}", "serial": f"SN-{slot:04d}"},
            smart_fields={"available": True, "temperature": 31 + slot, "power_on_hours": 1000 + slot},
            smart_updated_at="2026-01-01T00:00:00+00:00",
            collection_binding="synthetic-binding",
            updated_at="2026-01-01T00:00:00+00:00",
        )
        fields.update(updates)
        return SlotDetailCacheEntry.model_validate(fields)

    def test_stat_cache_hits_avoid_reparsing_and_revalidating_unchanged_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "slot_detail_cache.json"
            store = SlotDetailStore(str(path))
            entries = [self._entry(slot=index) for index in range(12)]
            store.save_entries(entries)

            # Writing populated the stat cache, so subsequent reads hit memory
            # without reopening/parsing the file or re-running Pydantic validation.
            with (
                patch("app.services.slot_detail_store.json.load", wraps=json.load) as json_load,
                patch.object(
                    SlotDetailCacheEntry,
                    "model_validate",
                    wraps=SlotDetailCacheEntry.model_validate,
                ) as validate,
            ):
                first = store.load_all()
                second = store.load_all()

            self.assertEqual(len(first), 12)
            self.assertEqual(first, second)
            self.assertEqual(json_load.call_count, 0)
            self.assertEqual(validate.call_count, 0)

            # A fresh store parses once, then serves subsequent reads from cache.
            cold_store = SlotDetailStore(str(path))
            with (
                patch("app.services.slot_detail_store.json.load", wraps=json.load) as json_load,
                patch.object(
                    SlotDetailCacheEntry,
                    "model_validate",
                    wraps=SlotDetailCacheEntry.model_validate,
                ) as validate,
            ):
                loaded_once = cold_store.load_all()
                loaded_twice = cold_store.load_all()

            self.assertEqual(len(loaded_once), 12)
            self.assertEqual(loaded_once, loaded_twice)
            self.assertEqual(json_load.call_count, 1)
            self.assertEqual(validate.call_count, 12)

            # Batch flush with expected_entries avoids re-dumping unchanged slots.
            baseline = cold_store.load_all()
            updated = self._entry(slot=0, smart_fields={"available": True, "temperature": 42})
            with patch.object(SlotDetailStore, "_dump_entry", wraps=SlotDetailStore._dump_entry) as dump:
                cold_store.save_entries([updated], expected_entries=baseline)
            # First write after cold load dumps each cached slot at most once plus
            # the changed slot's defensive baseline copy and replacement entry.
            self.assertLessEqual(dump.call_count, 14)

            baseline2 = cold_store.load_all()
            updated2 = self._entry(slot=0, smart_fields={"available": True, "temperature": 43})
            with patch.object(SlotDetailStore, "_dump_entry", wraps=SlotDetailStore._dump_entry) as dump2:
                cold_store.save_entries([updated2], expected_entries=baseline2)
            # Subsequent 1-slot update with expected_entries dumps only the 1 slot's
            # defensive baseline copy and updated entry, never the 11 unchanged slots.
            self.assertEqual(dump2.call_count, 2)

            updated3 = self._entry(slot=0, smart_fields={"available": True, "temperature": 44})
            with patch.object(SlotDetailStore, "_dump_entry", wraps=SlotDetailStore._dump_entry) as dump3:
                cold_store.save_entries([updated3])
            self.assertEqual(dump3.call_count, 1)

    def test_stat_cache_invalidates_on_external_edit_inode_change_mtime_change_and_removal(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "slot_detail_cache.json"
            store = SlotDetailStore(str(path))
            initial = self._entry(slot=0, smart_fields={"available": True, "temperature": 30})
            store.save_entries([initial])
            self.assertEqual(store.load_all()["system-a:enc-1:0"].smart_fields["temperature"], 30)

            # 1. External edit with different content and size.
            external_payload = {
                "version": 1,
                "updated_at": "2026-01-02T00:00:00+00:00",
                "slot_details": {
                    "system-a:enc-1:0": self._entry(
                        slot=0,
                        smart_fields={"available": True, "temperature": 35, "note": "external-edit"},
                    ).model_dump(mode="json")
                },
            }
            path.write_text(json.dumps(external_payload), encoding="utf-8")
            self.assertEqual(store.load_all()["system-a:enc-1:0"].smart_fields["temperature"], 35)

            # 2. Atomic replace (new inode, same byte length).
            replacement_payload = {
                "version": 1,
                "updated_at": "2026-01-02T00:00:00+00:00",
                "slot_details": {
                    "system-a:enc-1:0": self._entry(
                        slot=0,
                        smart_fields={"available": True, "temperature": 39, "note": "external-edit"},
                    ).model_dump(mode="json")
                },
            }
            staging = Path(temp_dir) / "replacement.json"
            staging.write_text(json.dumps(replacement_payload), encoding="utf-8")
            self.assertEqual(staging.stat().st_size, path.stat().st_size)
            staging.replace(path)
            self.assertEqual(store.load_all()["system-a:enc-1:0"].smart_fields["temperature"], 39)

            # 3. mtime_ns change triggers a re-read from disk.
            before_stat = path.stat()
            os.utime(path, ns=(before_stat.st_atime_ns, before_stat.st_mtime_ns + 1_000_000))
            with patch("app.services.slot_detail_store.json.load", wraps=json.load) as json_load:
                reloaded = store.load_all()
            self.assertEqual(json_load.call_count, 1)
            self.assertEqual(reloaded["system-a:enc-1:0"].smart_fields["temperature"], 39)

            # 4. External file removal clears the cached view.
            path.unlink()
            self.assertEqual(store.load_all(), {})

    def test_compact_json_serialization_preserves_schema_permissions_and_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "slot_detail_cache.json"
            entries = [self._entry(slot=index) for index in range(10)]
            legacy_payload = {
                "version": 1,
                "updated_at": "2026-01-01T00:00:00+00:00",
                "slot_details": {
                    f"system-a:enc-1:{entry.slot}": entry.model_dump(mode="json")
                    for entry in entries
                },
            }
            pretty_text = json.dumps(legacy_payload, indent=2, sort_keys=True)
            path.write_text(pretty_text, encoding="utf-8")
            if os.name != "nt":
                os.chmod(path, 0o640)

            store = SlotDetailStore(str(path))
            # Reads legacy indented format identically.
            loaded_legacy = store.load_all()
            self.assertEqual(len(loaded_legacy), 10)

            # Rewriting produces compact deterministic JSON and preserves mode + schema.
            updated = self._entry(slot=0, smart_fields={"available": True, "temperature": 44})
            store.save_entries([updated])
            raw_text = path.read_text(encoding="utf-8")
            self.assertNotIn("\n", raw_text)
            self.assertLess(len(raw_text), len(pretty_text))
            parsed = json.loads(raw_text)
            self.assertEqual(parsed["version"], 1)
            self.assertIn("updated_at", parsed)
            self.assertEqual(len(parsed["slot_details"]), 10)
            self.assertEqual(raw_text, json.dumps(parsed, sort_keys=True, separators=(",", ":")))
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

            reloaded = SlotDetailStore(str(path)).load_all()
            self.assertEqual(reloaded["system-a:enc-1:0"], updated)
            self.assertEqual(len(reloaded), 10)

    def test_mutating_loaded_or_saved_entries_does_not_corrupt_cache_or_skip_saves(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "slot_detail_cache.json"
            initial = self._entry(
                slot=0,
                slot_fields={
                    "model": "model-0",
                    "serial": "SN-0000",
                    "smart_device_names": ["da0"],
                },
            )
            store = SlotDetailStore(str(path))
            store.save_entries([initial])

            # Mutating the object passed to save_entries after saving must not
            # corrupt the in-memory cache or skip a subsequent save of it.
            initial.slot_fields["model"] = "post-save-mutation"
            initial.slot_fields["smart_device_names"].append("da99")
            cached_after_save_mutation = store.load_all()["system-a:enc-1:0"]
            self.assertEqual(cached_after_save_mutation.slot_fields["model"], "model-0")
            self.assertEqual(cached_after_save_mutation.slot_fields["smart_device_names"], ["da0"])

            # Mutating a cold-miss load_all() result must not corrupt the cache.
            cold_store = SlotDetailStore(str(path))
            cold_entry = cold_store.load_all()["system-a:enc-1:0"]
            cold_entry.slot_fields["model"] = "cold-mutated"
            cold_entry.slot_fields["smart_device_names"].append("da1")
            cold_entry.identifiers.append("extra-id")
            cold_entry.smart_fields["temperature"] = 77

            warm_entry = cold_store.load_all()["system-a:enc-1:0"]
            self.assertEqual(warm_entry.slot_fields["model"], "model-0")
            self.assertEqual(warm_entry.slot_fields["smart_device_names"], ["da0"])
            self.assertEqual(warm_entry.identifiers, ["disk-0"])
            self.assertEqual(warm_entry.smart_fields["temperature"], 31)

            # Mutating a warm-hit load_all() / get_entry() result must neither
            # corrupt subsequent reads nor cause save_entries() to skip writing.
            warm_entry.slot_fields["model"] = "warm-mutated"
            warm_entry.slot_fields["smart_device_names"].append("da2")
            warm_entry.smart_fields["temperature"] = 55
            again = cold_store.load_all()["system-a:enc-1:0"]
            self.assertEqual(again.slot_fields["model"], "model-0")
            self.assertEqual(again.slot_fields["smart_device_names"], ["da0"])
            self.assertEqual(again.smart_fields["temperature"], 31)

            with patch.object(cold_store, "_write", wraps=cold_store._write) as write:
                cold_store.save_entries([warm_entry])
            self.assertEqual(write.call_count, 1)

            persisted = SlotDetailStore(str(path)).load_all()["system-a:enc-1:0"]
            self.assertEqual(persisted.slot_fields["model"], "warm-mutated")
            self.assertEqual(persisted.slot_fields["smart_device_names"], ["da0", "da2"])
            self.assertEqual(persisted.smart_fields["temperature"], 55)

            # A second mutation of the saved object must also persist, not be skipped.
            warm_entry.smart_fields["temperature"] = 66
            with patch.object(cold_store, "_write", wraps=cold_store._write) as write_again:
                cold_store.save_entries([warm_entry])
            self.assertEqual(write_again.call_count, 1)
            self.assertEqual(
                SlotDetailStore(str(path)).load_all()["system-a:enc-1:0"].smart_fields["temperature"],
                66,
            )

    def test_stat_cache_invalidates_on_same_size_restored_mtime_in_place_edit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "slot_detail_cache.json"
            store = SlotDetailStore(str(path))
            store.save_entries([self._entry(slot=0, smart_fields={"available": True, "temperature": 31})])
            self.assertEqual(store.load_all()["system-a:enc-1:0"].smart_fields["temperature"], 31)

            before_bytes = path.read_bytes()
            before_stat = path.stat()
            edited_bytes = before_bytes.replace(b'"temperature":31', b'"temperature":88', 1)
            self.assertEqual(len(edited_bytes), len(before_bytes))
            self.assertNotEqual(edited_bytes, before_bytes)

            def overwrite_and_restore_mtime() -> os.stat_result:
                with path.open("r+b") as handle:
                    handle.write(edited_bytes)
                    handle.flush()
                os.utime(path, ns=(before_stat.st_atime_ns, before_stat.st_mtime_ns))
                return path.stat()

            if os.name == "posix":
                # Wait briefly if needed so coarse filesystem ticks advance st_ctime_ns.
                after_stat = overwrite_and_restore_mtime()
                deadline = time.monotonic() + 0.25
                while after_stat.st_ctime_ns == before_stat.st_ctime_ns and time.monotonic() < deadline:
                    time.sleep(0.005)
                    after_stat = overwrite_and_restore_mtime()
                self.assertEqual(
                    (after_stat.st_dev, after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns),
                    (before_stat.st_dev, before_stat.st_ino, before_stat.st_size, before_stat.st_mtime_ns),
                )
                self.assertNotEqual(after_stat.st_ctime_ns, before_stat.st_ctime_ns)
                with patch("app.services.slot_detail_store.json.load", wraps=json.load) as json_load:
                    reloaded = store.load_all()
                self.assertEqual(json_load.call_count, 1)
                self.assertEqual(reloaded["system-a:enc-1:0"].smart_fields["temperature"], 88)
            else:
                after_stat = overwrite_and_restore_mtime()
                bumped_stat = SimpleNamespace(
                    st_mode=after_stat.st_mode,
                    st_dev=before_stat.st_dev,
                    st_ino=before_stat.st_ino,
                    st_size=before_stat.st_size,
                    st_mtime_ns=before_stat.st_mtime_ns,
                    st_ctime_ns=before_stat.st_ctime_ns + 1,
                )
                with (
                    patch("app.services.slot_detail_store.os.stat", return_value=bumped_stat),
                    patch("app.services.slot_detail_store.json.load", wraps=json.load) as json_load,
                ):
                    reloaded = store.load_all()
                self.assertEqual(json_load.call_count, 1)
                self.assertEqual(reloaded["system-a:enc-1:0"].smart_fields["temperature"], 88)


if __name__ == "__main__":
    unittest.main()
