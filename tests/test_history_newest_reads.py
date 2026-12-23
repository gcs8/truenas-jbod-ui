"""A limited read of segmented History returns the newest rows in any file order (#2043)."""

from __future__ import annotations

import itertools
import random
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from history_service.segment_reader import SegmentedHistoryReader
from history_service.store import SCHEMA, HistoryStore
from tests.test_segmented_history_reader import _write_covering_catalog

NOW = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
SYSTEM, ENCLOSURE = "system-1", "enclosure-1"


def hours_ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


def day_start(days_ago: int) -> str:
    return (NOW - timedelta(days=days_ago)).replace(hour=0).isoformat()


def write_rows(path: Path, rows: list[tuple[Any, ...]]) -> None:
    """Rows are ("event"|"sample", id, slot, time, value) or ("rollup", seconds, slot, time, value)."""
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA synchronous = OFF")  # throwaway files
        connection.executescript(SCHEMA)
        for kind, number, slot, at, value in rows:
            if kind == "event":
                connection.execute(
                    "INSERT INTO slot_events (id, observed_at, system_id, enclosure_key, slot, slot_label,"
                    " event_type, details_json) VALUES (?, ?, ?, ?, ?, 'bay', 'state', '{}')",
                    (number, at, SYSTEM, ENCLOSURE, slot),
                )
            elif kind == "sample":
                connection.execute(
                    "INSERT INTO metric_samples (id, observed_at, system_id, enclosure_key, slot, slot_label,"
                    " metric_name, value_integer) VALUES (?, ?, ?, ?, ?, 'bay', 'temperature_c', ?)",
                    (number, at, SYSTEM, ENCLOSURE, slot, value),
                )
            else:
                connection.execute(
                    "INSERT INTO metric_rollups (bucket_start, bucket_seconds, system_id, enclosure_key, slot,"
                    " slot_label, metric_name, sample_count, value_sum, value_min, value_max, last_value,"
                    " last_observed_at) VALUES (?, ?, ?, ?, ?, 'bay', 'temperature_c', 1, ?, ?, ?, ?, ?)",
                    (at, number, SYSTEM, ENCLOSURE, slot, value, value, value, value, at),
                )


def segmented_reader(root: Path, hot: list[Any], sealed: list[list[Any]]) -> SegmentedHistoryReader:
    write_rows(root / "hot.sqlite3", hot)
    segments = [root / f"segment-{index:04d}.sqlite3" for index in range(1, len(sealed) + 1)]
    for path, rows in zip(segments, sealed, strict=True):
        write_rows(path, rows)
    _write_covering_catalog(root / "catalog.json", segments)
    return SegmentedHistoryReader.from_catalog(hot_path=root / "hot.sqlite3", catalog_path=root / "catalog.json")


def read(source: Any, *, event_limit: int, metric_limit: int, slots: list[int]) -> dict[int, Any]:
    histories = source.list_scope_history(
        SYSTEM, ENCLOSURE, slots=slots, event_limit=event_limit,
        metric_limits={"temperature_c": metric_limit}, since=hours_ago(24 * 60),
    )
    return {
        slot: (
            [row["id"] for row in history["events"]],
            [
                (row["observed_at"], row["value"], row.get("sample_count"), row.get("rollup_seconds"))
                for row in history["metrics"]["temperature_c"]
            ],
        )
        for slot, history in histories.items()
    }


class NewestSegmentedReadTests(unittest.TestCase):
    def test_newest_rows_win_over_an_older_hot_row_in_every_file_order(self) -> None:
        # Two sealed files whose ranges overlap, and a hot file that holds an older row.
        for kind, number in (("sample", None), ("rollup", 3600), ("rollup", 86400)):
            times = {"hot": [300], "a": [50, 200], "b": [100, 250]}
            files = {
                name: [
                    row
                    for index, hours in enumerate(hours_list)
                    for row in (
                        ("event", first + index, 0, hours_ago(hours), None),
                        (kind, number or first + index, 0, hours_ago(hours), hours),
                    )
                ]
                for first, (name, hours_list) in zip((1, 11, 21), times.items(), strict=True)
            }
            for order in itertools.permutations(("a", "b")):
                with self.subTest(kind=kind, number=number, order=order), tempfile.TemporaryDirectory() as directory:
                    reader = segmented_reader(Path(directory), files["hot"], [files[name] for name in order])
                    for limit, expected in ((1, [50]), (2, [50, 100]), (4, [50, 100, 200, 250])):
                        events, samples = read(reader, event_limit=limit, metric_limit=limit, slots=[0])[0]
                        self.assertEqual(events, {1: [11], 2: [11, 21], 4: [11, 21, 12, 22]}[limit])
                        self.assertEqual([value for _at, value, _count, _seconds in samples], expected)

    def test_rows_spread_over_files_at_random_read_like_one_database(self) -> None:
        for seed in range(12):
            pick = random.Random(seed)
            rows: list[Any] = []
            for slot in (0, 1):
                for index, hours in enumerate(pick.sample(range(2, 240), 14)):
                    rows.append(("event", 1000 * slot + index + 1, slot, hours_ago(hours), None))
                for index, hours in enumerate(pick.sample(range(2, 96), pick.randint(0, 8))):
                    rows.append(("sample", 1000 * slot + index + 1, slot, hours_ago(hours), 20 + index))
                rows += [("rollup", 3600, slot, hours_ago(hours), 30 + hours) for hours in pick.sample(range(24, 240), 6)]
                rows += [("rollup", 86400, slot, day_start(days), 400 + days) for days in pick.sample(range(2, 30), 6)]
            files: list[list[Any]] = [[], [], [], []]
            whole = []
            for row in rows:
                parts = pick.sample(range(4), 2) if row[0] == "rollup" and pick.random() < 0.5 else [pick.randrange(4)]
                for part in parts:
                    files[part].append(row)
                whole.append((*row, len(parts)))
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "split").mkdir()
                reader = segmented_reader(root / "split", files[0], files[1:])
                write_rows(root / "whole.sqlite3", [row[:5] for row in whole])
                with closing(sqlite3.connect(root / "whole.sqlite3")) as connection, connection:
                    # A bucket sealed in two parts is one bucket with both counts.
                    connection.executemany(
                        "UPDATE metric_rollups SET sample_count = 2, value_sum = value_sum * 2"
                        " WHERE bucket_seconds = ? AND slot = ? AND bucket_start = ?",
                        [row[1:4] for row in whole if row[0] == "rollup" and row[5] == 2],
                    )
                store = HistoryStore(str(root / "whole.sqlite3"), recover_unreadable_database=False)
                for event_limit, metric_limit in ((0, 1), (1, 3), (5, 9), (12, 16), (20, 40)):
                    with self.subTest(seed=seed, event_limit=event_limit, metric_limit=metric_limit):
                        limits: dict[str, Any] = dict(event_limit=event_limit, metric_limit=metric_limit, slots=[0, 1])
                        self.assertEqual(read(reader, **limits), read(store, **limits))

    def test_only_files_that_can_still_win_are_opened(self) -> None:
        def rows(first: int, *hours: int) -> list[Any]:
            return [
                row
                for index, at in enumerate(hours)
                for row in (("event", first + index, 0, hours_ago(at), None),
                            ("sample", first + index, 0, hours_ago(at), at))
            ]

        # Oldest file listed last: catalog order alone would open it first.
        sealed = [rows(11, 10, 30), rows(21, 100, 120), rows(31, 200, 220)]
        for hot_hours, limit, opened in (
            ((2, 3), 2, ["hot"]),
            ((2, 30), 2, ["hot", "segment-0001"]),
            ((2, 3), 3, ["hot", "segment-0001"]),
            ((2, 3), 5, ["hot", "segment-0001", "segment-0002"]),
        ):
            with self.subTest(hot=hot_hours, limit=limit), tempfile.TemporaryDirectory() as directory:
                reader = segmented_reader(Path(directory), rows(1, *hot_hours), sealed)
                with patch.object(reader, "_query_connection", wraps=reader._query_connection) as query:
                    read(reader, event_limit=limit, metric_limit=limit, slots=[0])
                self.assertEqual([call.args[0].stem for call in query.call_args_list], opened)


if __name__ == "__main__":
    unittest.main()
