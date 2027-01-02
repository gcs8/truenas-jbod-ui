from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from history_service import segment_reader
from history_service.segment_reader import MAX_HISTORY_QUERY_LIMIT, SegmentedHistoryReader
from history_service.store import SCHEMA, HistoryStore


@contextmanager
def freeze_operation_bounds_now(now: datetime):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.replace(tzinfo=None) if tz is None else now.astimezone(tz)

    with patch("history_service.operation_bounds.datetime", FrozenDateTime):
        yield


def _populate_history_source(
    path: Path,
    *,
    first_id: int,
    events: tuple[str, ...] = (),
    samples: tuple[tuple[str, str], ...] = (),
    rollups: tuple[tuple[str, str], ...] = (),
    legacy_unindexed: bool = False,
) -> None:
    """Write synthetic rows; ``legacy_unindexed`` drops the chronological indexes
    that immutable segments sealed before #875 do not have."""
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(SCHEMA)
        connection.executemany(
            """INSERT INTO slot_events (
                id, observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json
            ) VALUES (?, ?, 'system-1', 'enclosure-1', 1, 'slot-1', 'state', '{}')""",
            [(first_id + offset, observed_at) for offset, observed_at in enumerate(events)],
        )
        connection.executemany(
            """INSERT INTO metric_samples (
                id, observed_at, system_id, enclosure_key, slot, slot_label,
                metric_name, value_integer, disk_identity_key
            ) VALUES (?, ?, 'system-1', 'enclosure-1', 1, 'slot-1', ?, ?, 'disk-a')""",
            [
                (first_id + offset, observed_at, metric_name, first_id + offset)
                for offset, (observed_at, metric_name) in enumerate(samples)
            ],
        )
        connection.executemany(
            """INSERT INTO metric_rollups (
                bucket_start, bucket_seconds, system_id, enclosure_key, slot, slot_label,
                metric_name, sample_count, value_sum, value_min, value_max, last_value,
                last_observed_at, disk_identity_key
            ) VALUES (?, 3600, 'system-1', 'enclosure-1', 1, 'slot-1', ?, 1, 7, 7, 7, 7, ?, 'disk-a')""",
            [(bucket_start, metric_name, bucket_start) for bucket_start, metric_name in rollups],
        )
        if legacy_unindexed:
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE '%chronological'"
            ).fetchall():
                connection.execute(f"DROP INDEX {name}")


def _write_covering_catalog(catalog_path: Path, segment_paths: list[Path]) -> None:
    from history_service.segment_sealer import HISTORY_TABLE_TIMESTAMPS

    entries = []
    for path in segment_paths:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
            timestamps = [
                datetime.fromisoformat(row[0])
                for table_name, column in HISTORY_TABLE_TIMESTAMPS.items()
                for row in connection.execute(f"SELECT {column} FROM {table_name}")
            ]
        entries.append({
            "segment_id": path.stem,
            "file_name": path.name,
            "size_bytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "coverage_start": min(timestamps).isoformat() if timestamps else None,
            "coverage_end": max(timestamps).isoformat() if timestamps else None,
        })
    catalog_path.write_text(json.dumps({
        "catalog_version": 1, "generation_id": "generation-0001", "complete": True, "segments": entries,
    }), encoding="utf-8")


class HistoryReadConsistencyTests(unittest.TestCase):
    def test_earlier_home_combines_only_proven_bucket_parts_before_overlap(self) -> None:
        from history_service.domain import SlotStateRecord, build_disk_identity_key

        serial, lun = "SANITIZED-SPLIT", "5" + "a" * 15
        key = build_disk_identity_key(serial, "GPTID", "gptid/a")
        for both_sealed in (False, True):
            with self.subTest(both_sealed=both_sealed), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                hot, first, second = root / "hot.db", root / "first.sqlite3", root / "second.sqlite3"
                store = HistoryStore(str(hot))
                store.upsert_slot_state(SlotStateRecord.from_snapshot_slot({"selected_system_id": "new"}, {
                    "slot": 0, "present": True, "serial": serial, "logical_unit_id": lun,
                    "gptid": "part-b", "persistent_id_label": "PARTUUID",
                }), "2026-04-01T00:00:00+00:00")
                store.build_chronological_index("idx_slot_events_disk_home")
                with closing(sqlite3.connect(hot)) as db, db:
                    db.execute("""INSERT INTO slot_events(observed_at,system_id,enclosure_key,slot,slot_label,event_type,
                        details_json,serial,disk_identity_key,logical_unit_id) VALUES ('2026-01-01T00:00:00+00:00',
                        'old','',1,'1','change','{}',?,?,?)""", (serial, key, lun))
                for path, minute, value in ((first if both_sealed else hot, 10, 35), (second, 55, 31)):
                    if path != hot:
                        HistoryStore(str(path))
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute("PRAGMA journal_mode=DELETE")
                        for name, seconds, day in (("temperature_c", 3600, 2), ("bytes_read", 86400, 3),
                                                   ("power_on_hours", 3600, 4)):
                            drive = None if name == "power_on_hours" and minute == 55 else lun
                            stamp = f"2026-01-{day:02d}T00:"
                            db.execute("""INSERT INTO metric_rollups(bucket_start,bucket_seconds,system_id,enclosure_key,
                                slot,slot_label,metric_name,sample_count,value_sum,value_min,value_max,last_value,
                                last_observed_at,serial,disk_identity_key,logical_unit_id)
                                VALUES (?,?,'old','',1,'1',?,2,?,?,?,?,?,?,?,?)""",
                                (stamp + "00:00+00:00", seconds, name, 2 * value, value, value, value,
                                 stamp + f"{minute}:00+00:00", serial, key, drive))
                catalog = root / "catalog.json"
                _write_covering_catalog(catalog, [first, second] if both_sealed else [second])
                reader = HistoryStore(str(hot), segment_catalog_path=catalog)
                result = reader.get_slot_history_bundle("new", None, 0, metric_limits={
                    "temperature_c": 1, "bytes_read": 1, "power_on_hours": 1,
                })
                temp, counter, partial = [result["metrics"][m][0] for m in ("temperature_c", "bytes_read", "power_on_hours")]
                self.assertEqual((temp["value"], temp["sample_count"], temp["value_min"], temp["value_max"]), (33, 4, 31, 35))
                self.assertEqual((counter["value"], counter["sample_count"], counter["observed_at"]),
                                 (31, 4, "2026-01-03T00:55:00+00:00"))
                self.assertEqual((partial["value"], partial["sample_count"]), (35, 2))
                self.assertFalse(any(k.startswith("_") for k in temp))

    def test_retained_events_find_two_summary_only_homes_and_veto_a_twin(self) -> None:
        from history_service.domain import SlotStateRecord, build_disk_identity_key

        serial, lun = "SANITIZED-LATER", "5" + "a" * 15
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        for days in (100, 300):
            with self.subTest(days=days), tempfile.TemporaryDirectory() as directory:
                hot, part = Path(directory) / "hot.db", Path(directory) / "old.sqlite3"
                store = HistoryStore(str(hot))
                disk = SlotStateRecord.from_snapshot_slot({"selected_system_id": "new"}, {
                    "slot": 0, "present": True, "serial": serial, "logical_unit_id": lun,
                    "gptid": "part-c", "persistent_id_label": "PARTUUID",
                })
                store.upsert_slot_state(disk, now.isoformat())
                HistoryStore(str(part))
                with closing(sqlite3.connect(hot)) as db, closing(sqlite3.connect(part)) as old, db, old:
                    old.execute("PRAGMA journal_mode=DELETE")
                    for slot in (1, 2):
                        stamp = (now - timedelta(days=days + slot)).isoformat()
                        key = build_disk_identity_key(serial, "GPTID", f"gptid/{slot}")
                        db.execute("""INSERT INTO slot_events(observed_at,system_id,enclosure_key,slot,slot_label,event_type,
                            details_json,serial,disk_identity_key,logical_unit_id) VALUES (?,'old','',?,?,'change','{}',?,?,?)""",
                            (stamp, slot, str(slot), serial, key, "naa." + lun))
                        old.execute("""INSERT INTO metric_rollups(bucket_start,bucket_seconds,system_id,enclosure_key,
                            slot,slot_label,metric_name,sample_count,value_sum,value_min,value_max,last_value,
                            last_observed_at,serial,disk_identity_key,logical_unit_id)
                            VALUES (?,86400,'old','',?,?,'temperature_c',2,64,30,34,34,?,?,?,?)""",
                            (stamp, slot, str(slot), stamp, serial, key, lun))
                catalog = Path(directory) / "catalog.json"
                _write_covering_catalog(catalog, [part])
                digest = hashlib.sha256(part.read_bytes()).digest()
                reader = HistoryStore(str(hot), segment_catalog_path=catalog)

                def read():
                    return reader.get_slot_history_bundle("new", None, 0, metric_limits={"temperature_c": 8})

                before = read()  # No index yet: the previous answer, no migration on read.
                self.assertFalse(before["metrics"]["temperature_c"])
                store.build_chronological_index("idx_slot_events_disk_home")
                found = read()
                self.assertEqual([r["slot"] for r in found["metrics"]["temperature_c"]], [1, 2])
                self.assertEqual(found["disk_history"]["prior_home_count"], 2)
                with closing(sqlite3.connect(hot)) as db, db:
                    db.execute("UPDATE slot_events SET logical_unit_id=NULL WHERE slot=2")
                self.assertEqual([r["slot"] for r in read()["metrics"]["temperature_c"]], [1])
                with closing(sqlite3.connect(hot)) as db, db:
                    db.execute("UPDATE slot_events SET logical_unit_id=? WHERE slot=2", ("5" + "b" * 15,))
                self.assertEqual(read(), before)
                with closing(sqlite3.connect(hot)) as db, db:
                    db.execute("UPDATE slot_events SET disk_identity_key=NULL WHERE slot=2")
                self.assertEqual(read(), before)  # A keyless event must still veto.
                self.assertEqual(hashlib.sha256(part.read_bytes()).digest(), digest)

    def test_other_keys_extend_but_never_replace_the_bay_bundle(self) -> None:
        from history_service.domain import MetricSample, SlotStateRecord, build_disk_identity_key

        serial, lun, twin = "SANITIZED-MOVE", "5" + "a" * 15, "5" + "b" * 15
        for segmented in (False, True):
            with self.subTest(segmented=segmented), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                hot, sealed = root / "hot.db", root / "old.sqlite3"
                store = HistoryStore(str(hot))
                current = SlotStateRecord.from_snapshot_slot({"selected_system_id": "new"}, {
                    "slot": 0, "present": True, "serial": serial, "logical_unit_id": "naa." + lun,
                    "gptid": "part", "persistent_id_label": "PARTUUID",
                })
                store.upsert_slot_state(current, "2026-01-10T00:00:00+00:00")

                def point(day, system, label, value, drive=lun):
                    return MetricSample(
                        f"2026-01-{day:02d}T00:00:00+00:00", system, None, "", None, None, 0, "07",
                        "temperature_c", day, None, None, serial, None, None,
                        gptid=value, persistent_id_label=label, logical_unit_id=drive,
                    )

                def summary(path, day, system, key, value, seconds=3600):
                    with closing(sqlite3.connect(path)) as db, db:
                        stamp = f"2026-01-{day:02d}T00:00:00+00:00"
                        db.execute("""INSERT INTO metric_rollups(bucket_start,bucket_seconds,system_id,enclosure_key,
                            slot,slot_label,metric_name,sample_count,value_sum,value_min,value_max,last_value,
                            last_observed_at,serial,disk_identity_key,logical_unit_id)
                            VALUES(?,?,?,'',0,'07','temperature_c',2,?,?,?,?,?,?,?,?)""",
                            (stamp, seconds, system, 2 * value, value, value, value, stamp, serial, key, lun))

                store.insert_metric_samples([point(10, "new", "PARTUUID", "part")])
                summary(hot, 3, "new", current.disk_identity_key, 30)
                summary(hot, 1, "new", current.disk_identity_key, 10, 86400)
                old_key = build_disk_identity_key(serial, "GPTID", "gptid/part")
                if segmented:
                    HistoryStore(str(sealed))
                old = sealed if segmented else hot
                summary(old, 2, "old", old_key, 20, 86400)
                summary(old, 3, "old", old_key, 99)  # Overlaps the existing summary.
                summary(old, 4, "old", old_key, 40)
                summary(old, 4, "old", old_key, 98, 86400)
                summary(old, 10, "old", old_key, 97)  # Overlaps a raw point.
                summary(old, 5, "old", "other-key", 96)
                if segmented:
                    with closing(sqlite3.connect(sealed)) as db:
                        db.execute("PRAGMA journal_mode=DELETE")
                    catalog = root / "catalog.json"
                    _write_covering_catalog(catalog, [sealed])
                    store = HistoryStore(str(hot), segment_catalog_path=catalog)

                def bundle(limit=12, since=None):
                    return store.get_slot_history_bundle("new", None, 0, metric_limits={"temperature_c": limit}, since=since)

                def values(payload):
                    return [p["value"] for p in payload["metrics"]["temperature_c"]]

                baseline = bundle()
                single = bundle(1)
                self.assertEqual(values(baseline), [10, 30, 10])
                self.assertNotIn("unverified", baseline["disk_history"])
                self.assertNotIn("sampled", baseline["disk_history"])
                store.insert_metric_samples([point(8, "old", "GPTID", "gptid/part", "0x" + lun)])
                added = bundle()
                self.assertEqual(values(added), [10, 8, 40, 30, 20, 10])
                self.assertEqual(added["sample_counts"], {"temperature_c": 6})
                self.assertEqual(added["disk_history"]["prior_home_count"], 1)
                self.assertEqual([h["system_id"] for h in added["disk_history"]["homes"]], ["new", "old"])
                self.assertEqual(bundle(1), single)  # No note for a point outside the limit.
                self.assertEqual(values(bundle(2)), [10, 8])
                self.assertEqual(values(bundle(since="2026-01-04T00:00:00+00:00")), [10, 8, 40])
                with patch("history_service.disk_history.DRIVE_SECONDS", 0):
                    self.assertEqual(bundle(), baseline)
                with patch("history_service.disk_history.MAX_DRIVE_KEYS", 1):
                    self.assertEqual(bundle(), baseline)
                # The addition is optional: neither a damaged old file nor many lookups at once may cost the usual answer.
                with patch("history_service.disk_history._keys", side_effect=sqlite3.DatabaseError("malformed")):
                    self.assertEqual(bundle(), baseline)
                with patch("history_service.disk_history._LOOKUPS", threading.Semaphore(0)):
                    self.assertEqual(bundle(), baseline)
                self.assertEqual(bundle(), added)
                # Contradictory evidence outside the window vetoes the addition.
                with closing(sqlite3.connect(hot)) as db, db:
                    db.execute("""INSERT INTO slot_events(observed_at,system_id,enclosure_key,slot,slot_label,event_type,
                               details_json,serial,logical_unit_id) VALUES ('2025-01-01T00:00:00+00:00', 'other', '', 1,
                               '1', 'identity', '{}', ?, ?)""", (serial, twin))
                self.assertEqual(bundle(), baseline)
                with closing(sqlite3.connect(hot)) as db, db:
                    db.execute("DELETE FROM slot_events WHERE system_id='other'")
                self.assertEqual(bundle(), added)
                # A cloned partition on a different drive vetoes even the old summaries.
                store.insert_metric_samples([point(6, "old", "GPTID", "gptid/part", twin)])
                self.assertEqual(bundle(), baseline)

    def test_followed_counter_rollups_use_bucket_and_interval_identity(self) -> None:
        point = {
            "id": None, "observed_at": "2025-01-02T00:30:00+00:00",
            "metric_name": "bytes_read", "system_id": "system-1",
            "enclosure_key": "enclosure-1", "slot": 1, "value": 100,
            "disk_identity_key": "disk-a", "sample_count": 2,
        }
        points = [
            {**point, "bucket_start": bucket, "rollup_seconds": interval}
            for bucket, interval in (
                ("2025-01-02T00:00:00+00:00", 3600),
                ("2025-01-02T00:00:00+00:00", 86400),
                ("2025-01-01T00:00:00+00:00", 86400),
            )
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hot.sqlite3"
            store = HistoryStore(str(path), recover_unreadable_database=False)
            for reader in (store, SegmentedHistoryReader(hot_path=path)):
                with (
                    self.subTest(reader=type(reader).__name__),
                    patch.object(reader, "list_disk_metric_samples", return_value=[points[0]]),
                    patch.object(reader, "list_metric_samples", return_value=points),
                ):
                    followed = reader.list_followed_metric_samples(
                        "system-1", "enclosure-1", 1, "disk-a", limit=10,
                    )
                    self.assertEqual(len(followed), 3)

    def test_sealed_indexes_and_legacy_unindexed_read_compatibility(self) -> None:
        from history_service.segment_sealer import seal_history_segment

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.sqlite3"
            hot = root / "hot.sqlite3"
            HistoryStore(str(source), recover_unreadable_database=False)
            HistoryStore(str(hot), recover_unreadable_database=False)
            with closing(sqlite3.connect(source)) as connection, connection:
                connection.execute("""INSERT INTO slot_events (
                    observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json
                ) VALUES ('2025-01-01T23:30:00-12:00', 'system-1', 'enclosure-1', 1, 'slot-1', 'state', '{}')""")
                connection.execute("""INSERT INTO metric_samples (
                    observed_at, system_id, enclosure_key, slot, slot_label,
                    metric_name, value_integer, disk_identity_key
                ) VALUES ('2025-01-01T23:30:00-12:00', 'system-1', 'enclosure-1', 1, 'slot-1', 'temperature', 30, 'disk-a')""")
            result = seal_history_segment(
                source=source, output_directory=root / "segments",
                segment_id="segment-0001", cutoff="2025-01-03T00:00:00+00:00", key_id="synthetic-key",
            )
            segment = Path(result["path"])
            with closing(sqlite3.connect(segment)) as connection, connection:
                indexes = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='index' AND name LIKE '%chronological'")]
                self.assertEqual(len(indexes), 5)
                # A synthetic old immutable source lacks all new indexes.
                for index in indexes:
                    connection.execute(f"DROP INDEX {index}")
            before = segment.read_bytes()
            reader = SegmentedHistoryReader(hot_path=hot, segment_paths=[segment])
            samples = reader.list_metric_samples("system-1", "enclosure-1", 1, limit=1,
                                                 since="2025-01-02T11:00:00+00:00")
            events = reader.list_slot_events("system-1", "enclosure-1", 1, limit=1,
                                             since="2025-01-02T11:00:00+00:00")
            self.assertEqual(samples[0]["value"], 30)
            self.assertEqual(events[0]["id"], 1)
            self.assertEqual(segment.read_bytes(), before)

    def test_indexed_sources_bound_chronological_tiny_limit_work(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory) / name for name in ("hot.sqlite3", "segment-0001.sqlite3")]
            for path in paths:
                HistoryStore(str(path), recover_unreadable_database=False)
                with closing(sqlite3.connect(path)) as connection, connection:
                    # Constant local-time prefixes include mixed offsets. Absolute
                    # ordering must find the newest instant, not the largest text.
                    connection.executemany("""INSERT INTO metric_samples (
                        observed_at, system_id, enclosure_key, slot, slot_label,
                        metric_name, value_integer, disk_identity_key
                    ) VALUES (?, 'system-1', 'enclosure-1', 1, 'slot-1', 'temperature', ?, 'disk-a')""",
                        [("2025-01-01T23:30:00-12:00" if i % 2 else "2025-01-02T10:00:00+00:00", i)
                         for i in range(20_000)])
                    connection.execute("""INSERT INTO slot_events (
                        observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json
                    ) SELECT observed_at, system_id, enclosure_key, slot, slot_label, 'state', '{}'
                      FROM metric_samples""")
            reader = SegmentedHistoryReader(hot_path=paths[0], segment_paths=paths[1:])
            original_query = reader._query_connection
            counts = []
            plans = []

            @contextmanager
            def counted_query(path, hot_connection=None):
                query_context = (original_query(path) if hot_connection is None else
                                 original_query(path, hot_connection))
                with query_context as connection:
                    work = 0

                    def progress():
                        nonlocal work
                        work += 100
                        return 0

                    connection.set_progress_handler(progress, 100)
                    yield connection
                    counts.append(work)
                    connection.set_progress_handler(None, 0)
                    for table, extra in (("slot_events", ""), ("metric_samples", "AND metric_name='temperature'")):
                        plans.extend(row[3] for row in connection.execute(f"""EXPLAIN QUERY PLAN
                            SELECT * FROM {table}
                            WHERE system_id='system-1' AND enclosure_key='enclosure-1' AND slot=1 {extra}
                              AND julianday(observed_at) >= julianday('2025-01-02T11:00:00+00:00')
                            ORDER BY julianday(observed_at) DESC, id DESC LIMIT 1"""))

            with patch.object(reader, "_query_connection", side_effect=counted_query):
                for since in (None, "2025-01-02T11:00:00+00:00", "2025-01-03T00:00:00+00:00"):
                    for query in (
                        lambda: reader.list_slot_events("system-1", "enclosure-1", 1, limit=1, since=since),
                        lambda: reader.list_raw_metric_samples("system-1", "enclosure-1", 1, limit=1, since=since),
                        lambda: reader.list_raw_metric_samples("system-1", "enclosure-1", 1, metric_name="temperature", limit=1, since=since),
                        lambda: reader.list_disk_metric_samples("disk-a", metric_name="temperature", limit=1, since=since),
                        lambda: reader.list_disk_metric_samples("disk-a", limit=1, since=since),
                    ):
                        counts.clear()
                        rows = query()
                        self.assertEqual(len(rows), 0 if since == "2025-01-03T00:00:00+00:00" else 1)
                        if rows:
                            self.assertEqual(rows[0]["observed_at"], "2025-01-01T23:30:00-12:00")
                        self.assertLess(sum(counts), 2_000, f"SQLite VM work {counts}, since={since}")
            self.assertFalse(any("TEMP B-TREE" in plan for plan in plans), plans)

    def test_newer_hot_rows_skip_older_unindexed_segments_for_tiny_limits(self) -> None:
        # Segments sealed before the chronological indexes keep their bytes, so
        # each one read costs a full temporary sort (#864). When the hot source
        # already holds `limit` rows newer than a segment's whole coverage, that
        # segment cannot change the answer and must not be opened or scanned.
        minus_twelve = timezone(timedelta(hours=-12))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hot = root / "hot.sqlite3"
            segments = [root / f"segment-{day:04d}.sqlite3" for day in (1, 2)]
            for day, path in enumerate(segments, start=1):
                start = datetime(2025, 1, day, 10, tzinfo=timezone.utc)
                # Mixed offsets: the -12:00 text sorts earlier but is the later instant.
                stamps = [
                    (start + timedelta(seconds=index)).astimezone(
                        minus_twelve if index % 2 else timezone.utc
                    ).isoformat()
                    for index in range(20_000)
                ]
                _populate_history_source(
                    path, first_id=(day - 1) * 20_000 + 1, events=tuple(stamps),
                    samples=tuple((stamp, "temperature") for stamp in stamps),
                    rollups=tuple((stamp, "read_errors") for stamp in stamps),
                    legacy_unindexed=True,
                )
            hot_stamps = ("2025-01-03T10:00:00+00:00", "2025-01-02T23:30:00-12:00", "2025-01-03T10:00:00+00:00")
            _populate_history_source(
                hot, first_id=40_001, events=hot_stamps,
                samples=tuple((stamp, "temperature") for stamp in hot_stamps),
                rollups=(("2025-01-03T09:00:00+00:00", "read_errors"),
                         ("2025-01-02T23:00:00-12:00", "read_errors")),
            )
            catalog = root / "catalog.json"
            _write_covering_catalog(catalog, segments)
            before = [path.read_bytes() for path in segments]
            reader = SegmentedHistoryReader.from_catalog(hot_path=hot, catalog_path=catalog)
            original_query = reader._query_connection
            work: list[int] = []
            opened: list[Path] = []

            @contextmanager
            def counted_query(path, hot_connection=None):
                opened.append(path)
                with original_query(path, hot_connection) as connection:
                    count = 0

                    def progress():
                        nonlocal count
                        count += 100
                        return 0

                    connection.set_progress_handler(progress, 100)
                    try:
                        yield connection
                    finally:
                        connection.set_progress_handler(None, 0)
                        work.append(count)

            queries = {
                "events": (lambda limit: reader.list_slot_events("system-1", "enclosure-1", 1, limit=limit),
                           [40_002, 40_003, 40_001]),
                "raw": (lambda limit: reader.list_raw_metric_samples(
                    "system-1", "enclosure-1", 1, metric_name="temperature", limit=limit,
                ), [40_002, 40_003, 40_001]),
                "disk": (lambda limit: reader.list_disk_metric_samples("disk-a", limit=limit),
                         [40_002, 40_003, 40_001]),
                "followed": (lambda limit: reader.list_followed_metric_samples(
                    "system-1", "enclosure-1", 1, "disk-a", metric_name="temperature", limit=limit,
                ), [40_002, 40_003, 40_001]),
                "rollups": (lambda limit: reader.list_metric_samples(
                    "system-1", "enclosure-1", 1, metric_name="read_errors", limit=limit,
                ), ["2025-01-02T23:00:00-12:00", "2025-01-03T09:00:00+00:00"]),
            }
            with patch.object(reader, "_query_connection", side_effect=counted_query):
                for name, (query, expected) in queries.items():
                    for limit in range(1, len(expected) + 1):
                        with self.subTest(query=name, limit=limit):
                            work.clear()
                            opened.clear()
                            rows = query(limit)
                            self.assertEqual(
                                [row["id"] if name != "rollups" else row["bucket_start"] for row in rows],
                                expected[:limit],
                            )
                            self.assertLess(sum(work), 5_000, f"SQLite VM work {work}")
                            if name != "rollups":
                                # The rollup path first finds no raw rows anywhere, which
                                # the legacy scope index answers cheaply in each segment.
                                self.assertEqual(set(opened), {hot.absolute()})
                # One more row than the hot holds still needs the newest segment.
                work.clear()
                opened.clear()
                rows = reader.list_slot_events("system-1", "enclosure-1", 1, limit=4)
            self.assertEqual(rows[3]["observed_at"], "2025-01-02T03:33:19-12:00")
            self.assertEqual(set(opened), {hot.absolute(), segments[1].absolute()})
            self.assertEqual([path.read_bytes() for path in segments], before)

    def test_pruned_limited_reads_match_reading_every_selected_segment(self) -> None:
        # The oracle disables coverage pruning, which restores the previous
        # read-every-source order. Ties at one instant across sources, mixed
        # offsets, split rollup fragments and a segment without coverage must
        # all produce identical results. segment-0003 ends exactly at the hot
        # row 101 instant with a higher id; segment-0006 holds only a second
        # fragment of the hot 2025-01-05 bucket, so its coverage ends on it.
        sources = {
            "hot": dict(first_id=100, events=("2025-01-05T00:00:00+00:00", "2025-01-04T12:00:00+00:00"),
                        rollups=("2025-01-04T00:00:00+00:00", "2025-01-05T00:00:00+00:00")),
            "segment-0001": dict(first_id=1, events=("2025-01-01T00:00:00+00:00", "2025-01-01T06:00:00+00:00"),
                                 rollups=("2025-01-01T00:00:00+00:00", "2024-12-31T00:00:00+00:00")),
            "segment-0002": dict(first_id=10, events=("2025-01-02T00:00:00+00:00", "2025-01-01T23:30:00-12:00"),
                                 rollups=("2025-01-02T00:00:00+00:00",)),
            "segment-0003": dict(first_id=200, events=("2025-01-04T00:00:00-12:00", "2025-01-03T00:00:00+00:00"),
                                 rollups=("2025-01-04T00:00:00+00:00", "2025-01-03T00:00:00+00:00")),
            "segment-0004": dict(first_id=30, events=("2025-01-04T23:30:00-12:00",),
                                 rollups=("2025-01-04T13:00:00-12:00",)),
            "segment-0005": dict(first_id=40, events=(), rollups=()),
            "segment-0006": dict(first_id=50, events=(), rollups=("2025-01-05T00:00:00+00:00",)),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, source in sources.items():
                _populate_history_source(
                    root / f"{name}.sqlite3", first_id=source["first_id"], events=source["events"],
                    samples=tuple((stamp, "temperature") for stamp in source["events"]),
                    rollups=tuple((stamp, "read_errors") for stamp in source["rollups"]),
                    legacy_unindexed=name != "hot",
                )
            with closing(sqlite3.connect(root / "hot.sqlite3")) as connection, connection:
                connection.execute("""INSERT INTO slot_state_current (
                    system_id, enclosure_key, slot, slot_label, present,
                    identify_active, last_seen_at, disk_identity_key
                ) VALUES ('system-1', 'enclosure-1', 1, 'slot-1', 1, 0,
                          '2025-01-05T00:00:00+00:00', 'disk-a')""")
            catalog = root / "catalog.json"
            _write_covering_catalog(catalog, [root / f"segment-000{day}.sqlite3" for day in range(1, 7)])
            reader = SegmentedHistoryReader.from_catalog(hot_path=root / "hot.sqlite3", catalog_path=catalog)
            original_query = reader._query_connection
            opened = {"pruned": 0, "oracle": 0}
            mode = "pruned"

            def counted_query(path, hot_connection=None):
                opened[mode] += 1
                return original_query(path, hot_connection)

            def read_all(limit: int, since: str | None) -> dict[str, Any]:
                return {
                    "events": reader.list_slot_events("system-1", "enclosure-1", 1, limit=limit, since=since),
                    "raw": reader.list_raw_metric_samples(
                        "system-1", "enclosure-1", 1, metric_name="temperature", limit=limit, since=since,
                    ),
                    "metrics": reader.list_metric_samples(
                        "system-1", "enclosure-1", 1, metric_name="temperature", limit=limit, since=since,
                    ),
                    "disk": reader.list_disk_metric_samples(
                        "disk-a", metric_name="temperature", limit=limit, since=since,
                    ),
                    "rollups": reader.list_metric_samples(
                        "system-1", "enclosure-1", 1, metric_name="read_errors", limit=limit, since=since,
                    ),
                    "disk_rollups": reader.list_disk_metric_samples(
                        "disk-a", metric_name="read_errors", limit=limit, since=since,
                    ),
                    "bundle": reader.get_slot_history_bundle(
                        "system-1", "enclosure-1", 1, event_limit=limit,
                        metric_limits={"temperature": limit, "read_errors": limit}, since=since,
                    ),
                }

            with patch.object(reader, "_query_connection", side_effect=counted_query):
                for since in (None, "2025-01-02T00:00:00+00:00", "2025-01-04T12:00:00+00:00"):
                    for limit in range(1, 12):
                        with self.subTest(since=since, limit=limit):
                            mode = "pruned"
                            pruned = read_all(limit, since)
                            mode = "oracle"
                            with patch.object(reader, "_segment_coverage_ends", return_value={}):
                                oracle = read_all(limit, since)
                            self.assertEqual(pruned, oracle)
                mode = "pruned"
                newest = reader.list_slot_events("system-1", "enclosure-1", 1, limit=1)
            # The -12:00 text looks older than the hot rows but is the newest instant.
            self.assertEqual([row["id"] for row in newest], [30])
            self.assertLess(opened["pruned"], opened["oracle"])
            tie = reader.list_slot_events("system-1", "enclosure-1", 1, limit=3)
            self.assertEqual([row["id"] for row in tie], [30, 100, 200])
            merged = reader.list_metric_samples("system-1", "enclosure-1", 1, metric_name="read_errors", limit=2)
            self.assertEqual([row["sample_count"] for row in merged], [1, 2])

    def test_bundle_pins_hot_snapshot_across_committed_replacement(self) -> None:
        for segmented in (False, True):
            with self.subTest(segmented=segmented), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "hot.sqlite3"
                SegmentedHistoryReaderCliTests._create_database(
                    path, [(1, "2025-01-01T00:00:00+00:00")],
                    [(1, "2025-01-01T00:00:00+00:00", 10)],
                )
                original_connect = sqlite3.connect
                with closing(original_connect(path)) as writer, writer:
                    writer.execute("PRAGMA journal_mode=WAL")
                    writer.execute("UPDATE metric_samples SET disk_identity_key='disk-a'")
                    writer.execute("""INSERT INTO slot_state_current (
                        system_id, enclosure_key, slot, slot_label, present,
                        identify_active, last_seen_at, serial, disk_identity_key
                    ) VALUES ('system-1', 'enclosure-1', 1, 'slot-1', 1, 0,
                              '2025-01-01T00:00:00+00:00', 'SANITIZED-A', 'disk-a')""")
                reader = (SegmentedHistoryReader(hot_path=path) if segmented else
                          HistoryStore(str(path), recover_unreadable_database=False))
                replaced = False

                def replace():
                    nonlocal replaced
                    if replaced:
                        return
                    replaced = True
                    with closing(original_connect(path)) as writer, writer:
                        writer.execute("UPDATE slot_state_current SET serial='SANITIZED-B', disk_identity_key='disk-b'")
                        writer.execute("""INSERT INTO metric_samples (
                            observed_at, system_id, enclosure_key, slot, slot_label,
                            metric_name, value_integer, disk_identity_key
                        ) VALUES ('2025-01-02T00:00:00+00:00', 'system-1',
                                  'enclosure-1', 1, 'slot-1', 'temperature', 90, 'disk-b')""")
                        writer.execute("""INSERT INTO slot_events (
                            observed_at, system_id, enclosure_key, slot, slot_label,
                            event_type, details_json
                        ) VALUES ('2025-01-02T00:00:00+00:00', 'system-1',
                                  'enclosure-1', 1, 'slot-1', 'replacement', '{}')""")

                class ReplacingCursor(sqlite3.Cursor):
                    def fetchone(self):
                        row = super().fetchone()
                        replace()
                        return row

                class ReplacingConnection(sqlite3.Connection):
                    def execute(self, sql, parameters=()):
                        if sql.lstrip().startswith("SELECT") and "FROM slot_state_current" in sql:
                            return self.cursor(factory=ReplacingCursor).execute(sql, parameters)
                        return super().execute(sql, parameters)

                def connect(database, *args, **kwargs):
                    kwargs["factory"] = ReplacingConnection
                    return original_connect(database, *args, **kwargs)

                with patch.object(sqlite3, "connect", side_effect=connect):
                    bundle = reader.get_slot_history_bundle(
                        "system-1", "enclosure-1", 1,
                        event_limit=10, metric_limits={"temperature": 10},
                    )
                self.assertTrue(replaced)
                self.assertEqual(bundle["disk_history"]["serial"], "SANITIZED-A")
                self.assertEqual(bundle["latest_values"]["temperature"], 10)
                self.assertEqual([row["id"] for row in bundle["events"]], [1])
                self.assertEqual(bundle["disk_history"]["current_home"]["sample_count"], 1)
                fresh = reader.get_slot_history_bundle(
                    "system-1", "enclosure-1", 1, metric_limits={"temperature": 10},
                )
                self.assertEqual(fresh["disk_history"]["serial"], "SANITIZED-B")
                self.assertEqual(fresh["latest_values"]["temperature"], 90)

    def test_followed_rollups_retain_equal_value_replacement_identities(self) -> None:
        for segmented in (False, True):
            with self.subTest(segmented=segmented), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "hot.sqlite3"
                SegmentedHistoryReaderCliTests._create_database(path, [])
                for disk in ("disk-a", "disk-b"):
                    SegmentedHistoryReaderCliTests._insert_rollup(
                        path, bucket_start="2025-01-01T00:00:00+00:00",
                        value_sum=60, disk_identity_key=disk,
                    )
                with closing(sqlite3.connect(path)) as connection, connection:
                    connection.execute("UPDATE metric_rollups SET sample_count=3, value_sum=90 WHERE disk_identity_key='disk-b'")
                    connection.execute("""INSERT INTO slot_state_current (
                        system_id, enclosure_key, slot, slot_label, present,
                        identify_active, last_seen_at, disk_identity_key
                    ) VALUES ('system-1', 'enclosure-1', 1, 'slot-1', 1, 0,
                              '2025-01-01T00:00:00+00:00', 'disk-b')""")
                reader = (SegmentedHistoryReader(hot_path=path) if segmented else
                          HistoryStore(str(path), recover_unreadable_database=False))
                followed = reader.list_followed_metric_samples(
                    "system-1", "enclosure-1", 1, "disk-b", metric_name="temperature", limit=10,
                )
                self.assertEqual(len(followed), 2)
                self.assertEqual({row["disk_identity_key"]: row["sample_count"] for row in followed},
                                 {"disk-a": 2, "disk-b": 3})
                bundle = reader.get_slot_history_bundle(
                    "system-1", "enclosure-1", 1, metric_limits={"temperature": 10},
                )
                self.assertEqual(bundle["sample_counts"], {"temperature": 2})


class SegmentedHistoryReaderCliTests(unittest.TestCase):
    def test_reader_orders_and_filters_mixed_offsets_by_absolute_time(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(
                hot_path,
                [(2, "2025-01-02T10:00:00+00:00")],
                [(2, "2025-01-02T10:00:00+00:00", 20)],
            )
            self._create_database(
                segment_path,
                [(1, "2025-01-01T23:30:00-12:00")],
                [(1, "2025-01-01T23:30:00-12:00", 10)],
            )
            reader = SegmentedHistoryReader(
                hot_path=hot_path,
                segment_paths=[segment_path],
            )

            events = reader.list_slot_events("system-1", "enclosure-1", 1, limit=10)
            samples = reader.list_metric_samples(
                "system-1",
                "enclosure-1",
                1,
                metric_name="temperature",
                limit=10,
            )
            ranged = reader.list_metric_samples(
                "system-1",
                "enclosure-1",
                1,
                metric_name="temperature",
                limit=10,
                since="2025-01-02T11:00:00+00:00",
            )

            self.assertEqual([event["id"] for event in events], [1, 2])
            self.assertEqual([sample["id"] for sample in samples], [1, 2])
            self.assertEqual([sample["id"] for sample in ranged], [1])

    def test_disk_home_enumeration_is_capped(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [], [])
            self._create_database(segment_path, [], [])
            with sqlite3.connect(hot_path) as connection:
                connection.execute(
                    """
                    INSERT INTO slot_state_current (
                        system_id, enclosure_key, slot, slot_label,
                        present, identify_active, last_seen_at, disk_identity_key
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "system-current",
                        "enclosure-current",
                        1,
                        "slot-1",
                        1,
                        0,
                        "2025-02-01T00:00:00+00:00",
                        "disk-many-homes",
                    ),
                )
            with sqlite3.connect(segment_path) as connection:
                connection.executemany(
                    """
                    INSERT INTO metric_samples (
                        id, observed_at, system_id, enclosure_key, slot, slot_label,
                        metric_name, value_integer, disk_identity_key
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            index,
                            f"2025-01-{(index % 28) + 1:02d}T00:00:00+00:00",
                            f"system-{index}",
                            f"enclosure-{index}",
                            index,
                            f"slot-{index}",
                            "temperature",
                            30,
                            "disk-many-homes",
                        )
                        for index in range(1, MAX_HISTORY_QUERY_LIMIT + 2)
                    ],
                )
            reader = SegmentedHistoryReader(
                hot_path=hot_path,
                segment_paths=[segment_path],
            )

            homes = reader.list_disk_metric_homes(
                "disk-many-homes",
                limit=MAX_HISTORY_QUERY_LIMIT,
            )
            bundle = reader.get_slot_history_bundle(
                "system-current",
                "enclosure-current",
                1,
                event_limit=1,
                metric_limits={"temperature": 1},
            )

            self.assertEqual(len(homes), MAX_HISTORY_QUERY_LIMIT)
            self.assertEqual(
                len(bundle["disk_history"]["homes"]),
                MAX_HISTORY_QUERY_LIMIT,
            )

    def test_history_store_routes_reads_through_a_configured_segment_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(
                hot_path,
                [(2, "2025-01-02T00:00:00+00:00")],
                [(2, "2025-01-02T00:00:00+00:00", 32)],
            )
            self._create_database(
                segment_path,
                [(1, "2025-01-01T00:00:00+00:00")],
                [(1, "2025-01-01T00:00:00+00:00", 31)],
            )
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": [
                            {
                                "segment_id": "segment-0001",
                                "file_name": segment_path.name,
                                "size_bytes": segment_path.stat().st_size,
                                "sha256": hashlib.sha256(segment_path.read_bytes()).hexdigest(),
                                "coverage_start": "2025-01-01T00:00:00+00:00",
                                "coverage_end": "2025-01-01T00:00:00+00:00",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            store = HistoryStore(
                str(hot_path),
                recover_unreadable_database=False,
                segment_catalog_path=catalog_path,
            )

            self.assertEqual(
                [event["id"] for event in store.list_slot_events("system-1", "enclosure-1", 1)],
                [2, 1],
            )
            self.assertEqual(
                [
                    sample["id"]
                    for sample in store.list_metric_samples(
                        "system-1",
                        "enclosure-1",
                        1,
                        metric_name="temperature",
                    )
                ],
                [2, 1],
            )
            self.assertEqual(store.counts()["event_count"], 2)
            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                self.assertEqual(
                    [
                        sample["id"]
                        for sample in store.list_scope_history(
                            "system-1",
                            "enclosure-1",
                            slots=[1],
                            event_limit=10,
                            metric_limits={"temperature": 10},
                            since="2025-01-01T00:00:00+00:00",
                        )[1]["metrics"]["temperature"]
                    ],
                    [2, 1],
                )
            store._segment_reader_cache = None
            store._segment_reader_identity = None
            with patch.object(
                SegmentedHistoryReader,
                "from_catalog",
                wraps=SegmentedHistoryReader.from_catalog,
            ) as catalog_loader:
                store.list_slot_events("system-1", "enclosure-1", 1)
                store.counts()
            self.assertEqual(catalog_loader.call_count, 1)
            with self.assertRaisesRegex(ValueError, "segmented"):
                store.create_backup(root / "backups")
            with self.assertRaisesRegex(ValueError, "segmented"):
                store.delete_system_history("system-1")

    def test_reader_aggregates_counts_scopes_and_system_summaries_across_segments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(
                hot_path,
                [(2, "2025-01-02T00:00:00+00:00")],
                [(2, "2025-01-02T00:00:00+00:00", 32)],
            )
            self._create_database(
                segment_path,
                [(1, "2025-01-01T00:00:00+00:00")],
                [(1, "2025-01-01T00:00:00+00:00", 31)],
            )
            with sqlite3.connect(hot_path) as connection:
                connection.execute("UPDATE slot_events SET system_id = 'system-new'")
                connection.execute("UPDATE metric_samples SET system_id = 'system-new'")
                connection.execute(
                    """
                    INSERT INTO slot_state_current (
                        system_id, system_label, enclosure_key, enclosure_id,
                        enclosure_label, slot, slot_label, present,
                        identify_active, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "system-new",
                        "System New",
                        "enclosure-1",
                        "enclosure-1",
                        "Enclosure 1",
                        1,
                        "slot-1",
                        1,
                        0,
                        "2025-01-02T00:00:00+00:00",
                    ),
                )
            with sqlite3.connect(segment_path) as connection:
                connection.execute("UPDATE slot_events SET system_id = 'system-old', system_label = 'System Old'")
                connection.execute("UPDATE metric_samples SET system_id = 'system-old', system_label = 'System Old'")

            reader = SegmentedHistoryReader(hot_path=hot_path, segment_paths=[segment_path])
            counts = reader.counts()
            scopes = reader.list_scopes()
            summaries = reader.list_history_system_summaries()
            database_size_bytes = reader.database_size_bytes()

            self.assertEqual(
                counts,
                {
                    "tracked_slots": 1,
                    "event_count": 2,
                    "metric_sample_count": 2,
                    "metric_rollup_count": 0,
                },
            )
            self.assertEqual(
                database_size_bytes,
                hot_path.stat().st_size + segment_path.stat().st_size,
            )
            self.assertEqual(len(scopes), 1)
            self.assertEqual(scopes[0]["system_id"], "system-new")
            self.assertEqual(scopes[0]["event_count"], 1)
            self.assertEqual(
                {
                    summary["system_id"]: (
                        summary["tracked_slots"],
                        summary["event_count"],
                        summary["metric_sample_count"],
                    )
                    for summary in summaries
                },
                {
                    "system-new": (1, 1, 1),
                    "system-old": (0, 1, 1),
                },
            )

    def test_reader_batches_scope_history_across_hot_and_sealed_slots(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(
                hot_path,
                [(3, "2025-01-03T00:00:00+00:00"), (4, "2025-01-04T00:00:00+00:00")],
                [(3, "2025-01-03T00:00:00+00:00", 33), (4, "2025-01-04T00:00:00+00:00", 44)],
            )
            self._create_database(
                segment_path,
                [(1, "2025-01-01T00:00:00+00:00"), (2, "2025-01-02T00:00:00+00:00")],
                [(1, "2025-01-01T00:00:00+00:00", 31), (2, "2025-01-02T00:00:00+00:00", 42)],
            )
            for path in (hot_path, segment_path):
                with sqlite3.connect(path) as connection:
                    connection.execute("UPDATE slot_events SET slot = 2, slot_label = 'slot-2' WHERE id IN (2, 4)")
                    connection.execute("UPDATE metric_samples SET slot = 2, slot_label = 'slot-2' WHERE id IN (2, 4)")

            reader = SegmentedHistoryReader(
                hot_path=hot_path,
                segment_paths=[segment_path],
            )
            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                with patch.object(
                    reader,
                    "_query_connection",
                    wraps=reader._query_connection,
                ) as query_connection:
                    histories = reader.list_scope_history(
                        "system-1",
                        "enclosure-1",
                        slots=[1, 2],
                        event_limit=10,
                        metric_limits={"temperature": 10},
                        since="2025-01-01T00:00:00+00:00",
                    )

            self.assertEqual([event["id"] for event in histories[1]["events"]], [3, 1])
            self.assertEqual([event["id"] for event in histories[2]["events"]], [4, 2])
            self.assertEqual(
                [sample["id"] for sample in histories[1]["metrics"]["temperature"]],
                [3, 1],
            )
            self.assertEqual(
                [sample["id"] for sample in histories[2]["metrics"]["temperature"]],
                [4, 2],
            )
            self.assertEqual(histories[1]["sample_counts"], {"temperature": 2})
            self.assertEqual(histories[2]["latest_values"], {"temperature": 44})
            self.assertEqual(query_connection.call_count, 2)

    def test_segmented_scope_history_excludes_events_before_since(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            now = datetime.now(timezone.utc)
            recent = (now - timedelta(hours=1)).isoformat()
            old = (now - timedelta(hours=25)).isoformat()
            self._create_database(hot_path, [(2, recent)], [])
            self._create_database(segment_path, [(1, old)], [])
            reader = SegmentedHistoryReader(
                hot_path=hot_path,
                segment_paths=[segment_path],
            )

            histories = reader.list_scope_history(
                "system-1",
                "enclosure-1",
                slots=[1],
                event_limit=2,
                metric_limits={"temperature": 1},
                since=(now - timedelta(hours=24)).isoformat(),
            )

            self.assertEqual([event["id"] for event in histories[1]["events"]], [2])

    def test_scope_history_stops_opening_older_segments_when_all_quotas_fill(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            now = datetime.now(timezone.utc)
            paths = [root / "hot.sqlite3", root / "segment-0001.sqlite3", root / "segment-0002.sqlite3"]
            for index, path in enumerate(paths, start=1):
                observed_at = (now - timedelta(minutes=index)).isoformat()
                self._create_database(path, [(index, observed_at)], [(index, observed_at, 30 + index)])
                with sqlite3.connect(path) as connection:
                    connection.execute("UPDATE metric_samples SET metric_name = 'temperature_c'")
            _write_covering_catalog(root / "catalog.json", paths[1:])
            reader = SegmentedHistoryReader.from_catalog(hot_path=paths[0], catalog_path=root / "catalog.json")
            with patch.object(reader, "_query_connection", wraps=reader._query_connection) as query_connection:
                histories = reader.list_scope_history(
                    "system-1",
                    "enclosure-1",
                    slots=[1],
                    event_limit=1,
                    metric_limits={"temperature_c": 1},
                    since=(datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(),
                )
            self.assertEqual(len(histories[1]["events"]), 1)
            self.assertEqual(len(histories[1]["metrics"]["temperature_c"]), 1)
            self.assertEqual(query_connection.call_count, 1)

    def test_reader_follows_one_disk_identity_across_hot_and_sealed_homes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [], [(2, "2025-01-02T00:00:00+00:00", 32)])
            self._create_database(segment_path, [], [(1, "2025-01-01T00:00:00+00:00", 31)])
            with sqlite3.connect(hot_path) as connection:
                connection.execute(
                    """
                    UPDATE metric_samples
                    SET disk_identity_key = ?, system_id = ?, enclosure_key = ?, slot = ?
                    """,
                    ("disk-identity-1", "system-new", "enclosure-new", 2),
                )
                connection.execute(
                    """
                    INSERT INTO metric_samples (
                        id, observed_at, system_id, enclosure_key, slot, slot_label,
                        metric_name, value_integer
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        3,
                        "2025-01-03T00:00:00+00:00",
                        "system-new",
                        "enclosure-new",
                        2,
                        "slot-2",
                        "temperature",
                        33,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO slot_state_current (
                        system_id, enclosure_key, slot, slot_label, present,
                        identify_active, last_seen_at, disk_identity_key,
                        serial, gptid, persistent_id_label
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "system-new",
                        "enclosure-new",
                        2,
                        "slot-2",
                        1,
                        0,
                        "2025-01-03T00:00:00+00:00",
                        "disk-identity-1",
                        "SERIAL-1",
                        "gptid/1",
                        "GPTID",
                    ),
                )
            with sqlite3.connect(segment_path) as connection:
                connection.execute(
                    """
                    UPDATE metric_samples
                    SET disk_identity_key = ?, system_id = ?, enclosure_key = ?, slot = ?
                    """,
                    ("disk-identity-1", "system-old", "enclosure-old", 1),
                )

            reader = SegmentedHistoryReader(
                hot_path=hot_path,
                segment_paths=[segment_path],
            )
            samples = reader.list_disk_metric_samples(
                "disk-identity-1",
                metric_name="temperature",
                limit=10,
            )
            homes = reader.list_disk_metric_homes("disk-identity-1")
            followed = reader.list_followed_metric_samples(
                "system-new",
                "enclosure-new",
                2,
                "disk-identity-1",
                metric_name="temperature",
                limit=10,
            )
            bundle = reader.get_slot_history_bundle(
                "system-new",
                "enclosure-new",
                2,
                metric_limits={"temperature": 10},
            )

            self.assertEqual([sample["id"] for sample in samples], [2, 1])
            self.assertEqual([sample["id"] for sample in followed], [3, 2, 1])
            self.assertEqual([sample["id"] for sample in bundle["metrics"]["temperature"]], [3, 2, 1])
            self.assertEqual(bundle["sample_counts"], {"temperature": 3})
            self.assertEqual(bundle["latest_values"], {"temperature": 33})
            self.assertTrue(bundle["disk_history"]["followed"])
            self.assertEqual(bundle["disk_history"]["prior_home_count"], 1)
            self.assertEqual(
                [(sample["system_id"], sample["enclosure_key"], sample["slot"]) for sample in samples],
                [
                    ("system-new", "enclosure-new", 2),
                    ("system-old", "enclosure-old", 1),
                ],
            )
            self.assertEqual(
                [
                    (home["system_id"], home["enclosure_key"], home["slot"], home["sample_count"])
                    for home in homes
                ],
                [
                    ("system-old", "enclosure-old", 1, 1),
                    ("system-new", "enclosure-new", 2, 1),
                ],
            )

    def test_catalog_reader_rejects_mixed_offset_coverage_that_hides_an_interior_maximum(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            self._create_database(
                segment_path,
                [
                    (1, "2025-01-01T00:00:00+14:00"),
                    (2, "2025-01-01T10:00:00-12:00"),
                    (3, "2025-01-01T12:00:00+14:00"),
                ],
            )
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": [
                            {
                                "segment_id": "segment-0001",
                                "file_name": segment_path.name,
                                "size_bytes": segment_path.stat().st_size,
                                "sha256": hashlib.sha256(segment_path.read_bytes()).hexdigest(),
                                "coverage_start": "2025-01-01T00:00:00+14:00",
                                "coverage_end": "2025-01-01T12:00:00+14:00",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "coverage"):
                SegmentedHistoryReader.from_catalog(
                    hot_path=hot_path,
                    catalog_path=catalog_path,
                ).list_slot_events(
                    "system-1",
                    "enclosure-1",
                    1,
                    since="2025-01-01T00:00:00+00:00",
                )

    def test_catalog_query_rejects_segment_swap_restored_before_path_identity_check(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            replacement_path = root / "replacement.sqlite3"
            parked_path = root / "parked.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [(1, "2025-01-01T00:00:00+00:00")])
            self._create_database(replacement_path, [(99, "2025-01-02T00:00:00+00:00")])
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": [
                            {
                                "segment_id": "segment-0001",
                                "file_name": segment_path.name,
                                "size_bytes": segment_path.stat().st_size,
                                "sha256": hashlib.sha256(segment_path.read_bytes()).hexdigest(),
                                "coverage_start": "2025-01-01T00:00:00+00:00",
                                "coverage_end": "2025-01-01T00:00:00+00:00",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            reader = SegmentedHistoryReader.from_catalog(hot_path=hot_path, catalog_path=catalog_path)
            original_connect = sqlite3.connect
            connect_count = 0
            decoy_descriptor = -1

            def bounce_segment_during_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
                nonlocal connect_count, decoy_descriptor
                connect_count += 1
                if connect_count != 2:
                    return original_connect(database, *args, **kwargs)
                decoy_descriptor = os.open(segment_path, os.O_RDONLY)
                segment_path.replace(parked_path)
                replacement_path.replace(segment_path)
                connection = original_connect(database, *args, **kwargs)
                segment_path.replace(replacement_path)
                parked_path.replace(segment_path)
                return connection

            try:
                with patch.object(sqlite3, "connect", side_effect=bounce_segment_during_connect):
                    events = reader.list_slot_events("system-1", "enclosure-1", 1)
            finally:
                if decoy_descriptor >= 0:
                    os.close(decoy_descriptor)

            self.assertEqual([event["id"] for event in events], [1])

    def test_catalog_reader_rejects_coverage_that_does_not_match_segment_contents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [(1, "2025-01-02T00:00:00+00:00")])
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": [
                            {
                                "segment_id": "segment-0001",
                                "file_name": segment_path.name,
                                "size_bytes": segment_path.stat().st_size,
                                "sha256": hashlib.sha256(segment_path.read_bytes()).hexdigest(),
                                "coverage_start": "2025-01-01T00:00:00+00:00",
                                "coverage_end": "2025-01-01T00:00:00+00:00",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "coverage"):
                SegmentedHistoryReader.from_catalog(
                    hot_path=hot_path,
                    catalog_path=catalog_path,
                ).list_slot_events(
                    "system-1",
                    "enclosure-1",
                    1,
                    since="2025-01-02T00:00:00+00:00",
                )

    def test_catalog_query_uses_the_same_segment_inode_it_verified(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            replacement_path = root / "replacement.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [(1, "2025-01-01T00:00:00+00:00")])
            self._create_database(replacement_path, [(99, "2025-01-02T00:00:00+00:00")])
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": [
                            {
                                "segment_id": "segment-0001",
                                "file_name": segment_path.name,
                                "size_bytes": segment_path.stat().st_size,
                                "sha256": hashlib.sha256(segment_path.read_bytes()).hexdigest(),
                                "coverage_start": "2025-01-01T00:00:00+00:00",
                                "coverage_end": "2025-01-01T00:00:00+00:00",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            reader = SegmentedHistoryReader.from_catalog(hot_path=hot_path, catalog_path=catalog_path)
            original_connect = sqlite3.connect
            connect_count = 0

            def replace_before_segment_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
                nonlocal connect_count
                connect_count += 1
                if connect_count == 2:
                    replacement_path.replace(segment_path)
                return original_connect(database, *args, **kwargs)

            with patch.object(sqlite3, "connect", side_effect=replace_before_segment_connect):
                with self.assertRaisesRegex(ValueError, "integrity"):
                    reader.list_slot_events("system-1", "enclosure-1", 1)

    def test_catalog_reader_preselects_only_segments_covering_a_narrow_since_window(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            segments = []
            first_day = datetime(2025, 1, 1, 12, tzinfo=timezone.utc)
            for day in range(1, 34):
                segment_id = f"segment-{day:04d}"
                observed_at = (first_day + timedelta(days=day - 1)).isoformat()
                segment_path = root / f"{segment_id}.sqlite3"
                self._create_database(segment_path, [(day, observed_at)])
                segments.append(
                    {
                        "segment_id": segment_id,
                        "file_name": segment_path.name,
                        "size_bytes": segment_path.stat().st_size,
                        "sha256": hashlib.sha256(segment_path.read_bytes()).hexdigest(),
                        "coverage_start": observed_at,
                        "coverage_end": observed_at,
                    }
                )
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": segments,
                    }
                ),
                encoding="utf-8",
            )

            events = SegmentedHistoryReader.from_catalog(
                hot_path=hot_path,
                catalog_path=catalog_path,
            ).list_slot_events(
                "system-1",
                "enclosure-1",
                1,
                since="2025-02-02T00:00:00+00:00",
            )

            self.assertEqual([event["id"] for event in events], [33])

    def test_catalog_reader_refuses_an_unbounded_query_that_exceeds_the_segment_cap(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            segments = []
            first_day = datetime(2025, 1, 1, 12, tzinfo=timezone.utc)
            for day in range(1, 34):
                segment_id = f"segment-{day:04d}"
                observed_at = (first_day + timedelta(days=day - 1)).isoformat()
                segment_path = root / f"{segment_id}.sqlite3"
                self._create_database(segment_path, [(day, observed_at)])
                segments.append(
                    {
                        "segment_id": segment_id,
                        "file_name": segment_path.name,
                        "size_bytes": segment_path.stat().st_size,
                        "sha256": hashlib.sha256(segment_path.read_bytes()).hexdigest(),
                        "coverage_start": observed_at,
                        "coverage_end": observed_at,
                    }
                )
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": segments,
                    }
                ),
                encoding="utf-8",
            )

            reader = SegmentedHistoryReader.from_catalog(hot_path=hot_path, catalog_path=catalog_path)
            with self.assertRaisesRegex(ValueError, "segment limit"):
                reader.list_slot_events("system-1", "enclosure-1", 1)

    def test_reader_merges_hot_raw_samples_with_sealed_hourly_rollups(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [], [(3, "2025-01-03T12:00:00+00:00", 33)])
            self._create_database(segment_path, [])
            with sqlite3.connect(segment_path) as connection:
                connection.execute(
                    """
                    INSERT INTO metric_rollups (
                        bucket_start, bucket_seconds, system_id, enclosure_key, slot, slot_label,
                        metric_name, sample_count, value_sum, value_min, value_max, last_value,
                        last_observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "2025-01-02T00:00:00+00:00",
                        3600,
                        "system-1",
                        "enclosure-1",
                        1,
                        "slot-1",
                        "temperature",
                        2,
                        64.0,
                        31.0,
                        33.0,
                        33.0,
                        "2025-01-02T00:30:00+00:00",
                    ),
                )

            samples = SegmentedHistoryReader(
                hot_path=hot_path,
                segment_paths=[segment_path],
            ).list_metric_samples(
                "system-1",
                "enclosure-1",
                1,
                metric_name="temperature",
                limit=10,
            )

            self.assertEqual([sample["value"] for sample in samples], [33, 32.0])
            self.assertEqual(samples[1]["rollup_seconds"], 3600)
            self.assertEqual(samples[1]["sample_count"], 2)
            self.assertEqual(samples[1]["value_min"], 31.0)
            self.assertEqual(samples[1]["value_max"], 33.0)

    def _assert_tight_rollup_limit(self, caller: str) -> None:
        for interval in (3600, 86400):
            for metric in ("temperature", "bytes_read", "bytes_written", "power_on_hours"):
                for source_count in (2, 3):
                    with self.subTest(caller=caller, interval=interval, metric=metric, sources=source_count):
                        with tempfile.TemporaryDirectory() as temporary_directory:
                            paths = [Path(temporary_directory) / f"source-{i}.sqlite3" for i in range(source_count)]
                            bucket = "2025-01-01T00:00:00+00:00"
                            for index, path in enumerate(paths):
                                connection = sqlite3.connect(path)
                                try:
                                    connection.executescript(SCHEMA)
                                    # Both competitors sort before the retained key in a sealed source.
                                    if index:
                                        competitors = [("enclosure-1", "disk-a"), ("enclosure-0", "disk-b")]
                                        for enclosure, disk in competitors:
                                            connection.execute(
                                                """INSERT INTO metric_rollups (
                                                    bucket_start, bucket_seconds, system_id, enclosure_key,
                                                    slot, slot_label, metric_name, disk_identity_key,
                                                    sample_count, value_sum, value_min, value_max,
                                                    last_value, last_observed_at
                                                ) VALUES (?, ?, 'system-1', ?, 1, 'slot-1', ?, ?,
                                                          2, 200, 90, 110, 110, ?)""",
                                                (bucket, interval, enclosure, metric, disk, bucket),
                                            )
                                    total, low, high, last, minute = (
                                        (70, 34, 36, 36, 50), (62, 30, 32, 32, 30), (50, 24, 26, 26, 55)
                                    )[index]
                                    connection.execute(
                                        """INSERT INTO metric_rollups (
                                            bucket_start, bucket_seconds, system_id, enclosure_key,
                                            slot, slot_label, metric_name, disk_identity_key,
                                            sample_count, value_sum, value_min, value_max,
                                            last_value, last_observed_at
                                        ) VALUES (?, ?, 'system-1', 'enclosure-1', 1, 'slot-1', ?,
                                                  'disk-b', 2, ?, ?, ?, ?, ?)""",
                                        (bucket, interval, metric, total, low, high, last,
                                         f"2025-01-01T00:{minute}:00+00:00"),
                                    )
                                    if index == 0 and caller == "followed_bundle":
                                        connection.execute(
                                            """INSERT INTO slot_state_current (
                                                system_id, enclosure_key, slot, slot_label,
                                                present, identify_active, last_seen_at, disk_identity_key
                                            ) VALUES ('system-1', 'enclosure-1', 1, 'slot-1', 1, 0, ?, 'disk-b')""",
                                            (bucket,),
                                        )
                                    connection.commit()
                                finally:
                                    connection.close()
                            reader = SegmentedHistoryReader(hot_path=paths[0], segment_paths=paths[1:])

                            def read(limit):
                                options = {"metric_name": metric, "limit": limit, "since": bucket}
                                if caller == "disk":
                                    return reader.list_disk_metric_samples("disk-b", **options)
                                if caller == "followed":
                                    return reader.list_followed_metric_samples(
                                        "system-1", "enclosure-1", 1, "disk-b", **options
                                    )
                                if caller in {"bundle", "followed_bundle"}:
                                    bundle = reader.get_slot_history_bundle(
                                        "system-1", "enclosure-1", 1, event_limit=1,
                                        metric_limits={metric: limit}, since=bucket,
                                    )
                                    self.assertEqual(bundle["sample_counts"][metric], len(bundle["metrics"][metric]))
                                    self.assertEqual(bundle["latest_values"][metric], bundle["metrics"][metric][0]["value"])
                                    return bundle["metrics"][metric]
                                return reader.list_metric_samples("system-1", "enclosure-1", 1, **options)

                            wide = read(10)
                            tight = read(1)
                            self.assertEqual(len(tight), 1)
                            target = [row for row in wide if row["disk_identity_key"] == "disk-b"
                                      and row["enclosure_key"] == "enclosure-1"]
                            self.assertEqual(len(target), 1, "followed paths must deduplicate complete fragments")
                            self.assertEqual(tight[0], target[0])
                            expected_sum = 132 if source_count == 2 else 182
                            expected_count = source_count * 2
                            expected_last = 36 if source_count == 2 else 26
                            sample = tight[0]
                            self.assertEqual(sample["sample_count"], expected_count)
                            self.assertEqual(sample["value_min"], 30 if source_count == 2 else 24)
                            self.assertEqual(sample["value_max"], 36)
                            self.assertEqual(sample["rollup_seconds"], interval)
                            if metric == "temperature":
                                self.assertAlmostEqual(sample["value"] * sample["sample_count"], expected_sum)
                                self.assertEqual(sample["observed_at"], bucket)
                            else:
                                self.assertEqual(sample["value"], expected_last)
                                self.assertEqual(sample["observed_at"],
                                                 f"2025-01-01T00:{50 if source_count == 2 else 55}:00+00:00")

    def test_direct_rollup_limit_preserves_all_fragments(self) -> None:
        self._assert_tight_rollup_limit("direct")

    def test_disk_rollup_limit_preserves_all_fragments(self) -> None:
        self._assert_tight_rollup_limit("disk")

    def test_followed_rollup_limit_preserves_all_fragments(self) -> None:
        self._assert_tight_rollup_limit("followed")

    def test_bundle_rollup_limit_preserves_all_fragments(self) -> None:
        self._assert_tight_rollup_limit("bundle")

    def test_followed_bundle_rollup_limit_preserves_all_fragments(self) -> None:
        self._assert_tight_rollup_limit("followed_bundle")

    def _observe_retained_rollup_hydration(
        self, *, decoys: int, variable_limit: int, retained_count: int = 150,
    ) -> list[dict[str, Any]]:
        """Observe actual SQL work and Python hydration, not a replacement query."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            paths = [Path(temporary_directory) / f"source-{i}.sqlite3" for i in range(2)]
            bucket = "2025-01-01T00:00:00+00:00"
            for index, path in enumerate(paths):
                connection = sqlite3.connect(path)
                try:
                    connection.executescript(SCHEMA)
                    connection.executemany(
                        """INSERT INTO metric_rollups (
                            bucket_start, bucket_seconds, system_id, enclosure_key, slot, slot_label,
                            metric_name, disk_identity_key, sample_count, value_sum, value_min,
                            value_max, last_value, last_observed_at
                        ) VALUES (?, 3600, 'system-1', ?, 1, 'slot-1', 'temperature', ?,
                                  2, ?, ?, ?, ?, ?)""",
                        [(bucket, enclosure, identity, 62 if index else 70,
                          30 if index else 34, 32 if index else 36, 32 if index else 36,
                          "2025-01-01T00:30:00+00:00" if index else "2025-01-01T00:50:00+00:00")
                         for enclosure, identity in (
                             [("other-enclosure", f"decoy-{i:05d}") for i in range(decoys)]
                             + [("enclosure-1", f"target-{i:05d}") for i in range(retained_count)]
                         )],
                    )
                    connection.commit()
                finally:
                    connection.close()
            reader = SegmentedHistoryReader(hot_path=paths[0], segment_paths=paths[1:])
            original = reader._query_connection
            records = []
            case = self

            @contextmanager
            def observed_connection(path, hot_connection=None):
                with original(path, hot_connection) as connection:
                    connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, variable_limit)

                    class ObservedConnection:
                        def execute(self, query, parameters=()):
                            case.assertLessEqual(len(parameters), min(variable_limit, 999))
                            if "metric_rollups" not in query or "_last_observed_at" not in query:
                                return connection.execute(query, parameters)
                            plan = [row[3] for row in connection.execute(
                                "EXPLAIN QUERY PLAN " + query, parameters
                            ).fetchall()]
                            steps = 0
                            physical_rows = 0

                            def progress():
                                nonlocal steps
                                steps += 1
                                return 0

                            def count_row(cursor, row):
                                nonlocal physical_rows
                                physical_rows += 1
                                return sqlite3.Row(cursor, row)

                            connection.row_factory = count_row
                            connection.set_progress_handler(progress, 1)
                            try:
                                rows = connection.execute(query, parameters).fetchall()
                            finally:
                                connection.set_progress_handler(None, 0)
                                connection.row_factory = sqlite3.Row
                            key_count = (len(parameters) - 1) // 7
                            case.assertEqual(len(parameters), 7 * key_count + 1)
                            case.assertEqual(parameters[-1], key_count)
                            case.assertGreater(key_count, 0)
                            case.assertEqual(physical_rows, key_count)
                            case.assertEqual(len(rows), key_count)
                            records.append({
                                "source": paths.index(path), "plan": plan, "vm_steps": steps,
                                "physical_rows": physical_rows, "binds": len(parameters),
                                "limit": parameters[-1], "sql_sha256": hashlib.sha256(query.encode()).hexdigest(),
                            })

                            class BufferedCursor:
                                def fetchall(self):
                                    return rows

                            return BufferedCursor()

                        def __getattr__(self, name):
                            return getattr(connection, name)

                    yield ObservedConnection()

            with patch.object(reader, "_query_connection", side_effect=observed_connection):
                if variable_limit < 8:
                    with self.assertRaisesRegex(ValueError, "SQLite variable limit is too small"):
                        reader.list_metric_samples(
                            "system-1", "enclosure-1", 1, metric_name="temperature", limit=retained_count
                        )
                    self.assertEqual(records, [])
                    return records
                samples = reader.list_metric_samples(
                    "system-1", "enclosure-1", 1, metric_name="temperature", limit=retained_count
                )
            self.assertEqual(len(samples), retained_count)
            self.assertEqual({row["disk_identity_key"] for row in samples},
                             {f"target-{i:05d}" for i in range(retained_count)})
            self.assertEqual({(row["sample_count"], row["value"], row["value_min"], row["value_max"],
                               row["observed_at"], row["rollup_seconds"]) for row in samples},
                             {(4, 33.0, 30.0, 36.0, bucket, 3600)})
            self.assertEqual(sum(record["physical_rows"] for record in records), 2 * retained_count)
            chunk_size = (min(variable_limit, 999) - 1) // 7
            self.assertEqual(len(records), 2 * ((retained_count + chunk_size - 1) // chunk_size))
            return records

    def test_retained_rollup_hydration_uses_complete_primary_key_without_interval_rescan(self) -> None:
        measurements = [self._observe_retained_rollup_hydration(decoys=count, variable_limit=999)
                        for count in (64, 512)]
        for records in measurements:
            for record in records:
                searches = [detail for detail in record["plan"] if "SEARCH metric_rollups " in detail]
                self.assertEqual(len(searches), 1, record)
                for field in ("bucket_seconds", "bucket_start", "system_id", "enclosure_key",
                              "slot", "metric_name", "disk_identity_key"):
                    self.assertIn(f"{field}=?", searches[0], record)
        self.assertEqual([record["vm_steps"] for record in measurements[0]],
                         [record["vm_steps"] for record in measurements[1]])

    def test_retained_rollup_hydration_honors_lowest_and_legacy_variable_limits(self) -> None:
        for variable_limit in (7, 8, 15, 999, 32766):
            with self.subTest(variable_limit=variable_limit):
                self._observe_retained_rollup_hydration(
                    decoys=16, variable_limit=variable_limit,
                    retained_count=3 if variable_limit < 999 else 150,
                )

    def test_direct_rollup_completion_is_bounded_at_maximum_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            paths = [Path(temporary_directory) / f"source-{i}.sqlite3" for i in range(2)]
            for index, path in enumerate(paths):
                connection = sqlite3.connect(path)
                try:
                    connection.executescript(SCHEMA)
                    identities = [f"disk-b-{i:05d}" for i in range(MAX_HISTORY_QUERY_LIMIT)]
                    if index:
                        identities = [f"disk-a-{i:05d}" for i in range(200)] + identities
                    connection.executemany(
                        """INSERT INTO metric_rollups (
                            bucket_start, bucket_seconds, system_id, enclosure_key, slot, slot_label,
                            metric_name, disk_identity_key, sample_count, value_sum, value_min,
                            value_max, last_value, last_observed_at
                        ) VALUES ('2025-01-01T00:00:00+00:00', 3600, 'system-1', 'enclosure-1',
                                  1, 'slot-1', 'temperature', ?, 2, ?, ?, ?, ?,
                                  '2025-01-01T00:30:00+00:00')""",
                        [(identity, 62 if index else 70, 30 if index else 34,
                          32 if index else 36, 32 if index else 36) for identity in identities],
                    )
                    connection.commit()
                finally:
                    connection.close()
            reader = SegmentedHistoryReader(hot_path=paths[0], segment_paths=paths[1:])
            original = reader._query_connection
            hydrated = {"keys": 0, "fragments": 0}
            parameter_counts = []

            @contextmanager
            def observed_connection(path, hot_connection=None):
                with original(path, hot_connection) as connection:
                    connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

                    def count_row(cursor, row):
                        names = {column[0] for column in cursor.description}
                        if "rollup_seconds" in names:
                            hydrated["fragments" if "sample_count" in names else "keys"] += 1
                        return sqlite3.Row(cursor, row)

                    connection.row_factory = count_row

                    class ObservedConnection:
                        def execute(self, query, parameters=()):
                            parameter_counts.append(len(parameters))
                            return connection.execute(query, parameters)

                        def __getattr__(self, name):
                            return getattr(connection, name)

                    yield ObservedConnection()

            with patch.object(reader, "_query_connection", side_effect=observed_connection):
                samples = reader.list_metric_samples(
                    "system-1", "enclosure-1", 1, metric_name="temperature", limit=MAX_HISTORY_QUERY_LIMIT
                )
            self.assertEqual(len(samples), MAX_HISTORY_QUERY_LIMIT)
            self.assertEqual({row["disk_identity_key"] for row in samples},
                             {f"disk-b-{i:05d}" for i in range(MAX_HISTORY_QUERY_LIMIT)})
            self.assertEqual({(row["sample_count"], row["value"]) for row in samples}, {(4, 33.0)})
            self.assertEqual(hydrated["fragments"], 2 * MAX_HISTORY_QUERY_LIMIT)
            self.assertLessEqual(hydrated["keys"], 2 * MAX_HISTORY_QUERY_LIMIT)
            self.assertLessEqual(max(parameter_counts), 999)
            for invalid in (0, MAX_HISTORY_QUERY_LIMIT + 1):
                with self.assertRaisesRegex(ValueError, "limit"):
                    reader.list_metric_samples("system-1", "enclosure-1", 1, limit=invalid)

    def test_direct_rollup_completion_preserves_raw_hourly_daily_and_since_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            paths = [Path(temporary_directory) / f"source-{i}.sqlite3" for i in range(2)]
            for index, path in enumerate(paths):
                connection = sqlite3.connect(path)
                try:
                    connection.executescript(SCHEMA)
                    if index == 0:
                        connection.execute(
                            """INSERT INTO metric_samples (
                                id, observed_at, system_id, enclosure_key, slot, slot_label,
                                metric_name, value_integer
                            ) VALUES (1, '2025-01-03T12:00:00+00:00', 'system-1', 'enclosure-1',
                                      1, 'slot-1', 'temperature', 40)"""
                        )
                    for bucket, interval, total in (
                        ("2025-01-02T10:00:00+00:00", 3600, 70 if index == 0 else 62),
                        ("2025-01-02T00:00:00+00:00", 86400, 200),
                        ("2025-01-01T00:00:00+00:00", 86400, 50 if index == 0 else 46),
                    ):
                        connection.execute(
                            """INSERT INTO metric_rollups (
                                bucket_start, bucket_seconds, system_id, enclosure_key, slot, slot_label,
                                metric_name, sample_count, value_sum, value_min, value_max,
                                last_value, last_observed_at
                            ) VALUES (?, ?, 'system-1', 'enclosure-1', 1, 'slot-1', 'temperature',
                                      2, ?, ?, ?, ?, ?)""",
                            (bucket, interval, total, total / 2 - 1, total / 2 + 1, total / 2 + 1, bucket),
                        )
                    connection.commit()
                finally:
                    connection.close()
            # Reverse chronological source content is intentional: selection must
            # sort globally rather than treating the first source as newest.
            reader = SegmentedHistoryReader(hot_path=paths[1], segment_paths=[paths[0]])
            for metric in ("temperature", None):
                for limit in (1, 2, 3, 10):
                    with self.subTest(metric=metric, limit=limit):
                        samples = reader.list_metric_samples(
                            "system-1", "enclosure-1", 1, metric_name=metric, limit=limit
                        )
                        self.assertEqual([row["value"] for row in samples], [40, 33.0, 24.0][:limit])
                        self.assertEqual([row.get("sample_count") for row in samples], [None, 4, 4][:limit])
                ranged = reader.list_metric_samples(
                    "system-1", "enclosure-1", 1, metric_name=metric, limit=10,
                    since="2025-01-02T10:00:00+00:00",
                )
                self.assertEqual([row["value"] for row in ranged], [40, 33.0])
                self.assertEqual(reader.list_metric_samples(
                    "system-1", "enclosure-1", 1, metric_name=metric, limit=10,
                    since="2025-01-04T00:00:00+00:00",
                ), [])

    def test_reader_merges_partial_rollups_with_the_same_bucket_key(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [])
            insert_sql = """
                INSERT INTO metric_rollups (
                    bucket_start, bucket_seconds, system_id, enclosure_key, slot, slot_label,
                    metric_name, sample_count, value_sum, value_min, value_max, last_value,
                    last_observed_at
                ) VALUES (?, 3600, 'system-1', 'enclosure-1', 1, 'slot-1',
                          'temperature', ?, ?, ?, ?, ?, ?)
            """
            with sqlite3.connect(segment_path) as connection:
                connection.execute(
                    insert_sql,
                    (
                        "2025-01-01T10:00:00+00:00",
                        2,
                        62.0,
                        30.0,
                        32.0,
                        32.0,
                        "2025-01-01T10:30:00+00:00",
                    ),
                )
            with sqlite3.connect(hot_path) as connection:
                connection.execute(
                    insert_sql,
                    (
                        "2025-01-01T10:00:00+00:00",
                        2,
                        70.0,
                        34.0,
                        36.0,
                        36.0,
                        "2025-01-01T10:50:00+00:00",
                    ),
                )

            reader = SegmentedHistoryReader(
                hot_path=hot_path,
                segment_paths=[segment_path],
            )
            samples = reader.list_metric_samples(
                "system-1",
                "enclosure-1",
                1,
                metric_name="temperature",
                limit=10,
            )
            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                batched_samples = reader.list_scope_history(
                    "system-1",
                    "enclosure-1",
                    slots=[1],
                    event_limit=0,
                    metric_limits={"temperature": 10},
                    since="2025-01-01T00:00:00+00:00",
                )[1]["metrics"]["temperature"]

            self.assertEqual(len(batched_samples), 1)
            self.assertEqual(batched_samples[0]["value"], 33.0)
            self.assertEqual(batched_samples[0]["sample_count"], 4)
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0]["value"], 33.0)
            self.assertEqual(samples[0]["sample_count"], 4)
            self.assertEqual(samples[0]["value_min"], 30.0)
            self.assertEqual(samples[0]["value_max"], 36.0)

    def test_scope_history_limit_merges_hot_and_sealed_partial_rollup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [])
            insert_sql = """
                INSERT INTO metric_rollups (
                    bucket_start, bucket_seconds, system_id, enclosure_key, slot, slot_label,
                    metric_name, sample_count, value_sum, value_min, value_max, last_value,
                    last_observed_at
                ) VALUES (?, 3600, 'system-1', 'enclosure-1', 1, 'slot-1',
                          'temperature', ?, ?, ?, ?, ?, ?)
            """
            with sqlite3.connect(hot_path) as connection:
                connection.execute(
                    insert_sql,
                    (
                        "2025-01-01T10:00:00+00:00",
                        2,
                        70.0,
                        34.0,
                        36.0,
                        36.0,
                        "2025-01-01T10:50:00+00:00",
                    ),
                )
            with sqlite3.connect(segment_path) as connection:
                connection.execute(
                    insert_sql,
                    (
                        "2025-01-01T10:00:00+00:00",
                        2,
                        62.0,
                        30.0,
                        32.0,
                        32.0,
                        "2025-01-01T10:30:00+00:00",
                    ),
                )

            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                samples = SegmentedHistoryReader(
                    hot_path=hot_path,
                    segment_paths=[segment_path],
                ).list_scope_history(
                    "system-1",
                    "enclosure-1",
                    slots=[1],
                    event_limit=0,
                    metric_limits={"temperature": 1},
                    since="2025-01-01T00:00:00+00:00",
                )[1]["metrics"]["temperature"]

            self.assertEqual(len(samples), 1)
            self.assertEqual(
                (
                    samples[0]["value"],
                    samples[0]["sample_count"],
                    samples[0]["value_min"],
                    samples[0]["value_max"],
                ),
                (33.0, 4, 30.0, 36.0),
            )

    def test_scope_history_completes_every_selected_rollup_identity_without_admitting_more(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0002.sqlite3"
            older_segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [])
            self._create_database(older_segment_path, [])
            for path, bucket_start, value_sum in (
                (hot_path, "2025-01-01T12:00:00+00:00", 70.0),
                (hot_path, "2025-01-01T11:00:00+00:00", 50.0),
                (segment_path, "2025-01-01T12:00:00+00:00", 62.0),
                (segment_path, "2025-01-01T11:00:00+00:00", 46.0),
                (segment_path, "2025-01-01T10:00:00+00:00", 42.0),
                (older_segment_path, "2025-01-01T09:00:00+00:00", 40.0),
                (older_segment_path, "2025-01-01T08:00:00+00:00", 38.0),
            ):
                self._insert_rollup(path, bucket_start=bucket_start, value_sum=value_sum)
            reader = SegmentedHistoryReader(
                hot_path=hot_path,
                segment_paths=[older_segment_path, segment_path],
            )
            materialized_rollups = 0
            materializing_queries: list[str] = []
            original_query_connection = reader._query_connection

            @contextmanager
            def counted_query_connection(path: Path):
                nonlocal materialized_rollups
                with original_query_connection(path) as connection:
                    class CountingCursor:
                        def __init__(self, cursor, query: str) -> None:
                            self._cursor = cursor
                            self._query = query

                        def fetchall(self):
                            nonlocal materialized_rollups
                            rows = self._cursor.fetchall()
                            if "FROM metric_rollups" in self._query:
                                materialized_rollups += len(rows)
                                materializing_queries.append(self._query)
                            return rows

                        def __getattr__(self, name: str):
                            return getattr(self._cursor, name)

                    class CountingConnection:
                        def execute(self, query, parameters=()):
                            return CountingCursor(connection.execute(query, parameters), query)

                        def __getattr__(self, name: str):
                            return getattr(connection, name)

                    yield CountingConnection()

            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                with patch.object(
                    reader,
                    "_query_connection",
                    side_effect=counted_query_connection,
                ):
                    samples = reader.list_scope_history(
                        "system-1",
                        "enclosure-1",
                        slots=[1],
                        event_limit=0,
                        metric_limits={"temperature": 2},
                        since="2025-01-01T00:00:00+00:00",
                    )[1]["metrics"]["temperature"]

            self.assertEqual(
                [
                    (sample["observed_at"], sample["value"], sample["sample_count"])
                    for sample in samples
                ],
                [
                    ("2025-01-01T12:00:00+00:00", 33.0, 4),
                    ("2025-01-01T11:00:00+00:00", 24.0, 4),
                ],
            )
            self.assertEqual(materialized_rollups, 4)
            self.assertTrue(materializing_queries)
            self.assertTrue(
                all(
                    "new_row_number <= remaining" in query or "LIMIT ?" in query
                    for query in materializing_queries
                )
            )

    def test_scope_history_does_not_merge_or_admit_a_different_rollup_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [])
            self._insert_rollup(
                hot_path,
                bucket_start="2025-01-01T10:00:00+00:00",
                value_sum=70.0,
                disk_identity_key="disk-a",
            )
            self._insert_rollup(
                segment_path,
                bucket_start="2025-01-01T10:00:00+00:00",
                value_sum=62.0,
                disk_identity_key="disk-a",
            )
            self._insert_rollup(
                segment_path,
                bucket_start="2025-01-01T10:00:00+00:00",
                value_sum=200.0,
                disk_identity_key="disk-b",
            )

            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                samples = SegmentedHistoryReader(
                    hot_path=hot_path,
                    segment_paths=[segment_path],
                ).list_scope_history(
                    "system-1",
                    "enclosure-1",
                    slots=[1],
                    event_limit=0,
                    metric_limits={"temperature": 1},
                    since="2025-01-01T00:00:00+00:00",
                )[1]["metrics"]["temperature"]

            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0]["disk_identity_key"], "disk-a")
            self.assertEqual(samples[0]["value"], 33.0)
            self.assertEqual(samples[0]["sample_count"], 4)

    def test_scope_history_completes_rollup_with_partial_remaining_quota(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(
                hot_path,
                [],
                [(1, "2025-01-01T12:30:00+00:00", 40)],
            )
            self._create_database(segment_path, [])
            self._insert_rollup(
                hot_path,
                bucket_start="2025-01-01T11:00:00+00:00",
                value_sum=70.0,
            )
            self._insert_rollup(
                segment_path,
                bucket_start="2025-01-01T11:00:00+00:00",
                value_sum=62.0,
            )
            self._insert_rollup(
                segment_path,
                bucket_start="2025-01-01T10:00:00+00:00",
                value_sum=40.0,
            )

            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                samples = SegmentedHistoryReader(
                    hot_path=hot_path,
                    segment_paths=[segment_path],
                ).list_scope_history(
                    "system-1",
                    "enclosure-1",
                    slots=[1],
                    event_limit=0,
                    metric_limits={"temperature": 2},
                    since="2025-01-01T00:00:00+00:00",
                )[1]["metrics"]["temperature"]

            self.assertEqual([sample["value"] for sample in samples], [40, 33.0])
            self.assertEqual(samples[1]["sample_count"], 4)

    def test_scope_history_zero_rollup_quota_preserves_raw_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(
                hot_path,
                [],
                [(1, "2025-01-01T12:30:00+00:00", 40)],
            )
            self._create_database(segment_path, [])
            self._insert_rollup(
                hot_path,
                bucket_start="2025-01-01T11:00:00+00:00",
                value_sum=70.0,
            )
            self._insert_rollup(
                segment_path,
                bucket_start="2025-01-01T11:00:00+00:00",
                value_sum=62.0,
            )

            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                samples = SegmentedHistoryReader(
                    hot_path=hot_path,
                    segment_paths=[segment_path],
                ).list_scope_history(
                    "system-1",
                    "enclosure-1",
                    slots=[1],
                    event_limit=0,
                    metric_limits={"temperature": 1},
                    since="2025-01-01T00:00:00+00:00",
                )[1]["metrics"]["temperature"]

            self.assertEqual([(sample["value"], sample.get("rollup_seconds")) for sample in samples], [(40, None)])

    def test_scope_history_merges_hourly_and_daily_fragments_in_precedence_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(
                hot_path,
                [],
                [(1, "2025-01-03T12:30:00+00:00", 40)],
            )
            self._create_database(segment_path, [])
            for path, bucket_start, bucket_seconds, value_sum in (
                (hot_path, "2025-01-03T11:00:00+00:00", 3600, 70.0),
                (segment_path, "2025-01-03T11:00:00+00:00", 3600, 62.0),
                (hot_path, "2025-01-02T00:00:00+00:00", 86400, 50.0),
                (segment_path, "2025-01-02T00:00:00+00:00", 86400, 46.0),
                (segment_path, "2025-01-01T00:00:00+00:00", 86400, 40.0),
            ):
                self._insert_rollup(
                    path,
                    bucket_start=bucket_start,
                    bucket_seconds=bucket_seconds,
                    value_sum=value_sum,
                )

            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                samples = SegmentedHistoryReader(
                    hot_path=hot_path,
                    segment_paths=[segment_path],
                ).list_scope_history(
                    "system-1",
                    "enclosure-1",
                    slots=[1],
                    event_limit=0,
                    metric_limits={"temperature": 3},
                    since="2025-01-01T00:00:00+00:00",
                )[1]["metrics"]["temperature"]

            self.assertEqual(
                [
                    (sample["observed_at"], sample["value"], sample.get("rollup_seconds"))
                    for sample in samples
                ],
                [
                    ("2025-01-03T12:30:00+00:00", 40, None),
                    ("2025-01-03T11:00:00+00:00", 33.0, 3600),
                    ("2025-01-02T00:00:00+00:00", 24.0, 86400),
                ],
            )
            self.assertEqual([sample.get("sample_count") for sample in samples], [None, 4, 4])

    def test_scope_history_retained_keys_do_not_exceed_sqlite_variable_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [])
            retained_rows = [
                (
                    slot,
                    f"2025-01-01T{hour:02d}:00:00+00:00",
                    float(slot * 100 + hour),
                    f"disk-{slot}",
                )
                for slot in (1, 2)
                for hour in (10, 11)
            ]
            self._insert_scope_rollups(hot_path, retained_rows)
            self._insert_scope_rollups(segment_path, [retained_rows[-1]])
            reader = SegmentedHistoryReader(
                hot_path=hot_path,
                segment_paths=[segment_path],
            )
            statements: list[str] = []
            original_query_connection = reader._query_connection

            @contextmanager
            def limited_query_connection(path: Path):
                with original_query_connection(path) as connection:
                    connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 20)

                    class ObservedConnection:
                        def execute(self, query, parameters=()):
                            statements.append(query)
                            return connection.execute(query, parameters)

                        def __getattr__(self, name: str):
                            return getattr(connection, name)

                    yield ObservedConnection()

            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                with patch.object(
                    reader,
                    "_query_connection",
                    side_effect=limited_query_connection,
                ):
                    histories = reader.list_scope_history(
                        "system-1",
                        "enclosure-1",
                        slots=[1, 2],
                        event_limit=0,
                        metric_limits={"temperature": 2},
                        since="2025-01-01T00:00:00+00:00",
                    )

            self.assertEqual(
                [len(histories[slot]["metrics"]["temperature"]) for slot in (1, 2)],
                [2, 2],
            )
            self.assertEqual(
                histories[2]["metrics"]["temperature"][0]["sample_count"],
                4,
            )
            rollup_statements = [query for query in statements if "candidates AS (" in query]
            self.assertEqual(len(rollup_statements), 2)
            self.assertEqual([query.count("?") for query in rollup_statements], [18, 18])

    def test_scope_history_high_cardinality_retained_keys_stay_bounded(self) -> None:
        slot_count = 114
        metric_limit = 96
        with sqlite3.connect(":memory:") as connection:
            runtime_variable_limit = connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [])
            retained_rows = [
                (
                    slot,
                    (
                        datetime(2025, 1, 1, tzinfo=timezone.utc)
                        + timedelta(hours=index)
                    ).isoformat(),
                    float(slot * 1_000 + index),
                    f"disk-{slot}",
                )
                for slot in range(slot_count)
                for index in range(metric_limit)
            ]
            self._insert_scope_rollups(hot_path, retained_rows)
            fragment = retained_rows[-1]
            self._insert_scope_rollups(segment_path, [fragment])
            reader = SegmentedHistoryReader(
                hot_path=hot_path,
                segment_paths=[segment_path],
            )
            query_count = 0
            materialized_rollups = 0
            rollup_placeholder_counts: list[int] = []
            original_query_connection = reader._query_connection

            @contextmanager
            def observed_query_connection(path: Path):
                nonlocal query_count, materialized_rollups
                query_count += 1
                with original_query_connection(path) as connection:
                    class ObservedCursor:
                        def __init__(self, cursor, query: str) -> None:
                            self._cursor = cursor
                            self._query = query

                        def fetchall(self):
                            nonlocal materialized_rollups
                            rows = self._cursor.fetchall()
                            if "candidates AS (" in self._query:
                                materialized_rollups += len(rows)
                            return rows

                        def __getattr__(self, name: str):
                            return getattr(self._cursor, name)

                    class ObservedConnection:
                        def execute(self, query, parameters=()):
                            if "candidates AS (" in query:
                                rollup_placeholder_counts.append(query.count("?"))
                            return ObservedCursor(connection.execute(query, parameters), query)

                        def __getattr__(self, name: str):
                            return getattr(connection, name)

                    yield ObservedConnection()

            with freeze_operation_bounds_now(datetime(2025, 12, 31, tzinfo=timezone.utc)):
                with patch.object(
                    reader,
                    "_query_connection",
                    side_effect=observed_query_connection,
                ):
                    histories = reader.list_scope_history(
                        "system-1",
                        "enclosure-1",
                        slots=list(range(slot_count)),
                        event_limit=0,
                        metric_limits={"temperature": metric_limit},
                        since="2025-01-01T00:00:00+00:00",
                    )

            self.assertEqual(len(histories), slot_count)
            self.assertEqual(
                sum(len(history["metrics"]["temperature"]) for history in histories.values()),
                slot_count * metric_limit,
            )
            merged_fragment = histories[slot_count - 1]["metrics"]["temperature"][0]
            self.assertEqual(merged_fragment["sample_count"], 4)
            self.assertEqual(query_count, 4)
            self.assertEqual(materialized_rollups, slot_count * metric_limit + 1)
            self.assertEqual(len(rollup_placeholder_counts), 2)
            self.assertEqual(
                rollup_placeholder_counts,
                [4 * slot_count + 10, 4 * slot_count + 10],
            )
            self.assertLess(max(rollup_placeholder_counts), runtime_variable_limit)

    def test_catalog_loader_refuses_a_dangling_pending_migration_marker(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": [],
                    }
                ),
                encoding="utf-8",
            )
            (root / ".migration-pending.json").symlink_to(root / "missing-recovery-receipt")

            with self.assertRaisesRegex(ValueError, "recovery"):
                SegmentedHistoryReader.from_catalog(
                    hot_path=hot_path,
                    catalog_path=catalog_path,
                )

    def test_catalog_loader_refuses_a_generation_with_pending_migration_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": [],
                    }
                ),
                encoding="utf-8",
            )
            (root / ".migration-pending.json").write_text("{}", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "recovery"):
                SegmentedHistoryReader.from_catalog(
                    hot_path=hot_path,
                    catalog_path=catalog_path,
                )

    def test_catalog_loader_rejects_duplicate_json_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            catalog_path.write_text(
                '{"catalog_version":1,"generation_id":"generation-0001",'
                '"complete":false,"complete":true,"segments":[]}',
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "duplicate"):
                SegmentedHistoryReader.from_catalog(
                    hot_path=hot_path,
                    catalog_path=catalog_path,
                )

    def test_catalog_verification_does_not_materialize_segment_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [(2, "2025-01-02T00:00:00+00:00")])
            segment_sha256 = hashlib.sha256(segment_path.read_bytes()).hexdigest()
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": [
                            {
                                "segment_id": "segment-0001",
                                "file_name": segment_path.name,
                                "size_bytes": segment_path.stat().st_size,
                                "sha256": segment_sha256,
                                "coverage_start": "2025-01-02T00:00:00+00:00",
                                "coverage_end": "2025-01-02T00:00:00+00:00",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with patch.object(Path, "read_bytes", side_effect=AssertionError("segment bytes materialized")):
                reader = SegmentedHistoryReader.from_catalog(
                    hot_path=hot_path,
                    catalog_path=catalog_path,
                )

            self.assertEqual(reader.segment_paths, (segment_path.resolve(),))

    def test_catalog_digest_verification_is_reused_across_isolated_query_connections(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [(1, "2025-01-01T00:00:00+00:00")])
            self._write_catalog(catalog_path, segment_path)
            original_sha256 = hashlib.sha256

            with patch.object(segment_reader.hashlib, "sha256", wraps=original_sha256) as sha256:
                reader = SegmentedHistoryReader.from_catalog(
                    hot_path=hot_path,
                    catalog_path=catalog_path,
                )
                verified_digest_count = sha256.call_count
                original_connect = sqlite3.connect
                with patch.object(
                    segment_reader.sqlite3,
                    "connect",
                    wraps=original_connect,
                ) as connect:
                    first = reader.list_slot_events("system-1", "enclosure-1", 1)
                    second = reader.list_slot_events("system-1", "enclosure-1", 1)

            self.assertEqual(verified_digest_count, 1)
            self.assertEqual(sha256.call_count, verified_digest_count)
            self.assertEqual(connect.call_count, 4)
            self.assertEqual([event["id"] for event in first], [1])
            self.assertEqual([event["id"] for event in second], [1])

    def test_catalog_digest_verification_is_reused_without_generation_id(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [(1, "2025-01-01T00:00:00+00:00")])
            self._write_catalog(catalog_path, segment_path)
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
            catalog.pop("generation_id")
            catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
            original_sha256 = hashlib.sha256

            with patch.object(segment_reader.hashlib, "sha256", wraps=original_sha256) as sha256:
                reader = SegmentedHistoryReader.from_catalog(
                    hot_path=hot_path,
                    catalog_path=catalog_path,
                )
                verified_digest_count = sha256.call_count
                reader.list_slot_events("system-1", "enclosure-1", 1)
                reader.list_slot_events("system-1", "enclosure-1", 1)

            self.assertEqual(verified_digest_count, 1)
            self.assertEqual(sha256.call_count, verified_digest_count)

    def test_catalog_summary_reuses_authenticated_segment_counts_but_refreshes_hot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hot, segment, catalog = (
                root / name for name in ("hot.sqlite3", "segment-0001.sqlite3", "catalog.json")
            )
            self._create_database(hot, [(1, "2025-01-01T00:00:00+00:00")])
            self._create_database(segment, [
                (i, "2025-01-01T00:00:00+00:00") for i in range(1, 20_001)
            ], [(1, "2025-01-01T00:00:00+00:00", 30)])
            self._insert_rollup(segment, bucket_start="2025-01-01T00:00:00+00:00", value_sum=60)
            with closing(sqlite3.connect(segment)) as connection, connection:
                connection.execute("""INSERT INTO slot_state_current (
                    system_id, enclosure_key, slot, slot_label, present,
                    identify_active, last_seen_at
                ) VALUES ('system-1', 'enclosure-1', 1, 'slot-1', 1, 0,
                          '2025-01-01T00:00:00+00:00')""")
            self._write_catalog(catalog, segment)
            store = HistoryStore(
                str(hot), initialize=False, recover_unreadable_database=False,
                segment_catalog_path=catalog,
            )
            first = store.list_history_system_summaries()
            self.assertEqual(first[0]["event_count"], 20_001)
            # Returned dictionaries and per-request exclusions must not mutate
            # the authenticated, unfiltered segment result.
            first[0]["event_count"] = -1
            self.assertEqual(store.list_history_system_summaries(["system-1"]), [])
            with closing(sqlite3.connect(hot)) as connection, connection:
                connection.execute("UPDATE slot_events SET system_label='Current label'")
                connection.execute("""INSERT INTO slot_events (
                    observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json
                ) VALUES ('2025-01-01T00:00:00+00:00', 'system-1', 'enclosure-1',
                          1, 'slot-1', 'state', '{}')""")
            reader = store._segment_reader_cache
            assert reader is not None
            original = reader._query_connection
            work = []

            @contextmanager
            def counted(path, hot_connection=None):
                with original(path, hot_connection) as connection:
                    instructions = 0

                    def progress():
                        nonlocal instructions
                        instructions += 100
                        return 0

                    connection.set_progress_handler(progress, 100)
                    try:
                        yield connection
                    finally:
                        connection.set_progress_handler(None, 0)
                        work.append(instructions)

            with patch.object(reader, "_query_connection", side_effect=counted):
                result = store.list_history_system_summaries()
            self.assertEqual(result[0]["event_count"], 20_002)
            self.assertEqual(result[0]["tracked_slots"], 1)
            self.assertEqual(result[0]["metric_sample_count"], 1)
            self.assertEqual(result[0]["metric_rollup_count"], 1)
            self.assertEqual(result[0]["system_label"], "Current label")
            self.assertLess(sum(work), 2_000, f"Warm summary SQLite VM work: {work}")

    def test_catalog_summary_cache_retains_payload_and_sidecar_guards(self) -> None:
        for damage in ("payload", "sidecar", "activation"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                hot, segment, catalog = (
                    root / name for name in ("hot.sqlite3", "segment-0001.sqlite3", "catalog.json")
                )
                self._create_database(hot, [])
                self._create_database(segment, [(1, "2025-01-01T00:00:00+00:00")])
                self._write_catalog(catalog, segment)
                reader = SegmentedHistoryReader.from_catalog(hot_path=hot, catalog_path=catalog)
                self.assertEqual(reader.list_history_system_summaries()[0]["event_count"], 1)
                if damage == "payload":
                    metadata = segment.stat()
                    # Same size and restored mtime do not authenticate new bytes.
                    with closing(sqlite3.connect(segment)) as connection, connection:
                        connection.execute("UPDATE slot_events SET event_type='other_change'")
                    self.assertEqual(segment.stat().st_size, metadata.st_size)
                    os.utime(segment, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
                    # Only the change time tells, and a file system moves it in steps of some milliseconds.
                    deadline = time.monotonic() + 5
                    while segment.stat().st_ctime_ns == metadata.st_ctime_ns and time.monotonic() < deadline:
                        time.sleep(0.001)
                        os.utime(segment, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
                    self.assertNotEqual(segment.stat().st_ctime_ns, metadata.st_ctime_ns)
                elif damage == "sidecar":
                    Path(f"{segment}-wal").write_bytes(b"")
                else:
                    assert reader.activation_marker_path is not None
                    reader.activation_marker_path.write_text("pending", encoding="utf-8")
                with self.assertRaises(ValueError):
                    reader.list_history_system_summaries()

    def test_catalog_summary_cache_reauthenticates_replacement_and_resets_with_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hot, segment, catalog, replacement = (
                root / name for name in (
                    "hot.sqlite3", "segment-0001.sqlite3", "catalog.json", "replacement.sqlite3"
                )
            )
            self._create_database(hot, [])
            self._create_database(segment, [(1, "2025-01-01T00:00:00+00:00")])
            self._write_catalog(catalog, segment)
            store = HistoryStore(
                str(hot), initialize=False, recover_unreadable_database=False,
                segment_catalog_path=catalog,
            )
            self.assertEqual(store.list_history_system_summaries()[0]["event_count"], 1)
            first_reader = store._segment_reader_cache
            replacement.write_bytes(segment.read_bytes())
            replacement.replace(segment)
            original_sha256 = hashlib.sha256
            with patch.object(segment_reader.hashlib, "sha256", wraps=original_sha256) as sha256:
                self.assertEqual(store.list_history_system_summaries()[0]["event_count"], 1)
                self.assertEqual(sha256.call_count, 1)
            # A new catalog authenticates new contents; the old reader's counts
            # must not survive the generation transition in HistoryStore.
            with closing(sqlite3.connect(segment)) as connection, connection:
                connection.execute("""INSERT INTO slot_events (
                    observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json
                ) SELECT observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json
                  FROM slot_events""")
            successor = root / "successor.json"
            self._write_catalog(successor, segment, generation_id="generation-0002")
            successor.replace(catalog)
            self.assertEqual(store.list_history_system_summaries()[0]["event_count"], 2)
            self.assertIsNot(store._segment_reader_cache, first_reader)

    def test_uncatalogued_summary_sources_are_always_counted_fresh(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hot, segment = root / "hot.sqlite3", root / "segment-0001.sqlite3"
            self._create_database(hot, [])
            self._create_database(segment, [(1, "2025-01-01T00:00:00+00:00")])
            reader = SegmentedHistoryReader(hot_path=hot, segment_paths=[segment])
            self.assertEqual(reader.list_history_system_summaries()[0]["event_count"], 1)
            with closing(sqlite3.connect(segment)) as connection, connection:
                connection.execute("DELETE FROM slot_events")
            self.assertEqual(reader.list_history_system_summaries(), [])

    def test_catalog_digest_cache_reauthenticates_an_atomically_replaced_segment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            replacement_path = root / "replacement.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [(1, "2025-01-01T00:00:00+00:00")])
            self._write_catalog(catalog_path, segment_path)
            replacement_path.write_bytes(segment_path.read_bytes())
            reader = SegmentedHistoryReader.from_catalog(
                hot_path=hot_path,
                catalog_path=catalog_path,
            )
            replacement_path.replace(segment_path)
            original_sha256 = hashlib.sha256

            with patch.object(segment_reader.hashlib, "sha256", wraps=original_sha256) as sha256:
                events = reader.list_slot_events("system-1", "enclosure-1", 1)
                reader.list_slot_events("system-1", "enclosure-1", 1)

            self.assertEqual(sha256.call_count, 1)
            self.assertEqual([event["id"] for event in events], [1])

    def test_catalog_digest_cache_reauthenticates_segment_metadata_drift(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [(1, "2025-01-01T00:00:00+00:00")])
            self._write_catalog(catalog_path, segment_path)
            reader = SegmentedHistoryReader.from_catalog(
                hot_path=hot_path,
                catalog_path=catalog_path,
            )
            metadata = segment_path.stat()
            os.utime(
                segment_path,
                ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000),
            )
            original_sha256 = hashlib.sha256

            with patch.object(segment_reader.hashlib, "sha256", wraps=original_sha256) as sha256:
                reader.list_slot_events("system-1", "enclosure-1", 1)
                reader.list_slot_events("system-1", "enclosure-1", 1)

            self.assertEqual(sha256.call_count, 1)

    def test_catalog_generation_change_gets_a_fresh_verified_digest_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            catalog_path = root / "catalog.json"
            successor_catalog_path = root / "successor-catalog.json"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [(1, "2025-01-01T00:00:00+00:00")])
            self._write_catalog(catalog_path, segment_path)
            self._write_catalog(
                successor_catalog_path,
                segment_path,
                generation_id="generation-0002",
            )
            store = HistoryStore(
                str(hot_path),
                recover_unreadable_database=False,
                segment_catalog_path=catalog_path,
            )
            original_sha256 = hashlib.sha256

            with patch.object(segment_reader.hashlib, "sha256", wraps=original_sha256) as sha256:
                store.list_slot_events("system-1", "enclosure-1", 1)
                first_reader = store._segment_reader_cache
                successor_catalog_path.replace(catalog_path)
                store.list_slot_events("system-1", "enclosure-1", 1)
                second_reader = store._segment_reader_cache
                store.list_slot_events("system-1", "enclosure-1", 1)

            self.assertEqual(sha256.call_count, 2)
            self.assertIsNot(first_reader, second_reader)

    def test_catalog_digest_cache_does_not_outlive_its_reader(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [(1, "2025-01-01T00:00:00+00:00")])
            self._write_catalog(catalog_path, segment_path)
            original_sha256 = hashlib.sha256

            with patch.object(segment_reader.hashlib, "sha256", wraps=original_sha256) as sha256:
                first_reader = SegmentedHistoryReader.from_catalog(
                    hot_path=hot_path,
                    catalog_path=catalog_path,
                )
                first_reader.list_slot_events("system-1", "enclosure-1", 1)
                second_reader = SegmentedHistoryReader.from_catalog(
                    hot_path=hot_path,
                    catalog_path=catalog_path,
                )
                second_reader.list_slot_events("system-1", "enclosure-1", 1)

            self.assertEqual(sha256.call_count, 2)

    def test_cli_merges_hot_and_sealed_raw_metric_samples_newest_first(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [], [(3, "2025-01-03T00:00:00+00:00", 33)])
            self._create_database(segment_path, [], [(2, "2025-01-02T00:00:00+00:00", 32)])

            result = subprocess.run(
                [
                    sys.executable,
                    "scripts/query_segmented_history.py",
                    "--kind",
                    "raw-metric-samples",
                    "--hot",
                    str(hot_path),
                    "--segment",
                    str(segment_path),
                    "--system-id",
                    "system-1",
                    "--enclosure-id",
                    "enclosure-1",
                    "--slot",
                    "1",
                    "--metric-name",
                    "temperature",
                    "--limit",
                    "2",
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                check=False,
                text=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([sample["id"] for sample in json.loads(result.stdout)], [3, 2])
            self.assertEqual([sample["value"] for sample in json.loads(result.stdout)], [33, 32])

    def test_cli_loads_complete_catalog_and_verifies_segment_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            catalog_path = root / "catalog.json"
            self._create_database(hot_path, [(3, "2025-01-03T00:00:00+00:00")])
            self._create_database(segment_path, [(2, "2025-01-02T00:00:00+00:00")])
            catalog_path.write_text(
                json.dumps(
                    {
                        "catalog_version": 1,
                        "generation_id": "generation-0001",
                        "complete": True,
                        "segments": [
                            {
                                "segment_id": "segment-0001",
                                "file_name": segment_path.name,
                                "size_bytes": segment_path.stat().st_size,
                                "sha256": hashlib.sha256(segment_path.read_bytes()).hexdigest(),
                                "coverage_start": "2025-01-02T00:00:00+00:00",
                                "coverage_end": "2025-01-02T00:00:00+00:00",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = subprocess.run(
                [
                    sys.executable,
                    "scripts/query_segmented_history.py",
                    "--hot",
                    str(hot_path),
                    "--catalog",
                    str(catalog_path),
                    "--system-id",
                    "system-1",
                    "--enclosure-id",
                    "enclosure-1",
                    "--slot",
                    "1",
                    "--limit",
                    "2",
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                check=False,
                text=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([event["id"] for event in json.loads(result.stdout)], [3, 2])

    def test_cli_rejects_query_with_more_than_segment_cap(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [])
            self._create_database(segment_path, [])
            command = [
                sys.executable,
                "scripts/query_segmented_history.py",
                "--hot",
                str(hot_path),
            ]
            for _ in range(33):
                command.extend(("--segment", str(segment_path)))
            command.extend(("--system-id", "system-1", "--slot", "1"))

            result = subprocess.run(
                command,
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                check=False,
                text=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("segment limit", result.stderr)

    def test_cli_merges_hot_and_sealed_slot_events_newest_first(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            hot_path = root / "hot.sqlite3"
            segment_path = root / "segment-0001.sqlite3"
            self._create_database(hot_path, [(3, "2025-01-03T00:00:00+00:00")])
            self._create_database(
                segment_path,
                [(1, "2025-01-01T00:00:00+00:00"), (2, "2025-01-02T00:00:00+00:00")],
            )

            result = subprocess.run(
                [
                    sys.executable,
                    "scripts/query_segmented_history.py",
                    "--hot",
                    str(hot_path),
                    "--segment",
                    str(segment_path),
                    "--system-id",
                    "system-1",
                    "--enclosure-id",
                    "enclosure-1",
                    "--slot",
                    "1",
                    "--limit",
                    "2",
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                check=False,
                text=True,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            events = json.loads(result.stdout)
            self.assertEqual([event["id"] for event in events], [3, 2])
            self.assertEqual(
                [event["observed_at"] for event in events],
                ["2025-01-03T00:00:00+00:00", "2025-01-02T00:00:00+00:00"],
            )

    @staticmethod
    def _write_catalog(
        catalog_path: Path,
        segment_path: Path,
        *,
        generation_id: str = "generation-0001",
    ) -> None:
        catalog_path.write_text(
            json.dumps(
                {
                    "catalog_version": 1,
                    "generation_id": generation_id,
                    "complete": True,
                    "segments": [
                        {
                            "segment_id": "segment-0001",
                            "file_name": segment_path.name,
                            "size_bytes": segment_path.stat().st_size,
                            "sha256": hashlib.sha256(segment_path.read_bytes()).hexdigest(),
                            "coverage_start": "2025-01-01T00:00:00+00:00",
                            "coverage_end": "2025-01-01T00:00:00+00:00",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

    def test_quiesced_hot_reader_creates_no_sqlite_sidecars_on_a_service_wal_hot(self) -> None:
        # The service leaves the hot database with a WAL header. A plain mode=ro
        # open of that quiesced file creates -wal/-shm that survive close, and
        # the next rotation or migration preflight refuses it (issue #278).
        with tempfile.TemporaryDirectory() as temporary_directory:
            hot_path = Path(temporary_directory) / "hot.sqlite3"
            self._create_service_wal_hot(hot_path, [(3, "2025-01-03T00:00:00+00:00")])

            reader = SegmentedHistoryReader(hot_path=hot_path, quiesced_hot=True)
            events = reader.list_slot_events("system-1", "enclosure-1", 1, limit=10)

            self.assertEqual([event["id"] for event in events], [3])
            self._assert_no_sqlite_sidecars(hot_path)

    def test_quiesced_hot_reader_refuses_a_hot_that_has_sidecars(self) -> None:
        # immutable=1 ignores an existing WAL, so a hot database that is still
        # open elsewhere is refused instead of being read without its pending frames.
        with tempfile.TemporaryDirectory() as temporary_directory:
            hot_path = Path(temporary_directory) / "hot.sqlite3"
            self._create_database(hot_path, [(3, "2025-01-03T00:00:00+00:00")])
            Path(f"{hot_path}-wal").write_bytes(b"")
            reader = SegmentedHistoryReader(hot_path=hot_path, quiesced_hot=True)

            with self.assertRaisesRegex(ValueError, "sidecar"):
                reader.list_slot_events("system-1", "enclosure-1", 1, limit=10)

    def test_cli_query_of_a_service_wal_hot_creates_no_sqlite_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            hot_path = Path(temporary_directory) / "hot.sqlite3"
            self._create_service_wal_hot(hot_path, [(3, "2025-01-03T00:00:00+00:00")])

            result = self._run_query_cli(hot_path)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([event["id"] for event in json.loads(result.stdout)], [3])
            self._assert_no_sqlite_sidecars(hot_path)

    def test_cli_reads_a_hot_beside_a_running_service_only_with_live_flag(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            hot_path = Path(temporary_directory) / "hot.sqlite3"
            self._create_service_wal_hot(hot_path, [(3, "2025-01-03T00:00:00+00:00")])
            service_connection = sqlite3.connect(hot_path)
            try:
                service_connection.execute("SELECT count(*) FROM slot_events").fetchone()
                self.assertTrue(Path(f"{hot_path}-wal").exists())

                refused = self._run_query_cli(hot_path)
                live = self._run_query_cli(hot_path, "--live")
            finally:
                service_connection.close()

            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("sidecar", refused.stderr)
            # The packaged CLI is operator-facing: a plain message, not a traceback.
            self.assertNotIn("Traceback", refused.stderr)
            self.assertIn("--live", refused.stderr)
            self.assertEqual(live.returncode, 0, live.stderr)
            self.assertEqual([event["id"] for event in json.loads(live.stdout)], [3])

    @staticmethod
    def _run_query_cli(hot_path: Path, *extra_arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "scripts/query_segmented_history.py",
                "--hot",
                str(hot_path),
                "--system-id",
                "system-1",
                "--enclosure-id",
                "enclosure-1",
                "--slot",
                "1",
                *extra_arguments,
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            check=False,
            text=True,
        )

    def _create_service_wal_hot(self, path: Path, events: list[tuple[int, str]]) -> None:
        """Build a hot database the way the service leaves it: WAL header, closed cleanly, no sidecars."""
        self._create_database(path, events)
        connection = sqlite3.connect(path)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
        finally:
            connection.close()
        self.assertEqual(path.read_bytes()[18:20], b"\x02\x02")
        self._assert_no_sqlite_sidecars(path)

    def _assert_no_sqlite_sidecars(self, path: Path) -> None:
        for suffix in ("-wal", "-shm", "-journal"):
            self.assertFalse(Path(f"{path}{suffix}").exists(), f"{path.name}{suffix} exists")

    @staticmethod
    def _insert_rollup(
        path: Path,
        *,
        bucket_start: str,
        value_sum: float,
        bucket_seconds: int = 3600,
        disk_identity_key: str = "",
    ) -> None:
        average = value_sum / 2
        last_observed_at = (
            datetime.fromisoformat(bucket_start) + timedelta(seconds=bucket_seconds // 2)
        ).isoformat()
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                """
                INSERT INTO metric_rollups (
                    bucket_start, bucket_seconds, system_id, enclosure_key, slot, slot_label,
                    metric_name, sample_count, value_sum, value_min, value_max, last_value,
                    last_observed_at, disk_identity_key
                ) VALUES (?, ?, 'system-1', 'enclosure-1', 1, 'slot-1',
                          'temperature', 2, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bucket_start,
                    bucket_seconds,
                    value_sum,
                    average - 1,
                    average + 1,
                    average + 1,
                    last_observed_at,
                    disk_identity_key,
                ),
            )

    @staticmethod
    def _insert_scope_rollups(
        path: Path,
        rows: list[tuple[int, str, float, str]],
    ) -> None:
        with sqlite3.connect(path) as connection:
            connection.executemany(
                """
                INSERT INTO metric_rollups (
                    bucket_start, bucket_seconds, system_id, enclosure_key, slot,
                    slot_label, metric_name, sample_count, value_sum, value_min,
                    value_max, last_value, last_observed_at, disk_identity_key
                ) VALUES (?, 3600, 'system-1', 'enclosure-1', ?, ?, 'temperature',
                          2, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        bucket_start,
                        slot,
                        f"slot-{slot}",
                        value_sum,
                        value_sum / 2 - 1,
                        value_sum / 2 + 1,
                        value_sum / 2 + 1,
                        (
                            datetime.fromisoformat(bucket_start) + timedelta(minutes=30)
                        ).isoformat(),
                        disk_identity_key,
                    )
                    for slot, bucket_start, value_sum, disk_identity_key in rows
                ],
            )

    @staticmethod
    def _create_database(
        path: Path,
        events: list[tuple[int, str]],
        samples: list[tuple[int, str, int]] = [],
    ) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.executescript(SCHEMA)
            for event_id, observed_at in events:
                connection.execute(
                    """
                    INSERT INTO slot_events (
                        id, observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (event_id, observed_at, "system-1", "enclosure-1", 1, "slot-1", "state_change", "{}"),
                )
            for sample_id, observed_at, value in samples:
                connection.execute(
                    """
                    INSERT INTO metric_samples (
                        id, observed_at, system_id, enclosure_key, slot, slot_label, metric_name, value_integer
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sample_id, observed_at, "system-1", "enclosure-1", 1, "slot-1", "temperature", value),
                )


class HistorySystemSummaryLayoutContractTests(unittest.TestCase):
    """Both storage layouts answer ``list_history_system_summaries`` alike (#1082).

    The admin page reads only ``total_rows`` from these summaries, so a layout
    that omits a field shows every system as having no history.
    """

    CUTOFF = "2025-01-02T00:00:00+00:00"
    SYSTEMS = (
        ("system-a", "Alpha Shelf"),
        ("system-b", "Bravo Shelf"),
        ("system-c", "Charlie Shelf"),  # removed system: sealed history only
    )

    def _populate(self, path: Path) -> None:
        HistoryStore(str(path), recover_unreadable_database=False)
        old, new = "2025-01-01T06:00:00+00:00", "2025-01-03T06:00:00+00:00"
        rows = {
            # system_id: (current slots, (old, new) events, samples, rollups)
            "system-a": (2, (3, 2), (4, 1), (2, 1)),
            "system-b": (1, (1, 1), (0, 2), (1, 0)),
            "system-c": (0, (2, 0), (1, 0), (1, 0)),
        }
        labels = dict(self.SYSTEMS)
        with closing(sqlite3.connect(path)) as connection, connection:
            for system_id, (slots, events, samples, rollups) in rows.items():
                label = labels[system_id]
                for slot in range(1, slots + 1):
                    connection.execute(
                        """INSERT INTO slot_state_current (
                            system_id, system_label, enclosure_key, slot, slot_label,
                            present, identify_active, last_seen_at
                        ) VALUES (?, ?, 'enclosure-1', ?, ?, 1, 0, ?)""",
                        (system_id, label, slot, f"slot-{slot}", new),
                    )
                for observed_at, count in zip((old, new), events):
                    connection.executemany(
                        """INSERT INTO slot_events (
                            observed_at, system_id, system_label, enclosure_key, slot,
                            slot_label, event_type, details_json
                        ) VALUES (?, ?, ?, 'enclosure-1', 1, 'slot-1', 'state', '{}')""",
                        [(observed_at, system_id, label)] * count,
                    )
                for observed_at, count in zip((old, new), samples):
                    connection.executemany(
                        """INSERT INTO metric_samples (
                            observed_at, system_id, system_label, enclosure_key, slot,
                            slot_label, metric_name, value_integer, disk_identity_key
                        ) VALUES (?, ?, ?, 'enclosure-1', 1, 'slot-1', 'temperature', 30, 'disk-a')""",
                        [(observed_at, system_id, label)] * count,
                    )
                for bucket_day, count in zip(("2025-01-01", "2025-01-03"), rollups):
                    connection.executemany(
                        """INSERT INTO metric_rollups (
                            bucket_start, bucket_seconds, system_id, system_label,
                            enclosure_key, slot, slot_label, metric_name, sample_count,
                            value_sum, value_min, value_max, last_value,
                            last_observed_at, disk_identity_key
                        ) VALUES (?, 3600, ?, ?, 'enclosure-1', 1, 'slot-1',
                                  'temperature', 1, 30, 30, 30, 30, ?, 'disk-a')""",
                        [
                            (f"{bucket_day}T{hour:02d}:00:00+00:00", system_id, label,
                             f"{bucket_day}T{hour:02d}:30:00+00:00")
                            for hour in range(count)
                        ],
                    )

    def _segmented_root(self, root: Path, source: Path) -> tuple[Path, Path, Path]:
        """Seal pre-cutoff rows into one segment and keep the rest in the hot DB."""
        from history_service.segment_sealer import HISTORY_TABLE_TIMESTAMPS, seal_history_segment

        sealed = seal_history_segment(
            source=source, output_directory=root / "segments",
            segment_id="segment-0001", cutoff=self.CUTOFF, key_id="synthetic-key",
        )
        segment = Path(sealed["path"])
        hot = root / "hot.sqlite3"
        hot.write_bytes(source.read_bytes())
        with closing(sqlite3.connect(hot)) as connection, connection:
            for table_name, column in HISTORY_TABLE_TIMESTAMPS.items():
                connection.execute(
                    f"DELETE FROM {table_name} WHERE julianday({column}) < julianday(?)",
                    (self.CUTOFF,),
                )
        catalog = segment.parent / "catalog.json"  # entries name files beside it
        _write_covering_catalog(catalog, [segment])
        return hot, segment, catalog

    @staticmethod
    def _by_system(summaries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        by_system = {summary["system_id"]: summary for summary in summaries}
        assert len(by_system) == len(summaries), summaries
        return by_system

    def test_archived_name_follows_observation_time_not_catalog_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hot, newer, older = (root / name for name in ("hot.sqlite3", "segment-0001.sqlite3", "segment-0002.sqlite3"))
            _populate_history_source(hot, first_id=3)
            _populate_history_source(newer, first_id=2, events=("2025-01-02T00:00:00+00:00",))
            _populate_history_source(older, first_id=1, events=("2025-01-01T00:00:00+00:00",))
            for path, label in ((newer, "Current"), (older, "Old")):
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("UPDATE slot_events SET system_label=?", (label,))
            catalog = root / "catalog.json"
            _write_covering_catalog(catalog, [newer, older])
            store = HistoryStore(str(hot), initialize=False, segment_catalog_path=catalog)
            self.assertEqual(store.list_history_system_summaries()[0]["system_label"], "Current")

    def test_current_name_wins_over_an_older_segment_after_rename(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.sqlite3"
            self._populate(source)
            hot, _, catalog = self._segmented_root(root, source)
            store = HistoryStore(str(hot), initialize=False, segment_catalog_path=catalog)
            before = self._by_system(store.list_history_system_summaries())["system-a"]
            with closing(sqlite3.connect(hot)) as connection, connection:
                connection.execute("UPDATE slot_state_current SET system_label='A new name' WHERE system_id='system-a'")
            after = self._by_system(store.list_history_system_summaries())["system-a"]
            self.assertEqual(after, {**before, "system_label": "A new name"})

    def test_removed_system_name_uses_newest_hot_table_time(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.sqlite3"
            self._populate(source)
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("INSERT INTO slot_events (observed_at, system_id, system_label, enclosure_key, slot, slot_label, event_type, details_json) VALUES ('2025-01-03T06:00:00+00:00', 'removed', 'Zebra Old', 'enclosure-1', 1, 'slot-1', 'state', '{}')")
                db.execute("INSERT INTO metric_samples (observed_at, system_id, system_label, enclosure_key, slot, slot_label, metric_name, value_integer, disk_identity_key) VALUES ('2025-01-04T06:00:00+00:00', 'removed', 'Alpha New', 'enclosure-1', 1, 'slot-1', 'temperature', 30, 'disk-a')")
            hot, _, catalog = self._segmented_root(root, source)
            expected = self._by_system(HistoryStore(str(source), initialize=False).list_history_system_summaries())["removed"]
            segmented = HistoryStore(str(hot), initialize=False, segment_catalog_path=catalog)
            self.assertEqual((expected["system_label"], self._by_system(segmented.list_history_system_summaries())["removed"], self._by_system(segmented._segmented_reader().list_history_system_summaries())["removed"]), ("Alpha New", expected, expected))

    def test_segmented_and_unsegmented_summaries_have_the_same_shape_and_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.sqlite3"
            self._populate(source)
            hot, segment, catalog = self._segmented_root(root, source)
            unsegmented = HistoryStore(str(source), initialize=False, recover_unreadable_database=False)
            segmented = HistoryStore(
                str(hot), initialize=False, recover_unreadable_database=False,
                segment_catalog_path=catalog,
            )
            # Sanity: the segmented root really splits history across files.
            with closing(sqlite3.connect(segment)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM slot_events").fetchone()[0], 6)
            with closing(sqlite3.connect(hot)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM slot_events").fetchone()[0], 3)

            expected = self._by_system(unsegmented.list_history_system_summaries())
            self.assertEqual(
                {system_id: summary["total_rows"] for system_id, summary in expected.items()},
                {"system-a": 15, "system-b": 6, "system-c": 4},
            )
            # The second segmented read reuses the authenticated segment rows.
            for attempt in ("fresh", "cached"):
                with self.subTest(attempt=attempt):
                    actual = self._by_system(segmented.list_history_system_summaries())
                    self.assertEqual(actual.keys(), expected.keys())
                    for system_id, summary in expected.items():
                        self.assertEqual(sorted(actual[system_id]), sorted(summary), system_id)
                        self.assertEqual(actual[system_id], summary, system_id)
                    reader = segmented._segment_reader_cache
                    assert reader is not None
                    self.assertIn(segment.absolute(), {Path(path).absolute() for path in reader._segment_system_summaries})

            excluded = ["system-a", "system-b"]
            self.assertEqual(
                segmented.list_history_system_summaries(excluded),
                unsegmented.list_history_system_summaries(excluded),
            )


class HotSummaryCountCacheTests(unittest.TestCase):
    """The orphaned-history preview keeps hot counts current without full rescans (#664).

    Every check compares the cached path with the full ``GROUP BY`` query the
    store used before, on the same database, after each kind of change the
    hot database sees.
    """

    SYSTEMS = (
        ("system-a", "Alpha Shelf"),
        ("system-b", "Bravo Shelf"),
        ("system-c", None),
        (" system-d ", "Delta Shelf"),  # stripped after grouping, like the full query
        ("   ", "Blank"),  # blank after stripping: dropped
    )

    @staticmethod
    def _create(path: Path) -> HistoryStore:
        # Initialisation seeds history_table_counts, as on every real install.
        return HistoryStore(str(path), recover_unreadable_database=False)

    def _append(self, path: Path, *, events: int, samples: int, rollups: int = 0, start: int = 0,
                label_suffix: str = "") -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("PRAGMA synchronous=OFF")
            connection.executemany(
                """INSERT INTO slot_events (
                    observed_at, system_id, system_label, enclosure_key, slot, slot_label,
                    event_type, details_json
                ) VALUES ('2026-01-01T00:00:00+00:00', ?, ?, 'enclosure-1', ?, 'slot', 'state', '{}')""",
                [
                    (system_id, label and label + label_suffix, index % 24)
                    for index in range(events)
                    for system_id, label in (self.SYSTEMS[(start + index) % len(self.SYSTEMS)],)
                ],
            )
            connection.executemany(
                """INSERT INTO metric_samples (
                    observed_at, system_id, system_label, enclosure_key, slot, slot_label,
                    metric_name, value_integer, disk_identity_key
                ) VALUES ('2026-01-01T00:00:00+00:00', ?, ?, 'enclosure-1', ?, 'slot',
                          'temperature', 30, 'disk-a')""",
                [
                    (system_id, label and label + label_suffix, index % 24)
                    for index in range(samples)
                    for system_id, label in (self.SYSTEMS[(start + index * 7) % len(self.SYSTEMS)],)
                ],
            )
            connection.executemany(
                """INSERT INTO metric_rollups (
                    bucket_start, bucket_seconds, system_id, system_label, enclosure_key, slot,
                    slot_label, metric_name, sample_count, value_sum, value_min, value_max,
                    last_value, last_observed_at, disk_identity_key
                ) VALUES (?, 3600, ?, ?, 'enclosure-1', 1, 'slot', 'temperature', 1, 30, 30, 30,
                          30, '2026-01-01T00:00:00+00:00', 'disk-a')""",
                [
                    (f"bucket-{start}-{index}", system_id, label)
                    for index in range(rollups)
                    for system_id, label in (self.SYSTEMS[index % len(self.SYSTEMS)],)
                ],
            )

    @staticmethod
    def _full_summaries(path: Path, excludes: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        """The pre-#664 answer: one full GROUP BY over every table."""
        with closing(sqlite3.connect(path)) as connection:
            connection.row_factory = sqlite3.Row
            return HistoryStore._list_history_system_summaries(connection, exclude_system_ids=excludes)

    def _assert_equivalent(self, store: HistoryStore, path: Path, step: str) -> None:
        for excludes in ((), ("system-a",), ("system-b", " system-d ")):
            with self.subTest(step=step, excludes=excludes):
                # The store strips exclusions before the full query, as before.
                normalized = tuple(sorted({system_id.strip() for system_id in excludes}))
                self.assertEqual(
                    store.list_history_system_summaries(list(excludes)),
                    self._full_summaries(path, normalized),
                )

    def test_restored_fractional_ids_use_full_counts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            counts = self._create(path)._hot_summary_counts
            with closing(sqlite3.connect(path)) as db:
                db.execute("DROP TABLE slot_events")
                db.execute("CREATE TABLE slot_events(id REAL PRIMARY KEY, system_id TEXT, system_label TEXT, observed_at TEXT)")
                for action in ("insert", "delete"):
                    db.execute(f"CREATE TRIGGER count_slot_events_{action} AFTER {action} ON slot_events "
                               "BEGIN SELECT 1; END")
                db.execute("INSERT INTO slot_events VALUES (0.5, 'system-a', 'Shelf', '2026-01-01T12:00:00+00:00')")
                db.execute("UPDATE history_table_counts SET row_count=1 WHERE table_name='slot_events'")
                db.set_progress_handler(lambda: 1, 10000)  # Bound a repeated seek, too.
                result = counts.table_counts(db, path, opened_identity=counts.file_identity(path))
                self.assertEqual(result["slot_events"], {"system-a": (1, "Shelf", 2461042.0)})

    def test_cached_counts_equal_full_counts_through_every_kind_of_change(self) -> None:
        from history_service.hot_summary_counts import HotSystemSummaryCounts

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = self._create(path)
            counts = HotSystemSummaryCounts(chunk_bits=6)  # many small chunks
            store._hot_summary_counts = counts
            self._assert_equivalent(store, path, "empty")
            self._append(path, events=300, samples=900, rollups=40)
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute(
                    """INSERT INTO slot_state_current (
                        system_id, system_label, enclosure_key, slot, slot_label,
                        present, identify_active, last_seen_at
                    ) VALUES ('system-e', 'Echo Shelf', 'enclosure-1', 1, 'slot', 1, 0,
                              '2026-01-01T00:00:00+00:00')"""
                )
            self._assert_equivalent(store, path, "first build")
            builds = counts.full_counts

            # Collector appends, including a relabelled system whose new label sorts higher.
            self._append(path, events=40, samples=130, start=3, label_suffix=" (renamed)")
            self._assert_equivalent(store, path, "append")
            # Retention removes the oldest rows; only the chunks it touched are recounted.
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("DELETE FROM metric_samples WHERE id <= 200")
                connection.execute("DELETE FROM slot_events WHERE id <= 75")
            recounts = counts.chunk_recounts
            self._assert_equivalent(store, path, "prefix retention")
            self.assertGreater(counts.chunk_recounts, recounts)
            # Deletions scattered through the table, and a whole system removed
            # by another process.
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("DELETE FROM metric_samples WHERE id % 11 = 0")
                connection.execute("DELETE FROM slot_events WHERE system_id = 'system-b'")
            self._assert_equivalent(store, path, "scattered deletes")
            # Rollups and current slots are rewritten in place and counted in full.
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("UPDATE metric_rollups SET system_label = 'Zulu' WHERE system_id = 'system-c'")
                connection.execute("DELETE FROM slot_state_current")
            self._assert_equivalent(store, path, "in-place rollup label")
            # Deleting everything, then appending again.
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("DELETE FROM metric_samples")
            self._assert_equivalent(store, path, "emptied samples")
            self._append(path, events=5, samples=70, start=1)
            self._assert_equivalent(store, path, "refilled")
            # None of those steps needed another full build of the append-only tables.
            # 6 steps x 3 exclusion variants: only the two in-place tables were
            # re-read in full each time, never the append-only ones.
            self.assertEqual(counts.full_counts - builds, 6 * 3 * 2)

            # Adoption rewrites ids and labels in place; the store drops the cache.
            store.adopt_system_history("system-a", "system-f", target_system_label="Foxtrot Shelf")
            self._assert_equivalent(store, path, "adoption")
            store.purge_orphaned_history(["system-f", "system-c"])
            self._assert_equivalent(store, path, "purge")

    def test_counter_that_disagrees_is_never_trusted(self) -> None:
        from history_service.hot_summary_counts import HotSystemSummaryCounts

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = self._create(path)
            store._hot_summary_counts = HotSystemSummaryCounts(chunk_bits=6)
            self._append(path, events=50, samples=200)
            self._assert_equivalent(store, path, "built")
            # An edited or restored counter can say anything (#1093). Rows
            # deleted while the counter overstates the table by the same amount
            # must not pass as unchanged.
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("DROP TRIGGER count_metric_samples_delete")
                connection.execute("DELETE FROM metric_samples WHERE id IN (17, 90, 150)")
            self._assert_equivalent(store, path, "counter left stale")
            # A file whose counter is wrong from the start is counted exactly every time.
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("UPDATE history_table_counts SET row_count = 7 WHERE table_name = 'slot_events'")
            fresh = self._create(path)
            for attempt in range(2):
                self._assert_equivalent(fresh, path, f"wrong counter {attempt}")
            # Restoring an older backup in place keeps the inode, but its
            # AUTOINCREMENT sequence went backwards, so the cache is rebuilt.
            store._hot_summary_counts.clear()
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("UPDATE history_table_counts SET row_count = "
                                   "(SELECT COUNT(*) FROM slot_events) WHERE table_name = 'slot_events'")
            self._assert_equivalent(store, path, "rebuilt")
            older = Path(directory) / "older.sqlite3"
            self._create(older)
            self._append(older, events=10, samples=20, start=2)
            with closing(sqlite3.connect(older)) as source, closing(sqlite3.connect(path)) as target:
                source.backup(target)
            self._assert_equivalent(store, path, "restored in place")
            # A replaced file is a new inode.
            newer = Path(directory) / "newer.sqlite3"
            self._create(newer)
            self._append(newer, events=3, samples=4, start=4)
            newer.replace(path)
            self._assert_equivalent(store, path, "replaced file")

    def test_sparse_ids_cost_queries_per_live_chunk_not_per_id_span(self) -> None:
        # A restored or edited file can hold ids far apart; building the cache
        # must not walk every empty chunk between them.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = self._create(path)
            self._append(path, events=2, samples=2)
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("UPDATE metric_samples SET id = 1 << 44 WHERE id = 2")
                connection.execute("UPDATE slot_events SET id = 1 << 40 WHERE id = 2")
            statements: list[str] = []
            original_connect = sqlite3.connect

            class BudgetConnection(sqlite3.Connection):
                def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
                    # A regressed empty-chunk walk must fail promptly, not run
                    # billions of queries or retain an unbounded trace in CI.
                    if sql == "ROLLBACK":
                        return super().execute(sql, parameters)
                    if len(statements) >= 200:
                        raise AssertionError("sparse cache build exceeded 200 SQL statements")
                    statements.append(sql)
                    return super().execute(sql, parameters)

            def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
                return original_connect(*args, **kwargs, factory=BudgetConnection)

            with patch("history_service.store.sqlite3.connect", side_effect=connect):
                self.assertEqual(store.list_history_system_summaries(), self._full_summaries(path))
            self.assertLess(len(statements), 200, f"{len(statements)} statements for sparse ids")

    def _append_sparse_chunks(self, path: Path, *, start: int, rows: int) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            for table in ("slot_events", "metric_samples"):
                columns, values = (
                    ("event_type, details_json", "'state', '{}'") if table == "slot_events"
                    else ("metric_name, value_integer, disk_identity_key", "'temperature', 30, 'disk-a'")
                )
                connection.executemany(
                    f"""INSERT INTO {table} (
                        id, observed_at, system_id, system_label, enclosure_key, slot, slot_label,
                        {columns}
                    ) VALUES (?, '2026-01-01T00:00:00+00:00', ?, ?, 'enclosure-1', 1, 'slot', {values})""",
                    (((index << 14) + 1, *self.SYSTEMS[index % len(self.SYSTEMS)])
                     for index in range(start, start + rows)),
                )

    def _assert_cache_bounded(self, store: HistoryStore) -> None:
        # This counts retained objects, not process RSS or allocations. Include
        # labels and dictionary/tuple overhead so long imported text cannot hide
        # behind the chunk-entry limit. Shared objects are counted conservatively.
        import sys

        for cache in store._hot_summary_counts._tables.values():
            self.assertLessEqual(len(cache.chunks), 256, "too many retained live chunks")
            entries = sum(len(counts) for counts in cache.chunks.values())
            self.assertLessEqual(entries, 8192, "too many retained per-system entries")
            size = sys.getsizeof(cache.chunks)
            for chunk, counts in cache.chunks.items():
                size += sys.getsizeof(chunk) + sys.getsizeof(counts)
                for system_id, value in counts.items():
                    size += sys.getsizeof(system_id) + sys.getsizeof(value)
                    size += sum(sys.getsizeof(part) for part in value)
            self.assertLessEqual(size, 2 * 1024 * 1024, "retained cache exceeded two MiB")

    def test_sparse_live_chunks_over_cap_use_exact_uncached_counts(self) -> None:
        for segmented in (False, True):
            with self.subTest(segmented=segmented), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "history.sqlite3"
                store = self._create(path)
                self._append_sparse_chunks(path, start=0, rows=4096)
                reader = SegmentedHistoryReader(hot_path=path)
                with patch.object(store, "_segmented_reader", return_value=reader if segmented else None):
                    for attempt in range(2):
                        if segmented:
                            for excludes in ((), ("system-a",)):
                                expected = SegmentedHistoryReader(hot_path=path).list_history_system_summaries(
                                    exclude_system_ids=excludes,
                                )
                                self.assertEqual(store.list_history_system_summaries(list(excludes)), expected)
                        else:
                            self._assert_equivalent(store, path, f"over cap {attempt}")
                        self._assert_cache_bounded(store)
                    self.assertFalse(store._hot_summary_counts._tables)

    def test_incremental_sparse_append_over_cap_drops_existing_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = self._create(path)
            self._append_sparse_chunks(path, start=0, rows=256)
            self._assert_equivalent(store, path, "exactly at chunk cap")
            self.assertEqual([len(cache.chunks) for cache in store._hot_summary_counts._tables.values()],
                             [256, 256])
            self._assert_cache_bounded(store)
            self._append_sparse_chunks(path, start=256, rows=3840)
            self._assert_equivalent(store, path, "incremental admission over cap")
            self._assert_cache_bounded(store)
            self.assertFalse(store._hot_summary_counts._tables)
            # Retention may make the file cacheable again; admission is not a
            # permanent negative cache and must keep exact counts and labels.
            with closing(sqlite3.connect(path)) as connection, connection:
                for table in ("slot_events", "metric_samples"):
                    connection.execute(f"DELETE FROM {table} WHERE id >= ?", (256 << 14,))
            self._assert_equivalent(store, path, "retained back under cap")
            self.assertEqual(len(store._hot_summary_counts._tables), 2)
            self._assert_cache_bounded(store)

    def test_per_system_entry_cap_applies_inside_one_live_chunk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = self._create(path)
            self._append(path, events=8192, samples=8192)

            def unique_systems() -> None:
                with closing(sqlite3.connect(path)) as connection, connection:
                    for table in ("slot_events", "metric_samples"):
                        connection.execute(f"UPDATE {table} SET system_id = 'system-' || id, system_label = NULL")

            unique_systems()
            self.assertEqual(store.list_history_system_summaries(), self._full_summaries(path))
            self._assert_cache_bounded(store)
            self.assertEqual(len(store._hot_summary_counts._tables), 2)
            self._append(path, events=1, samples=1)
            unique_systems()
            for attempt in range(2):
                self.assertEqual(store.list_history_system_summaries(), self._full_summaries(path))
                self._assert_cache_bounded(store)
                self.assertFalse(store._hot_summary_counts._tables)

    def test_long_labels_cannot_bypass_cache_byte_budget(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = self._create(path)
            self._append_sparse_chunks(path, start=0, rows=1)
            self._assert_equivalent(store, path, "warm before oversized label")
            self._append_sparse_chunks(path, start=1, rows=1)
            with closing(sqlite3.connect(path)) as connection, connection:
                for table in ("slot_events", "metric_samples"):
                    connection.execute(f"UPDATE {table} SET system_label = ? WHERE id > 1", ("z" * (2 * 1024 * 1024),))
            self._assert_equivalent(store, path, "oversized appended label")
            self._assert_cache_bounded(store)
            self.assertFalse(store._hot_summary_counts._tables)
            self._assert_equivalent(store, path, "oversized label cold fallback")
            self._assert_cache_bounded(store)
            self.assertFalse(store._hot_summary_counts._tables)

    def test_restore_after_connection_open_does_not_cache_old_rows_as_new_file(self) -> None:
        # A read opened before a restore may finish on the old SQLite snapshot.
        # It must not publish those counts under the replacement file's inode.
        for segmented in (False, True):
            with self.subTest(segmented=segmented), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                path, backup = root / "hot.sqlite3", root / "backup.sqlite3"
                store = self._create(path)
                self._append(path, events=30, samples=90)
                self._create(backup)
                self._append(backup, events=30, samples=90)
                with closing(sqlite3.connect(backup)) as connection, connection:
                    for table in ("slot_events", "metric_samples"):
                        connection.execute(f"UPDATE {table} SET system_id = 'restored-system', system_label = 'Restored'")
                reader = SegmentedHistoryReader(hot_path=path)
                read = reader.list_history_system_summaries if segmented else lambda: self._full_summaries(path)
                expected = read()
                original_counts = store._hot_summary_counts.table_counts
                restored = False

                def restore_during_read(connection: sqlite3.Connection, *args: Any, **kwargs: Any) -> Any:
                    nonlocal restored
                    if not restored:
                        connection.execute("BEGIN")
                        connection.execute("SELECT COUNT(*) FROM slot_events").fetchone()
                        store.restore_backup(backup)
                        restored = True
                    return original_counts(connection, *args, **kwargs)

                with patch.object(store, "_segmented_reader", return_value=reader if segmented else None):
                    with patch.object(store._hot_summary_counts, "table_counts", side_effect=restore_during_read):
                        self.assertEqual(store.list_history_system_summaries(), expected)
                    self.assertTrue(restored)
                    expected = read()
                    self.assertEqual(store.list_history_system_summaries(), expected)
                    self.assertEqual(store.list_history_system_summaries(), expected)

    def test_concurrent_append_and_retention_share_one_read_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = self._create(path)
            self._append(path, events=40, samples=120)
            before = self._full_summaries(path)
            counts = store._hot_summary_counts
            original_incremental = counts._incremental
            changed = False

            def write_between_tables(*args: Any, **kwargs: Any) -> Any:
                nonlocal changed
                result = original_incremental(*args, **kwargs)
                if not changed:
                    self._append(path, events=10, samples=30, start=3, label_suffix=" new")
                    with closing(sqlite3.connect(path)) as writer, writer:
                        writer.execute("DELETE FROM slot_events WHERE id <= 12")
                        writer.execute("DELETE FROM metric_samples WHERE id <= 36")
                    changed = True
                return result

            # The writer commits between the two cached-table queries, while
            # the first query has already pinned the request's read snapshot.
            with patch.object(counts, "_incremental", side_effect=write_between_tables):
                self.assertEqual(store.list_history_system_summaries(), before)
            self.assertTrue(changed)
            self._assert_equivalent(store, path, "writer committed during scan")

    def test_segmented_hot_counts_match_the_uncached_reader(self) -> None:
        from history_service.segment_sealer import seal_history_segment

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.sqlite3"
            self._create(source)
            with closing(sqlite3.connect(source)) as connection, connection:
                connection.execute(
                    """INSERT INTO slot_events (
                        observed_at, system_id, system_label, enclosure_key, slot, slot_label,
                        event_type, details_json
                    ) VALUES ('2025-01-01T00:00:00+00:00', 'system-old', 'Old Shelf', 'enclosure-1',
                              1, 'slot', 'state', '{}')"""
                )
            sealed = seal_history_segment(
                source=source, output_directory=root / "segments", segment_id="segment-0001",
                cutoff="2025-06-01T00:00:00+00:00", key_id="synthetic-key",
            )
            catalog = root / "segments" / "catalog.json"
            _write_covering_catalog(catalog, [Path(sealed["path"])])
            hot = root / "hot.sqlite3"
            self._create(hot)
            store = HistoryStore(
                str(hot), initialize=False, recover_unreadable_database=False, segment_catalog_path=catalog,
            )

            def uncached() -> list[dict[str, Any]]:
                return SegmentedHistoryReader.from_catalog(
                    hot_path=hot, catalog_path=catalog,
                ).list_history_system_summaries()

            for step in range(4):
                if step:
                    self._append(hot, events=20 * step, samples=60 * step, rollups=step, start=step,
                                 label_suffix=f" v{step}")
                if step == 3:
                    with closing(sqlite3.connect(hot)) as connection, connection:
                        connection.execute("DELETE FROM metric_samples WHERE id <= 40")
                with self.subTest(step=step):
                    self.assertEqual(store.list_history_system_summaries(), uncached())
                    self.assertEqual(
                        store.list_history_system_summaries(["system-a"]),
                        [summary for summary in uncached() if summary["system_id"] != "system-a"],
                    )


class HotSummaryCountPerformanceTests(unittest.TestCase):
    """A repeated orphaned-history preview does not recount the hot database (#664).

    Work is measured in SQLite VM instructions, which is deterministic, so the
    bound holds on slow CI runners too.
    """

    SAMPLES = 120_000

    @staticmethod
    def _vm_work(run: Any) -> tuple[Any, int]:
        work = 0
        original_connect = sqlite3.connect

        def progress() -> int:
            nonlocal work
            work += 1_000
            # Bound a regressed scan's work too, not just the fixture size.
            return int(work > 5_000_000)

        def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            connection = original_connect(*args, **kwargs)
            connection.set_progress_handler(progress, 1_000)
            return connection

        with patch("history_service.store.sqlite3.connect", side_effect=connect):
            result = run()
        return result, work

    def test_warm_preview_reads_only_new_and_retained_edge_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = HistoryStore(str(path), recover_unreadable_database=False)
            systems = [(f"system-{index}", f"Shelf {index}") for index in range(6)]
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("PRAGMA synchronous=OFF")
                connection.executemany(
                    """INSERT INTO metric_samples (
                        observed_at, system_id, system_label, enclosure_key, slot, slot_label,
                        metric_name, value_integer, serial, disk_identity_key
                    ) VALUES ('2026-01-01T00:00:00+00:00', ?, ?, 'enclosure-1', ?, 'slot',
                              'temperature', 30, 'SYNTHETIC', 'disk-a')""",
                    ((*systems[index % 6], index % 60) for index in range(self.SAMPLES)),
                )
                connection.executemany(
                    """INSERT INTO slot_events (
                        observed_at, system_id, system_label, enclosure_key, slot, slot_label,
                        event_type, details_json
                    ) VALUES ('2026-01-01T00:00:00+00:00', ?, ?, 'enclosure-1', ?, 'slot', 'state', '{}')""",
                    ((*systems[index % 6], index % 60) for index in range(self.SAMPLES // 8)),
                )

            def full() -> list[dict[str, Any]]:
                with closing(sqlite3.connect(path)) as connection:
                    connection.row_factory = sqlite3.Row
                    return HistoryStore._list_history_system_summaries(connection)

            expected, full_work = self._vm_work(full)
            first, _first_work = self._vm_work(store.list_history_system_summaries)
            self.assertEqual(first, expected)

            # A collector tick: a few new rows.
            def collector_tick(start: int, rows: int) -> None:
                with closing(sqlite3.connect(path)) as connection, connection:
                    connection.executemany(
                        """INSERT INTO metric_samples (
                            observed_at, system_id, system_label, enclosure_key, slot, slot_label,
                            metric_name, value_integer, disk_identity_key
                        ) VALUES ('2026-01-02T00:00:00+00:00', ?, ?, 'enclosure-1', 1, 'slot',
                                  'temperature', 31, 'disk-a')""",
                        (systems[(start + index) % 6] for index in range(rows)),
                    )

            collector_tick(0, 240)
            warm, warm_work = self._vm_work(store.list_history_system_summaries)
            self.assertEqual(warm, self._vm_work(full)[0])
            self.assertLess(
                warm_work * 20, full_work,
                f"warm preview work {warm_work} vs full count {full_work}: the hot database was recounted",
            )

            # A retention pass removes the oldest rows; only the edge chunk is reread.
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("DELETE FROM metric_samples WHERE id <= 5000")
            collector_tick(3, 240)
            retained, retained_work = self._vm_work(store.list_history_system_summaries)
            self.assertEqual(retained, self._vm_work(full)[0])
            self.assertLess(
                retained_work * 4, full_work,
                f"post-retention preview work {retained_work} vs full count {full_work}",
            )
