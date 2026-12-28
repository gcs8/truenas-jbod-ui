from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import sqlite3
import stat
import tempfile
import unittest
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from history_service.backup_archive.catalog import (
    CATALOG_SCHEMA_VERSION,
    ArtifactCatalog,
    ArtifactRecord,
    CatalogError,
)
from history_service.backup_archive.lifecycle import (
    ApplyResult,
    GroomingPlan,
    LifecycleManager,
    LocalBackupDirectory,
    RetentionRule,
    deletion_plan,
    local_target_resolver,
    reconcile,
)

NOW = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)


@dataclass(frozen=True, slots=True)
class FakeObject:
    name: str
    size: int
    modified: datetime | None = None


class FakeTarget:
    """In-memory stand-in for an ArchiveTarget (lane A's transport lands separately)."""

    provider = "filesystem"

    def __init__(self, names: dict[str, int] | None = None) -> None:
        self.objects: dict[str, int] = dict(names or {})
        self.deleted: list[str] = []
        self.fail_on: set[str] = set()

    def list(self, prefix: str = "") -> list[FakeObject]:
        return [FakeObject(name, size) for name, size in sorted(self.objects.items()) if name.startswith(prefix)]

    def delete(self, name: str) -> None:
        if name in self.fail_on:
            raise PermissionError("synthetic permission denied")
        if name not in self.objects:
            raise FileNotFoundError(name)
        del self.objects[name]
        self.deleted.append(name)


def catalog_matching_digest(record: ArtifactRecord, _target) -> tuple[int, str]:
    """Keeper readback stand-in for tests about apply() mechanics, not keeper checks (#1188)."""

    return record.size, record.sha256


def make_record(
    index: int,
    *,
    backup_class: str = "config",
    location: str = "local",
    age: timedelta | None = None,
    verified: bool = True,
    **extra,
) -> ArtifactRecord:
    created = NOW - (age if age is not None else timedelta(days=index))
    name = f"{backup_class}/{location}-{index:04d}.tar.zst"
    return ArtifactRecord(
        artifact_id=f"{backup_class}-{location}-{index:04d}",
        backup_class=backup_class,
        location=location,
        name=name,
        created_at=created,
        size=100 + index,
        sha256=hashlib.sha256(name.encode()).hexdigest(),
        verified=verified,
        contents=frozenset({"config_file"}),
        **extra,
    )


class CatalogCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "private"
        self.db_path = self.dir / "catalog.sqlite3"
        self.catalog = ArtifactCatalog(self.db_path)
        self.addCleanup(self.catalog.close)

    def add_series(self, count: int, **kwargs) -> list[ArtifactRecord]:
        return [self.catalog.add(make_record(i, **kwargs), now=NOW) for i in range(count)]


class ArtifactCatalogTests(CatalogCase):
    def test_database_is_private_wal_and_versioned(self) -> None:
        self.assertEqual(stat.S_IMODE(self.dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode) & 0o077, 0)
        self.assertEqual(self.catalog.schema_version(), CATALOG_SCHEMA_VERSION)
        connection = sqlite3.connect(self.db_path)
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(connection.execute("SELECT version FROM schema_version").fetchall(), [(1,)])

    def test_refuses_newer_schema_and_open_directory(self) -> None:
        self.catalog.close()
        connection = sqlite3.connect(self.db_path)
        connection.execute("UPDATE schema_version SET version = 99")
        connection.commit()
        connection.close()
        with self.assertRaisesRegex(CatalogError, "newer"):
            ArtifactCatalog(self.db_path)
        open_dir = Path(self._tmp.name) / "open"
        open_dir.mkdir(mode=0o777)
        os.chmod(open_dir, 0o777)
        with self.assertRaisesRegex(CatalogError, "private directory"):
            ArtifactCatalog(open_dir / "catalog.sqlite3")

    def test_refuses_symlinked_database(self) -> None:
        link = self.dir / "link.sqlite3"
        link.symlink_to(self.db_path)
        with self.assertRaisesRegex(CatalogError, "private regular file"):
            ArtifactCatalog(link)

    def test_add_get_list_roundtrip_survives_reopen(self) -> None:
        record = make_record(1, change_ids=("chg-1", "chg-2"))
        self.catalog.add(record, now=NOW)
        self.catalog.add(make_record(2, backup_class="full"), now=NOW)
        self.catalog.add(make_record(3, location="nas-1"), now=NOW)
        self.catalog.close()
        reopened = ArtifactCatalog(self.db_path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get(record.artifact_id), record)
        self.assertEqual([r.artifact_id for r in reopened.list(backup_class="config", location="local")], [record.artifact_id])
        self.assertEqual(len(reopened.list(location="nas-1")), 1)
        self.assertEqual(len(reopened.list(backup_class="full")), 1)
        self.assertEqual(reopened.locations(), ["local", "nas-1"])
        self.assertIsNone(reopened.get("missing"))

    def test_list_is_oldest_first(self) -> None:
        self.add_series(5)
        created = [r.created_at for r in self.catalog.list()]
        self.assertEqual(created, sorted(created))

    def test_rejects_invalid_records(self) -> None:
        base = make_record(1)
        bad = [
            replace(base, name="../escape"),
            replace(base, name="/abs/path"),
            replace(base, name="a\\b"),
            replace(base, name="a//b"),
            replace(base, backup_class="metrics"),
            replace(base, location="has space"),
            replace(base, sha256="XYZ"),
            replace(base, size=-1),
            replace(base, created_at=datetime(2026, 1, 1)),
            replace(base, artifact_id="../x"),
            replace(base, preserved=True),  # no actor
        ]
        for record in bad:
            with self.subTest(record=record), self.assertRaises(CatalogError):
                self.catalog.add(record, now=NOW)
        self.assertEqual(self.catalog.list(), [])

    def test_duplicate_id_or_location_name_refused(self) -> None:
        record = self.catalog.add(make_record(1), now=NOW)
        with self.assertRaises(CatalogError):
            self.catalog.add(record, now=NOW)
        with self.assertRaises(CatalogError):
            self.catalog.add(replace(record, artifact_id="other"), now=NOW)
        self.catalog.record_deletion(record.artifact_id, reason="test", actor="op")
        with self.assertRaisesRegex(CatalogError, "deleted"):
            self.catalog.add(record, now=NOW)

    def test_preserve_and_clear_are_audited(self) -> None:
        record = self.catalog.add(make_record(1), now=NOW)
        pinned = self.catalog.set_preserve(record.artifact_id, reason="before upgrade to v0.24", actor="admin", now=NOW)
        self.assertTrue(pinned.preserved)
        self.assertEqual((pinned.preserve_reason, pinned.preserved_by), ("before upgrade to v0.24", "admin"))
        with self.assertRaises(CatalogError):
            self.catalog.set_preserve(record.artifact_id, reason=" ", actor="admin")
        cleared = self.catalog.clear_preserve(record.artifact_id, actor="admin2", reason="upgrade fine", now=NOW)
        self.assertFalse(cleared.preserved)
        self.assertEqual((cleared.preserve_reason, cleared.preserved_by), ("", ""))
        events = self.catalog.preserve_history(record.artifact_id)
        self.assertEqual([(e.action, e.actor, e.reason) for e in events], [
            ("preserve", "admin", "before upgrade to v0.24"),
            ("unpreserve", "admin2", "upgrade fine"),
        ])
        with self.assertRaises(CatalogError):
            self.catalog.set_preserve("unknown", reason="x", actor="y")

    def test_mark_verified_checks_readback(self) -> None:
        record = self.catalog.add(make_record(1, verified=False), now=NOW)
        with self.assertRaisesRegex(CatalogError, "sha256"):
            self.catalog.mark_verified(record.artifact_id, sha256="0" * 64)
        with self.assertRaisesRegex(CatalogError, "size"):
            self.catalog.mark_verified(record.artifact_id, size=record.size + 1)
        self.assertFalse(self.catalog.get(record.artifact_id).verified)
        verified = self.catalog.mark_verified(record.artifact_id, sha256=record.sha256, size=record.size)
        self.assertTrue(verified.verified)

    def test_deletion_claim_blocks_verify_unverify_and_clear_preserve(self) -> None:
        # Keep a newer verified copy so the older records can be claimed.
        self.catalog.add(make_record(0, verified=True), now=NOW)
        unverified = self.catalog.add(make_record(1, verified=False), now=NOW)
        verified = self.catalog.add(make_record(2, verified=True), now=NOW)

        self.catalog.claim_deletion(unverified, actor="scheduler", now=NOW)
        self.catalog.claim_deletion(verified, actor="scheduler", now=NOW)

        with self.assertRaisesRegex(CatalogError, "being deleted"):
            self.catalog.mark_verified(unverified.artifact_id, sha256=unverified.sha256, size=unverified.size, now=NOW)
        self.assertFalse(self.catalog.get(unverified.artifact_id).verified)

        with self.assertRaisesRegex(CatalogError, "being deleted"):
            self.catalog.mark_unverified(verified.artifact_id)
        self.assertTrue(self.catalog.get(verified.artifact_id).verified)

        with self.assertRaisesRegex(CatalogError, "being deleted"):
            self.catalog.clear_preserve(verified.artifact_id, actor="admin", reason="stale unpin", now=NOW)
        self.assertEqual(self.catalog.preserve_history(verified.artifact_id), [])

        # Releasing the claim restores normal state transitions.
        self.catalog.release_deletion(unverified.artifact_id)
        self.catalog.release_deletion(verified.artifact_id)
        self.assertTrue(
            self.catalog.mark_verified(
                unverified.artifact_id, sha256=unverified.sha256, size=unverified.size, now=NOW
            ).verified
        )
        self.assertFalse(self.catalog.mark_unverified(verified.artifact_id).verified)
        self.catalog.set_preserve(verified.artifact_id, reason="keep", actor="admin", now=NOW)
        self.assertFalse(self.catalog.clear_preserve(verified.artifact_id, actor="admin", now=NOW).preserved)

        for action in (
            lambda: self.catalog.mark_verified("unknown"),
            lambda: self.catalog.mark_unverified("unknown"),
            lambda: self.catalog.clear_preserve("unknown", actor="admin"),
        ):
            with self.assertRaisesRegex(CatalogError, "not catalogued"):
                action()

    def test_state_updates_return_record_read_inside_write_transaction_on_post_commit_tombstone(self) -> None:
        # Keep a newer copy so older rows can be tombstoned cleanly right after commit.
        self.catalog.add(make_record(0, verified=True), now=NOW)
        original_write = self.catalog._write

        def run_with_post_commit_delete(
            artifact_id: str,
            action,
            *,
            tombstone: bool = True,
        ):
            armed = {"fire": True}

            @contextlib.contextmanager
            def racing_write():
                with original_write() as connection:
                    yield connection
                if armed["fire"]:
                    armed["fire"] = False
                    if tombstone:
                        with ArtifactCatalog(self.catalog.path) as peer:
                            peer.record_deletion(artifact_id, reason="concurrent groom", actor="scheduler", now=NOW)
                    else:
                        with ArtifactCatalog(self.catalog.path) as peer:
                            with peer._write() as peer_conn:
                                peer_conn.execute("DELETE FROM artifacts WHERE artifact_id = ?", (artifact_id,))

            self.catalog._write = racing_write  # type: ignore[method-assign]
            try:
                return action()
            finally:
                self.catalog._write = original_write  # type: ignore[method-assign]

        pinned = self.catalog.add(
            make_record(1, preserved=True, preserve_reason="hold", preserved_by="admin"), now=NOW
        )
        unpinned = run_with_post_commit_delete(
            pinned.artifact_id,
            lambda: self.catalog.clear_preserve(pinned.artifact_id, actor="admin", reason="release", now=NOW),
        )
        self.assertIsNotNone(unpinned)
        self.assertEqual(unpinned.artifact_id, pinned.artifact_id)
        self.assertFalse(unpinned.preserved)
        self.assertIsNone(self.catalog.get(pinned.artifact_id))

        to_pin = self.catalog.add(make_record(2, verified=True), now=NOW)
        preserved = run_with_post_commit_delete(
            to_pin.artifact_id,
            lambda: self.catalog.set_preserve(to_pin.artifact_id, reason="keep", actor="admin", now=NOW),
            tombstone=False,
        )
        self.assertIsNotNone(preserved)
        self.assertTrue(preserved.preserved)
        self.assertEqual(preserved.preserve_reason, "keep")
        self.assertIsNone(self.catalog.get(to_pin.artifact_id))

        to_verify = self.catalog.add(make_record(3, verified=False), now=NOW)
        verified = run_with_post_commit_delete(
            to_verify.artifact_id,
            lambda: self.catalog.mark_verified(
                to_verify.artifact_id, sha256=to_verify.sha256, size=to_verify.size, now=NOW
            ),
        )
        self.assertIsNotNone(verified)
        self.assertTrue(verified.verified)
        self.assertIsNone(self.catalog.get(to_verify.artifact_id))

        to_unverify = self.catalog.add(make_record(4, verified=True), now=NOW)
        unverified = run_with_post_commit_delete(
            to_unverify.artifact_id,
            lambda: self.catalog.mark_unverified(to_unverify.artifact_id),
        )
        self.assertIsNotNone(unverified)
        self.assertFalse(unverified.verified)
        self.assertIsNone(self.catalog.get(to_unverify.artifact_id))

    def test_unclaimed_verified_fence_excludes_claimed_unverified_and_blocks_peer_writer(self) -> None:
        newest = self.catalog.add(make_record(0, verified=True), now=NOW)
        claimed = self.catalog.add(make_record(1, verified=True), now=NOW)
        unverified = self.catalog.add(make_record(2, verified=True), now=NOW)
        tombstoned = self.catalog.add(make_record(3, verified=True), now=NOW)
        records = [newest, claimed, unverified, tombstoned]

        with ArtifactCatalog(self.catalog.path) as peer:
            peer._connection.execute("PRAGMA busy_timeout = 50")
            peer.claim_deletion(claimed, actor="other-worker", now=NOW)
            peer.mark_unverified(unverified.artifact_id)
            peer.record_deletion(tombstoned.artifact_id, reason="groom", actor="other-worker", now=NOW)

            with self.catalog.unclaimed_verified_fence(records) as count:
                self.assertEqual(count, 1)
                with self.assertRaises(sqlite3.OperationalError):
                    peer.claim_deletion(newest, actor="other-worker", now=NOW)

            # Once the fence exits, the peer connection can write again.
            peer.release_deletion(claimed.artifact_id)
            with self.catalog.unclaimed_verified_fence(records) as count:
                self.assertEqual(count, 2)

    def test_record_deletion_tombstones_with_time_reason_actor(self) -> None:
        record = self.catalog.add(make_record(1, change_ids=("c1",)), now=NOW)
        tombstone = self.catalog.record_deletion(record.artifact_id, reason="manual", actor="op", now=NOW)
        self.assertIsNone(self.catalog.get(record.artifact_id))
        self.assertEqual(tombstone.record, record)
        [stored] = self.catalog.tombstones(location="local")
        self.assertEqual((stored.record, stored.deleted_at, stored.reason, stored.actor), (record, NOW, "manual", "op"))
        with self.assertRaises(CatalogError):
            self.catalog.record_deletion(record.artifact_id, reason="again", actor="op")


class LifecyclePlanTests(CatalogCase):
    def manager(self, *rules: RetentionRule, **kwargs) -> LifecycleManager:
        return LifecycleManager(self.catalog, rules, **kwargs)

    def planned_ids(self, plan: GroomingPlan) -> list[str]:
        return [item.record.artifact_id for item in plan.items]

    def test_covering_copies_table(self) -> None:
        # One word per FULL, newest first and a day apart. Lower-case letters are
        # the groups in it: c Config, h History, m Mappings; "-" is known to be
        # empty and "?" is unknown. A suffix marks it: ! unverified, ^ pinned,
        # x claimed, ~ not readable just now. The last column is what stays.
        groups = {"c": "config_file", "h": "history_db", "m": "mapping_file"}
        for series, keep, age, stays in (
            ("ch ch ch", 2, None, "0 1"),
            ("ch ch ch", 0, None, "0"),
            ("ch ch ch", None, None, "0 1 2"),
            # A newer copy with more replaces one with less, never the reverse.
            ("chm ch ch", 1, None, "0"),
            ("ch chm ch", 1, None, "0 1"),
            # Two halves do not make a whole.
            ("ch hm chm", 1, None, "0 1 2"),
            # Emptied History: any number of them leaves the last good copies.
            ("c c c ch ch ch", 2, None, "0 1 3 4"),
            ("- - - ch", 1, None, "0 3"),
            # Unknown contents replace nothing and need every group seen here,
            # and Config and History even when no copy here has them.
            ("? ? ch", 1, None, "0 1 2"),
            ("ch ? h", 1, None, "0"),
            ("ch ? chm", 1, None, "0 1 2"),
            ("c c ?", 1, None, "0 2"),
            ("- ? ?", 1, None, "0 1 2"),
            ("? ? ?", 1, None, "0 1 2"),
            # Unverified, pinned, claimed and unreadable copies replace nothing.
            ("ch! ch ch", 1, None, "0 1"),
            ("ch^ ch ch^", 1, None, "0 1 2"),
            ("chx ch ch", 1, None, "0 1"),
            ("ch~ ch ch", 1, None, "0 1"),
            ("ch~ ch~ ch~", 1, None, "0 1 2"),
            # Past the age limit, three newer copies must cover it.
            ("ch ch ch", None, 1, "0 1 2"),
            ("ch ch ch ch ch", None, 1, "0 1 2"),
            ("ch c ch ch ch", None, 1, "0 1 2 3"),
            ("ch ch ch ch ch", None, 30, "0 1 2 3 4"),
            # Either limit is enough.
            ("ch ch ch ch ch", 2, 30, "0 1"),
            ("ch ch ch ch ch ch", 5, 1, "0 1 2"),
        ):
            with self.subTest(series=series, keep=keep, age=age):
                records, contents, claimed, unreadable = [], {}, set(), set()
                for index, word in enumerate(series.split()):
                    letters, mark = word.rstrip("!^x~"), word[-1]
                    record = make_record(
                        index, backup_class="full", age=timedelta(days=index, hours=2),
                        verified=mark != "!", preserved=mark == "^",
                    )
                    records.append(record)
                    if letters != "?":
                        contents[record.artifact_id] = frozenset(groups[c] for c in letters.strip("-"))
                    if mark in "x~":
                        (claimed if mark == "x" else unreadable).add(record.artifact_id)
                rule = RetentionRule("full", "local", keep, timedelta(days=age) if age else None)
                others = [make_record(0, backup_class="full", location="nas-1"), make_record(0)]
                for other in others:
                    contents[other.artifact_id] = frozenset(groups.values())
                plan = deletion_plan(others + records[::-1], contents, rule, NOW, claimed=claimed, unreadable=unreadable)
                gone = {item.record for item in plan.retention_items}
                self.assertEqual(plan.unverified_items, (), "still within the grace period")
                self.assertEqual(" ".join(str(i) for i, r in enumerate(records) if r not in gone), stays)
                self.assertLessEqual(gone, set(records), "another class or location was touched")

    def test_an_unverified_copy_needs_a_newer_replacement(self) -> None:
        old = [make_record(index, verified=index in (0, 4)) for index in range(2, 6)]
        contents = {record.artifact_id: record.contents for record in old}
        plan = deletion_plan(old, contents, RetentionRule("config", "local", 1), NOW)
        self.assertEqual({i.record: i.witnesses for i in plan.unverified_items},
                         {old[0]: (), old[1]: (), old[3]: (old[2],)})

    def test_random_rotations_against_a_simple_count(self) -> None:
        import random

        core = {"config_file", "history_db"}
        rng = random.Random(1965)
        for _ in range(150):
            keep = rng.choice([None, 1, 2, 4])
            age = timedelta(days=rng.randrange(1, 6)) if not keep or rng.randrange(2) else None
            rule = RetentionRule("full", "local", keep, age)
            live, contents, claimed, unreadable = [], {}, set(), set()
            for day in range(30, 0, -1):
                new = make_record(day, backup_class="full", preserved=rng.random() < .1, verified=rng.random() > .1)
                live.append(new)
                for marked, chance in ((claimed, .1), (unreadable, .05)):
                    if rng.random() < chance:
                        marked.add(new.artifact_id)
                if rng.random() < .9:
                    contents[new.artifact_id] = frozenset(g for g in (*core, "mapping_file") if rng.random() < .7)
                rng.shuffle(live)
                now = new.created_at
                plan = deletion_plan(live, contents, rule, now, claimed=claimed, unreadable=unreadable)
                victims = {item.record for item in plan.retention_items}
                here = [x for x in live if x.artifact_id not in claimed]
                seen = core.union(*(contents.get(x.artifact_id, ()) for x in here))
                usable = [x for x in here if x.verified and not x.preserved and x.artifact_id not in unreadable]
                for x in live:
                    held = contents.get(x.artifact_id, seen)
                    newer = {k for k in usable if k.created_at > x.created_at
                             and k.artifact_id in contents and held <= contents[k.artifact_id]}
                    enough = [n for n, applies in ((keep, keep), (3, age and now - x.created_at > age)) if applies]
                    may_go = x in usable and any(len(newer) >= n for n in enough)
                    self.assertEqual(x in victims, may_go)
                    if may_go:
                        # Carry out the whole plan: the replacements are still there.
                        self.assertTrue(any(len(newer - victims) >= n for n in enough))
                live = [x for x in live if x not in victims]

    def test_keep_30_local_and_90_remote(self) -> None:
        local = self.add_series(40, location="local")
        remote = self.add_series(100, location="nas-1")
        manager = self.manager(
            RetentionRule("config", "local", keep_count=30),
            RetentionRule("config", "nas-1", keep_count=90),
        )
        plan = manager.plan(NOW)
        # make_record(i) is i days old, so the oldest are the highest indices.
        expected = {r.artifact_id for r in local[30:]} | {r.artifact_id for r in remote[90:]}
        self.assertEqual(set(self.planned_ids(plan)), expected)
        self.assertEqual(len(plan.items), 20)
        created = [item.record.created_at for item in plan.items]
        self.assertEqual(created, sorted(created), "plan must be oldest first")
        self.assertTrue(all(item.kind == "retention" and "keep_count" in item.reason for item in plan.items))
        self.assertEqual(plan.guarded, ())

    def test_preserved_never_deleted_and_not_counted(self) -> None:
        records = self.add_series(10)
        oldest = records[-1]
        self.catalog.set_preserve(oldest.artifact_id, reason="known good", actor="admin")
        self.catalog.set_preserve(records[0].artifact_id, reason="newest pinned", actor="admin")
        plan = self.manager(RetentionRule("config", "local", keep_count=3, max_age=timedelta(days=2))).plan(NOW)
        ids = self.planned_ids(plan)
        self.assertNotIn(oldest.artifact_id, ids)
        self.assertNotIn(records[0].artifact_id, ids)
        # Pinned copies do not use keep_count slots: records 1..3 are kept, 4..8 go.
        # Record 3 is past the limit but still inside the three-copy age floor.
        self.assertEqual(ids, [r.artifact_id for r in reversed(records[4:9])])

    def test_unpreserve_returns_to_grooming(self) -> None:
        records = self.add_series(5)
        self.catalog.set_preserve(records[4].artifact_id, reason="hold", actor="admin")
        manager = self.manager(RetentionRule("config", "local", keep_count=2))
        self.assertNotIn(records[4].artifact_id, self.planned_ids(manager.plan(NOW)))
        self.catalog.clear_preserve(records[4].artifact_id, actor="admin")
        self.assertIn(records[4].artifact_id, self.planned_ids(manager.plan(NOW)))

    def test_age_and_count_together(self) -> None:
        records = self.add_series(10, location="nas-1")
        manager = self.manager(RetentionRule("config", "nas-1", keep_count=7, max_age=timedelta(days=4, hours=12)))
        plan = manager.plan(NOW)
        # Age removes 5..9 (> 4.5 days); count alone would remove 7..9.
        self.assertEqual(set(self.planned_ids(plan)), {r.artifact_id for r in records[5:]})
        by_id = {item.record.artifact_id: item.reason for item in plan.items}
        # Only five stay. The age rule, not seven survivors, justifies these deletions.
        self.assertNotIn("keep_count", by_id[records[9].artifact_id])
        self.assertIn("max_age", by_id[records[9].artifact_id])
        self.assertNotIn("keep_count", by_id[records[5].artifact_id])
        count_only = self.manager(RetentionRule("config", "nas-1", keep_count=7)).plan(NOW)
        self.assertEqual(set(self.planned_ids(count_only)), {r.artifact_id for r in records[7:]})
        age_only = self.manager(RetentionRule("config", "nas-1", max_age=timedelta(days=30))).plan(NOW)
        self.assertEqual(age_only.items, ())

    def test_newest_verified_copy_is_guarded(self) -> None:
        records = self.add_series(5)
        plan = self.manager(RetentionRule("config", "local", max_age=timedelta(hours=1))).plan(NOW + timedelta(days=30))
        self.assertEqual(self.planned_ids(plan), [records[4].artifact_id, records[3].artifact_id])
        self.assertEqual([item.record for item in plan.guarded], records[:3])
        zero = self.manager(RetentionRule("config", "local", keep_count=0)).plan(NOW)
        self.assertEqual([i.record for i in zero.guarded], [records[0]])

    def test_guard_skips_unverified_newer_copies(self) -> None:
        verified = self.catalog.add(make_record(5), now=NOW)
        newer_unverified = self.catalog.add(make_record(1, verified=False), now=NOW)
        plan = self.manager(RetentionRule("config", "local", keep_count=0), unverified_grace=timedelta(hours=1)).plan(NOW)
        self.assertEqual([i.record.artifact_id for i in plan.guarded], [verified.artifact_id])
        self.assertEqual([(i.record.artifact_id, i.kind) for i in plan.items], [(newer_unverified.artifact_id, "unverified")])

    def test_guard_is_per_class_and_location(self) -> None:
        self.catalog.add(make_record(1, location="local"), now=NOW)
        self.catalog.add(make_record(2, location="nas-1"), now=NOW)
        self.catalog.add(make_record(3, backup_class="full", location="nas-1"), now=NOW)
        manager = self.manager(
            RetentionRule("config", "local", keep_count=0),
            RetentionRule("config", "nas-1", keep_count=0),
            RetentionRule("full", "nas-1", keep_count=0),
        )
        plan = manager.plan(NOW)
        self.assertEqual(plan.items, ())
        self.assertEqual(len(plan.guarded), 3)

    def test_unverified_candidates_flagged_separately_after_grace(self) -> None:
        verified = self.add_series(3)
        young = self.catalog.add(make_record(10, verified=False, age=timedelta(hours=2)), now=NOW)
        old = self.catalog.add(make_record(11, verified=False, age=timedelta(days=2)), now=NOW)
        pinned = self.catalog.add(
            make_record(12, verified=False, age=timedelta(days=3), preserved=True, preserve_reason="debug", preserved_by="admin"),
            now=NOW,
        )
        plan = self.manager(RetentionRule("config", "local", keep_count=3), unverified_grace=timedelta(days=1)).plan(NOW)
        self.assertEqual([i.record.artifact_id for i in plan.unverified_items], [old.artifact_id])
        self.assertEqual(plan.retention_items, ())
        ids = self.planned_ids(plan)
        self.assertNotIn(young.artifact_id, ids)
        self.assertNotIn(pinned.artifact_id, ids)
        self.assertTrue(all(r.artifact_id not in ids for r in verified), "unverified copies do not use keep slots")

    def test_no_rule_means_no_grooming(self) -> None:
        self.add_series(50)
        self.add_series(50, backup_class="full")
        plan = self.manager(RetentionRule("full", "local", keep_count=45)).plan(NOW)
        self.assertEqual(len(plan.items), 5)
        self.assertTrue(all(item.record.backup_class == "full" for item in plan.items))

    def test_rule_validation(self) -> None:
        for kwargs in ({"keep_count": -1}, {"keep_count": 1.5}, {"max_age": timedelta(0)}, {"max_age": 5}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                RetentionRule("config", "local", **kwargs)
        with self.assertRaises(CatalogError):
            RetentionRule("metrics", "local")
        with self.assertRaises(ValueError):
            self.manager(RetentionRule("config", "local", keep_count=1), RetentionRule("config", "local", keep_count=2))

    def test_plan_is_dry_run(self) -> None:
        self.add_series(10)
        before = self.catalog.list()
        self.manager(RetentionRule("config", "local", keep_count=1)).plan(NOW)
        self.assertEqual(self.catalog.list(), before)
        self.assertEqual(self.catalog.tombstones(), [])


class LifecycleApplyTests(CatalogCase):
    def setUp(self) -> None:
        super().setUp()
        self.local_records = self.add_series(8, location="local")
        self.remote_records = self.add_series(8, location="nas-1")
        self.remote = FakeTarget({r.name: r.size for r in self.remote_records})
        self.backup_dir = Path(self._tmp.name) / "backups"
        for record in self.local_records:
            path = self.backup_dir / record.name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * record.size)
        self.manager = LifecycleManager(
            self.catalog,
            (RetentionRule("config", "local", keep_count=3), RetentionRule("config", "nas-1", keep_count=5)),
            payload_digest=catalog_matching_digest,
        )
        self.resolver = local_target_resolver(self.backup_dir, remote={"nas-1": self.remote}.__getitem__)

    def test_apply_deletes_exactly_the_plan(self) -> None:
        plan = self.manager.plan(NOW)
        result = self.manager.apply(plan, self.resolver, actor="scheduler", now=lambda: NOW)
        self.assertTrue(result.complete)
        self.assertEqual(result.deleted, plan.items)
        planned = {item.record.artifact_id for item in plan.items}
        self.assertEqual({t.record.artifact_id for t in self.catalog.tombstones()}, planned)
        self.assertEqual(sorted(self.remote.deleted), sorted(r.name for r in self.remote_records[5:]))
        self.assertEqual(sorted(p.name for p in (self.backup_dir / "config").iterdir()),
                         sorted(Path(r.name).name for r in self.local_records[:3]))
        tomb = self.catalog.tombstones(location="nas-1")[0]
        self.assertEqual((tomb.actor, tomb.deleted_at), ("scheduler", NOW))
        self.assertIn("keep_count", tomb.reason)
        self.assertEqual(self.manager.plan(NOW).items, ())

    def test_apply_tolerates_already_missing(self) -> None:
        plan = self.manager.plan(NOW)
        gone = self.remote_records[7]
        del self.remote.objects[gone.name]
        (self.backup_dir / self.local_records[7].name).unlink()
        self.digests = []
        self.manager.payload_digest = self.remote_digest
        result = self.manager.apply(plan, self.resolver)
        self.assertTrue(result.complete)
        self.assertEqual({i.record.artifact_id for i in result.already_missing},
                         {gone.artifact_id, self.local_records[7].artifact_id})
        tombstones = {t.record.artifact_id: t.reason for t in self.catalog.tombstones()}
        self.assertIn("already missing", tombstones[gone.artifact_id])

    def remote_digest(self, record: ArtifactRecord, target) -> tuple[int, str]:
        """What a readback of these stand-in objects gives: missing, cut short or as catalogued."""
        self.digests.append(record.name)
        if isinstance(target, LocalBackupDirectory):
            if not (self.backup_dir / record.name).exists():
                raise FileNotFoundError(record.name)
            return record.size, record.sha256
        if record.name not in target.objects:
            raise FileNotFoundError(record.name)
        return target.objects[record.name], record.sha256

    def test_a_missing_copy_counts_only_if_the_checked_newer_one_opens(self) -> None:
        whole = dict(self.remote.objects)
        gone = [r.name for r in self.remote_records[5:]]
        self.manager.payload_digest = self.remote_digest

        class Quiet(FakeTarget):
            """Like SMB, SFTP and FTP: no error, but it says that nothing was there. Listing is refused."""

            view = None

            def delete(self, name: str) -> bool | None:
                if self.view is not None:  # What the target shows from the first deletion on.
                    self.objects = dict(self.view)
                return super().delete(name) if name in self.objects else False

            def list(self, prefix: str = ""):
                raise PermissionError("synthetic")

        rest = {name: size for name, size in whole.items() if name not in gone}
        for name, view, noted in (("empty", {}, False), ("cut short", dict.fromkeys(rest, 1), False), ("intact", rest, True)):
            with self.subTest(name):
                self.digests = []
                target = Quiet(whole)
                target.view = view
                plan = self.manager.plan(NOW)
                only = GroomingPlan(NOW, tuple(item for item in plan.items if item.record.name in gone))
                result = self.manager.apply(only, {"nas-1": target}.__getitem__)
                self.assertEqual(result.complete, noted)
                self.assertEqual(len(result.already_missing), 3 if noted else 0)
                self.assertEqual(self.catalog.claimed_deletions(), [])
                self.assertEqual(len(self.catalog.list(location="nas-1")), 5 if noted else 8)
                if noted:
                    # The check before the deletions, and once more for all three.
                    self.assertEqual(self.digests.count(self.remote_records[0].name), 2)

    def test_an_old_copy_that_is_back_again_is_never_noted_as_missing(self) -> None:
        self.digests = []

        class Blinking(FakeTarget):
            """Empty for the first look at the old copy only."""

            seen = False

            def delete(self, name: str) -> bool | None:
                if not self.seen:
                    self.seen = True
                    return False
                return super().delete(name)

        old = self.remote_records[7]
        plan = self.manager.plan(NOW)
        target = Blinking(self.remote.objects)
        self.manager.payload_digest = self.remote_digest
        result = self.manager.apply(GroomingPlan(NOW, tuple(i for i in plan.items if i.record == old)), {"nas-1": target}.__getitem__)
        self.assertEqual(([i.record for i in result.deleted], result.already_missing), ([old], ()))
        self.assertNotIn(old.name, target.objects)

    def test_apply_stops_on_first_unexpected_error(self) -> None:
        plan = self.manager.plan(NOW)
        failing = self.remote_records[6]
        self.remote.fail_on.add(failing.name)
        result = self.manager.apply(plan, self.resolver)
        self.assertFalse(result.complete)
        self.assertEqual(result.failed.record.artifact_id, failing.artifact_id)
        self.assertIn("PermissionError", result.error)
        index = [i.record.artifact_id for i in plan.items].index(failing.artifact_id)
        self.assertEqual(result.deleted, plan.items[:index])
        self.assertEqual(result.not_attempted, plan.items[index + 1:])
        self.assertIsNotNone(self.catalog.get(failing.artifact_id))
        for item in result.not_attempted:
            self.assertIsNotNone(self.catalog.get(item.record.artifact_id))

    def test_unreachable_location_skips_only_its_own_items(self) -> None:
        plan = self.manager.plan(NOW)
        local_items = tuple(i for i in plan.items if i.record.location == "local")
        remote_items = tuple(i for i in plan.items if i.record.location == "nas-1")
        # A remote item sorts before later local items, so a stop-the-run would strand them.
        self.assertLess(plan.items.index(remote_items[0]), plan.items.index(local_items[-1]))

        def resolver(location: str):
            if location == "nas-1":
                raise OSError("synthetic connection refused")
            return self.resolver(location)

        result = self.manager.apply(plan, resolver)
        self.assertEqual(result.deleted, local_items)
        # #737: provider text stays out of shared grooming status; the class remains.
        self.assertEqual(dict(result.failed_locations), {"nas-1": "OSError"})
        self.assertEqual(result.failed, remote_items[0])
        self.assertIn("OSError", result.error)
        self.assertEqual(result.not_attempted, remote_items[1:])
        self.assertFalse(result.complete)
        self.assertEqual(self.remote.deleted, [])
        for item in remote_items:
            self.assertIsNotNone(self.catalog.get(item.record.artifact_id))

    def test_delete_connection_failure_skips_only_its_own_location(self) -> None:
        plan = self.manager.plan(NOW)
        local_items = tuple(i for i in plan.items if i.record.location == "local")
        remote_items = tuple(i for i in plan.items if i.record.location == "nas-1")
        self.assertLess(plan.items.index(remote_items[0]), plan.items.index(local_items[-1]))

        class LazyUnavailableTarget(FakeTarget):
            def delete(self, name: str) -> None:
                raise ConnectionRefusedError("synthetic lazy connection refused")

        unavailable = LazyUnavailableTarget({r.name: r.size for r in self.remote_records})
        resolver = local_target_resolver(self.backup_dir, remote={"nas-1": unavailable}.__getitem__)
        result = self.manager.apply(plan, resolver)

        self.assertEqual(result.deleted, local_items)
        self.assertEqual(dict(result.failed_locations), {"nas-1": "ConnectionRefusedError"})
        self.assertEqual(result.failed, remote_items[0])
        self.assertEqual(result.not_attempted, remote_items[1:])
        self.assertFalse(result.location_complete("nas-1"))
        self.assertTrue(result.location_complete("local"))
        for item in remote_items:
            self.assertIsNotNone(self.catalog.get(item.record.artifact_id))

    def test_location_complete_is_false_only_for_the_failed_location(self) -> None:
        plan = self.manager.plan(NOW)
        local_items = tuple(i for i in plan.items if i.record.location == "local")
        remote_items = tuple(i for i in plan.items if i.record.location == "nas-1")
        unreachable = ApplyResult(
            deleted=local_items,
            already_missing=(),
            failed=remote_items[0],
            error="OSError: synthetic connection refused",
            not_attempted=remote_items[1:],
            failed_locations={"nas-1": "OSError: synthetic connection refused"},
        )
        self.assertTrue(unreachable.location_complete("local"))
        self.assertFalse(unreachable.location_complete("nas-1"))
        stopped = ApplyResult(deleted=(), already_missing=(), failed=remote_items[0], error="RuntimeError: boom")
        self.assertFalse(stopped.location_complete("nas-1"))
        self.assertTrue(stopped.location_complete("local"))
        stranded = ApplyResult(
            deleted=(), already_missing=(), failed=remote_items[0], error="RuntimeError: boom", not_attempted=local_items
        )
        self.assertFalse(stranded.location_complete("local"))
        self.assertTrue(ApplyResult(deleted=local_items, already_missing=()).location_complete("local"))

    def test_apply_refuses_item_pinned_after_planning(self) -> None:
        plan = self.manager.plan(NOW)
        first = plan.items[0].record
        self.catalog.set_preserve(first.artifact_id, reason="late pin", actor="admin")
        result = self.manager.apply(plan, self.resolver)
        self.assertEqual(result.kept_after_replan, plan.items[:1])
        self.assertEqual(result.deleted, plan.items[1:])
        self.assertIn(first.name, [*self.remote.objects, *(r.name for r in self.catalog.list(location="local"))])

    def test_a_replacement_pinned_during_the_run_stops_the_deletions_that_need_it(self) -> None:
        plan = self.manager.plan(NOW)
        newest = self.local_records[0]
        claim = self.catalog.claim_deletion

        def pin_then_claim(*args, **kwargs):
            if not self.catalog.get(newest.artifact_id).preserved:
                self.catalog.set_preserve(newest.artifact_id, reason="hold", actor="admin")
            return claim(*args, **kwargs)

        self.catalog.claim_deletion = pin_then_claim  # type: ignore[method-assign]
        result = self.manager.apply(plan, self.resolver)
        self.assertIn("covering copy changed", result.error)
        self.assertEqual(result.deleted, ())
        self.assertCountEqual([p.name for p in (self.backup_dir / "config").iterdir()],
                              [Path(r.name).name for r in self.local_records])

    def test_random_damage_never_costs_the_last_good_copy(self) -> None:
        import random

        rng = random.Random(1964)
        deletions = 0
        for case in range(150):
            location = f"nas-{case + 10}"
            files: dict[str, str] = {}
            keep = rng.choice([None, 1, 2, 3])
            rule = RetentionRule("full", location, keep, None if keep else timedelta(days=2))
            for index in range(rng.randrange(2, 9)):
                groups = frozenset(g for g in ("config_file", "history_db") if rng.random() < .8)
                record = self.catalog.add(replace(
                    make_record(index, backup_class="full", location=location, verified=rng.random() < .8),
                    contents=groups if rng.random() < .9 else None,
                ), now=NOW)
                files[record.name] = rng.choice(["good"] * 5 + ["bad", "missing", "unreadable"])

            def digest(record, _target):
                state = files.get(record.name, "missing")
                if state == "missing":
                    raise FileNotFoundError(record.name)
                if state == "unreadable":
                    raise PermissionError(record.name)
                return record.size, record.sha256 if state == "good" else "0" * 64

            manager = LifecycleManager(self.catalog, (rule,), payload_digest=digest)
            target = FakeTarget({name: 1 for name, state in files.items() if state != "missing"})
            for _ in range(4):
                before = {r.name: r for r in self.catalog.list(location=location)}
                plan = manager.plan(NOW)
                manager.apply(plan, lambda _location: target, now=lambda: NOW)
                left = {r.name: r for r in self.catalog.list(location=location)}
                gone = [record for name, record in before.items() if name not in left]
                good = [r for name, r in left.items() if files[name] == "good" and r.contents is not None]
                seen = frozenset({"config_file", "history_db"})
                for victim in gone:
                    held = seen if victim.contents is None else victim.contents
                    newer = [r for r in good if r.created_at > victim.created_at and held <= r.contents]
                    several_by_age = keep is None and sum(r.verified for r in gone) > 1
                    needed = 3 if several_by_age and victim.verified else 1
                    self.assertGreaterEqual(len(newer), needed, (case, victim.name, files))
                    if not victim.verified:
                        self.assertIn(files[victim.name], ("bad", "missing"))
                deletions += len(gone)
        self.assertGreater(deletions, 100, "the damage must not simply stop every clean-up")

    def test_apply_refuses_to_delete_newest_verified(self) -> None:
        self.catalog.add(make_record(1, location="solo"), now=NOW)
        record = self.catalog.add(make_record(2, location="solo"), now=NOW)
        manager = LifecycleManager(self.catalog, (RetentionRule("config", "solo", keep_count=1),))
        plan = manager.plan(NOW)
        self.assertEqual([i.record.artifact_id for i in plan.items], [record.artifact_id])
        self.catalog.record_deletion("config-solo-0001", reason="manual", actor="op")
        result = manager.apply(plan, lambda _location: FakeTarget({record.name: record.size}))
        # #1188: no checked copy would stay, so the keeper check keeps the item
        # before the catalog's newest-verified guard is reached.
        self.assertEqual(result.deleted, ())
        self.assertEqual([i.record.artifact_id for i in result.kept_after_replan], [record.artifact_id])
        self.assertIsNotNone(self.catalog.get(record.artifact_id))

    def test_pin_during_delete_is_refused_and_object_state_stays_consistent(self) -> None:
        plan = self.manager.plan(NOW)
        first = plan.items[0].record
        catalog = self.catalog
        remote = FakeTarget({r.name: r.size for r in self.local_records})

        class PinningTarget:
            def list(self, prefix: str = ""):
                return remote.list(prefix)

            def delete(self, name: str) -> None:
                # Another admin pins the copy while it is being removed.
                with self_test.assertRaisesRegex(CatalogError, "being deleted"):
                    catalog.set_preserve(first.artifact_id, reason="too late", actor="admin")
                remote.delete(name)

        self_test = self
        pinning = PinningTarget()
        result = self.manager.apply(
            GroomingPlan(generated_at=NOW, items=plan.items[:1]),
            lambda loc: pinning if loc == first.location else self.resolver(loc),
        )
        self.assertTrue(result.complete)
        [tombstone] = self.catalog.tombstones()
        self.assertEqual(tombstone.record.artifact_id, first.artifact_id)
        self.assertFalse(tombstone.record.preserved)
        self.assertEqual(self.catalog.claimed_deletions(), [])

    def test_verify_unverify_and_unpreserve_during_delete_are_refused_and_tombstone_succeeds(self) -> None:
        plan = self.manager.plan(NOW)
        first = plan.items[0].record
        catalog = self.catalog
        remote = FakeTarget({r.name: r.size for r in self.local_records})
        self_test = self

        class RacingVerifyTarget:
            def list(self, prefix: str = ""):
                return remote.list(prefix)

            def delete(self, name: str) -> None:
                # Concurrent readback and un-preserve calls must not mutate the
                # claimed row or break record_deletion(expected=record).
                with self_test.assertRaisesRegex(CatalogError, "being deleted"):
                    catalog.mark_verified(first.artifact_id, sha256=first.sha256, size=first.size, now=NOW)
                with self_test.assertRaisesRegex(CatalogError, "being deleted"):
                    catalog.mark_unverified(first.artifact_id)
                with self_test.assertRaisesRegex(CatalogError, "being deleted"):
                    catalog.clear_preserve(first.artifact_id, actor="admin", now=NOW)
                remote.delete(name)

        racing = RacingVerifyTarget()
        result = self.manager.apply(
            GroomingPlan(generated_at=NOW, items=plan.items[:1]),
            lambda loc: racing if loc == first.location else self.resolver(loc),
        )
        self.assertTrue(result.complete, result)
        [tombstone] = self.catalog.tombstones()
        self.assertEqual(tombstone.record.artifact_id, first.artifact_id)
        self.assertEqual(tombstone.record.verified, first.verified)
        self.assertEqual(self.catalog.claimed_deletions(), [])
        self.assertEqual(self.catalog.preserve_history(first.artifact_id), [])

    def test_failed_delete_releases_claim(self) -> None:
        plan = self.manager.plan(NOW)
        failing = self.remote_records[6]
        self.remote.fail_on.add(failing.name)
        self.manager.apply(plan, self.resolver)
        self.assertFalse(self.catalog.is_deletion_claimed(failing.artifact_id))
        pinned = self.catalog.set_preserve(failing.artifact_id, reason="keep", actor="admin")
        self.assertTrue(pinned.preserved)

    def test_cancelled_before_delete_releases_claim_and_preserves_object_and_plan(self) -> None:
        plan = self.manager.plan(NOW)
        target_item = next(item for item in plan.items if item.record.location == "nas-1")
        record = target_item.record
        remote = self.remote
        cancel_once = {"fire": True}

        class CancellingTarget:
            def list(self, prefix: str = ""):
                return remote.list(prefix)

            def delete(self, name: str) -> None:
                if name == record.name and cancel_once["fire"]:
                    cancel_once["fire"] = False
                    raise asyncio.CancelledError("cancelled before remote object removal")
                remote.delete(name)

        cancelling = CancellingTarget()
        single_plan = GroomingPlan(generated_at=NOW, items=(target_item,))
        with self.assertRaises(asyncio.CancelledError):
            self.manager.apply(
                single_plan,
                lambda loc: cancelling if loc == "nas-1" else self.resolver(loc),
            )

        self.assertIn(record.name, remote.objects)
        self.assertEqual(remote.deleted, [])
        self.assertFalse(self.catalog.is_deletion_claimed(record.artifact_id))
        self.assertEqual(self.catalog.claimed_deletions(), [])
        self.assertIsNotNone(self.catalog.get(record.artifact_id))
        self.assertIn(record.artifact_id, [item.record.artifact_id for item in self.manager.plan(NOW).items])

        # A subsequent apply cleanly removes and tombstones the item.
        resumed = self.manager.apply(
            single_plan,
            lambda loc: cancelling if loc == "nas-1" else self.resolver(loc),
        )
        self.assertTrue(resumed.complete, resumed)
        self.assertNotIn(record.name, remote.objects)
        self.assertIsNone(self.catalog.get(record.artifact_id))

    def test_cancelled_after_delete_during_record_deletion_keeps_claim_held(self) -> None:
        plan = self.manager.plan(NOW)
        target_item = next(item for item in plan.items if item.record.location == "nas-1")
        record = target_item.record
        single_plan = GroomingPlan(generated_at=NOW, items=(target_item,))
        original_record_deletion = self.catalog.record_deletion

        def cancel_on_record_deletion(*args, **kwargs):
            raise asyncio.CancelledError("cancelled after target removal")

        self.catalog.record_deletion = cancel_on_record_deletion  # type: ignore[method-assign]
        try:
            with self.assertRaises(asyncio.CancelledError):
                self.manager.apply(single_plan, self.resolver)
        finally:
            self.catalog.record_deletion = original_record_deletion  # type: ignore[method-assign]

        # Object was already deleted on the target, so the claim must remain held.
        self.assertNotIn(record.name, self.remote.objects)
        self.assertTrue(self.catalog.is_deletion_claimed(record.artifact_id))
        self.assertEqual([r.artifact_id for r, _, _ in self.catalog.claimed_deletions()], [record.artifact_id])
        self.assertNotIn(record.artifact_id, [item.record.artifact_id for item in self.manager.plan(NOW).items])

    def test_cancelled_after_object_removed_inside_delete_keeps_claim_held(self) -> None:
        plan = self.manager.plan(NOW)
        target_item = next(item for item in plan.items if item.record.location == "nas-1")
        record = target_item.record
        remote = self.remote

        class DeleteThenCancelTarget:
            def list(self, prefix: str = ""):
                return remote.list(prefix)

            def delete(self, name: str) -> None:
                remote.delete(name)
                raise asyncio.CancelledError("cancelled after object removal before delete returned")

        cancelling = DeleteThenCancelTarget()
        single_plan = GroomingPlan(generated_at=NOW, items=(target_item,))
        with self.assertRaises(asyncio.CancelledError):
            self.manager.apply(
                single_plan,
                lambda loc: cancelling if loc == "nas-1" else self.resolver(loc),
            )

        self.assertNotIn(record.name, remote.objects)
        self.assertTrue(self.catalog.is_deletion_claimed(record.artifact_id))
        self.assertEqual([r.artifact_id for r, _, _ in self.catalog.claimed_deletions()], [record.artifact_id])
        self.assertNotIn(record.artifact_id, [item.record.artifact_id for item in self.manager.plan(NOW).items])

    def test_cancelled_with_unknown_target_outcome_keeps_claim_held(self) -> None:
        plan = self.manager.plan(NOW)
        target_item = next(item for item in plan.items if item.record.location == "nas-1")
        record = target_item.record

        class AmbiguousCancelTarget:
            def list(self, prefix: str = ""):
                raise ConnectionError("cannot confirm object state after cancellation")

            def delete(self, name: str) -> None:
                raise asyncio.CancelledError("cancelled mid-flight")

        cancelling = AmbiguousCancelTarget()
        single_plan = GroomingPlan(generated_at=NOW, items=(target_item,))
        with self.assertRaises(asyncio.CancelledError):
            self.manager.apply(
                single_plan,
                lambda loc: cancelling if loc == "nas-1" else self.resolver(loc),
            )

        self.assertTrue(self.catalog.is_deletion_claimed(record.artifact_id))
        self.assertEqual([r.artifact_id for r, _, _ in self.catalog.claimed_deletions()], [record.artifact_id])
        self.assertNotIn(record.artifact_id, [item.record.artifact_id for item in self.manager.plan(NOW).items])

    def test_claim_left_by_crash_is_visible_and_excluded_from_plans(self) -> None:
        plan = self.manager.plan(NOW)
        stuck = plan.items[0].record
        self.catalog.claim_deletion(stuck, actor="scheduler", now=NOW)
        [(record, claimed_at, actor)] = self.catalog.claimed_deletions()
        self.assertEqual((record, claimed_at, actor), (stuck, NOW, "scheduler"))
        self.assertNotIn(stuck.artifact_id, [i.record.artifact_id for i in self.manager.plan(NOW).items])
        with self.assertRaisesRegex(CatalogError, "already claimed"):
            self.catalog.claim_deletion(stuck, actor="scheduler")

    def test_claim_refuses_preserved_and_newest_verified(self) -> None:
        newest = self.local_records[0]
        with self.assertRaisesRegex(CatalogError, r"^Artifact is the newest copy of its class at this location that passed its last completed check \(the upload check or a later Verify\), so it is kept\.$"):
            self.catalog.claim_deletion(newest, actor="op")
        pinned = self.catalog.set_preserve(self.local_records[7].artifact_id, reason="hold", actor="admin")
        with self.assertRaisesRegex(CatalogError, "preserved"):
            self.catalog.claim_deletion(pinned, actor="op")
        with self.assertRaisesRegex(CatalogError, "preserved"):
            self.catalog.record_deletion(pinned.artifact_id, reason="manual", actor="op")
        self.assertIsNotNone(self.catalog.get(pinned.artifact_id))

    def test_apply_unknown_location_stops(self) -> None:
        self.catalog.add(make_record(20, location="gone-target"), now=NOW)
        self.catalog.add(make_record(21, location="gone-target"), now=NOW)
        manager = LifecycleManager(self.catalog, (RetentionRule("config", "gone-target", keep_count=1),))
        result = manager.apply(manager.plan(NOW), local_target_resolver(self.backup_dir))
        self.assertIn("LookupError", str(result.error))
        self.assertEqual(result.deleted, ())


class KeeperPayloadCheckTests(CatalogCase):
    """#1188: grooming confirms each kept copy's bytes before it deletes anything."""

    def setUp(self) -> None:
        super().setUp()
        self.backup_dir = Path(self._tmp.name) / "backups"
        (self.backup_dir / "full").mkdir(parents=True)

    def add_copy(self, index: int, content: bytes, *, location: str = "local") -> tuple[ArtifactRecord, Path]:
        name = f"full/{location}-{index:04d}.tar.zst"
        path = self.backup_dir / name
        if location == "local":
            path.write_bytes(content)
        record = ArtifactRecord(
            artifact_id=f"full-{location}-{index:04d}",
            backup_class="full",
            location=location,
            name=name,
            created_at=NOW - timedelta(days=index),
            size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            verified=True,
            contents=frozenset({"history_db"}),
        )
        return self.catalog.add(record, now=NOW), path

    def groom(self, *, location: str = "local", resolver=None) -> ApplyResult:
        manager = LifecycleManager(self.catalog, (RetentionRule("full", location, keep_count=1),))
        plan = manager.plan(NOW)
        return manager.apply(plan, resolver or local_target_resolver(self.backup_dir), now=lambda: NOW)

    def test_missing_newest_keeper_is_downgraded_and_the_older_copy_survives(self) -> None:
        older, older_path = self.add_copy(2, b"older good copy")
        newest, newest_path = self.add_copy(1, b"newest copy, lost after it was verified")
        newest_path.unlink()

        result = self.groom()

        self.assertTrue(older_path.exists(), "the only surviving copy must not be groomed")
        self.assertEqual(result.deleted, ())
        self.assertTrue(result.complete)
        self.assertFalse(self.catalog.get(newest.artifact_id).verified)
        self.assertTrue(self.catalog.get(older.artifact_id).verified)
        self.assertEqual([record.artifact_id for record in result.downgraded], [newest.artifact_id])
        self.assertEqual(self.catalog.tombstones(), [])

    def test_same_size_corrupt_keeper_is_downgraded_and_the_older_copy_survives(self) -> None:
        older, older_path = self.add_copy(2, b"older good copy")
        newest, newest_path = self.add_copy(1, b"newest copy, corrupted later")
        newest_path.write_bytes(b"X" * newest.size)

        result = self.groom()

        self.assertTrue(older_path.exists(), "a same-size corrupt keeper must not justify a deletion")
        self.assertEqual(result.deleted, ())
        self.assertFalse(self.catalog.get(newest.artifact_id).verified)
        # The corrupt copy is downgraded, not deleted in the same run.
        self.assertTrue(newest_path.exists())
        self.assertEqual([record.artifact_id for record in result.downgraded], [newest.artifact_id])

    def test_intact_keeper_lets_retention_delete_the_older_copy(self) -> None:
        older, older_path = self.add_copy(2, b"older good copy")
        newest, newest_path = self.add_copy(1, b"newest good copy")

        result = self.groom()

        self.assertTrue(result.complete)
        self.assertEqual([item.record.artifact_id for item in result.deleted], [older.artifact_id])
        self.assertFalse(older_path.exists())
        self.assertTrue(newest_path.exists())
        self.assertTrue(self.catalog.get(newest.artifact_id).verified)

    @unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "root can read a mode-000 file")
    def test_unreadable_keeper_refuses_the_deletion_with_a_named_reason(self) -> None:
        older, older_path = self.add_copy(2, b"older good copy")
        newest, newest_path = self.add_copy(1, b"newest copy that cannot be read")
        newest_path.chmod(0)
        self.addCleanup(newest_path.chmod, 0o600)

        result = self.groom()

        self.assertTrue(older_path.exists())
        self.assertEqual(result.deleted, ())
        self.assertFalse(result.complete)
        self.assertIn("keeper-unreadable", result.failed_locations["local"])
        self.assertTrue(self.catalog.get(newest.artifact_id).verified, "an unchecked keeper is not downgraded")
        self.assertIsNotNone(self.catalog.get(older.artifact_id))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs POSIX FIFOs")
    def test_fifo_in_place_of_a_keeper_is_refused_without_blocking(self) -> None:
        import threading

        older, older_path = self.add_copy(2, b"older good copy")
        newest, newest_path = self.add_copy(1, b"newest copy replaced by a FIFO")
        newest_path.unlink()
        os.mkfifo(newest_path)
        outcome: list[ApplyResult] = []
        worker = threading.Thread(target=lambda: outcome.append(self.groom()), daemon=True)
        worker.start()
        worker.join(10)
        if worker.is_alive():
            # Unblock the reader so the daemon thread can finish, then fail.
            with open(os.open(newest_path, os.O_WRONLY | os.O_NONBLOCK), "wb"):
                pass
            self.fail("opening a FIFO keeper blocked grooming")

        [result] = outcome
        self.assertTrue(older_path.exists())
        self.assertEqual(result.deleted, ())
        self.assertIn("keeper-unreadable", result.failed_locations["local"])

    def test_remote_keeper_that_cannot_be_content_verified_refuses_the_deletion(self) -> None:
        older, _ = self.add_copy(2, b"older remote copy", location="nas-1")
        newest, _ = self.add_copy(1, b"newest remote copy", location="nas-1")
        # A target that can list and delete but offers no way to read bytes back.
        target = FakeTarget({older.name: older.size, newest.name: newest.size})

        result = self.groom(location="nas-1", resolver=lambda _location: target)

        self.assertEqual(target.deleted, [])
        self.assertEqual(result.deleted, ())
        self.assertFalse(result.location_complete("nas-1"))
        self.assertIn("keeper-unverifiable", result.failed_locations["nas-1"])
        self.assertIsNotNone(self.catalog.get(older.artifact_id))
        self.assertTrue(self.catalog.get(newest.artifact_id).verified)


class LocalBackupDirectoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "backups"
        (self.root / "config").mkdir(parents=True)
        self.outside = base / "outside"
        self.outside.mkdir()
        (self.outside / "victim.txt").write_text("keep")
        (self.root / "config" / "a.tar").write_bytes(b"abc")
        self.target = LocalBackupDirectory(self.root)

    def test_path_confinement(self) -> None:
        for name in ("../outside/victim.txt", "/etc/passwd", "config\\a.tar", "", "config/../../outside/victim.txt"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.target.delete(name)
        (self.root / "escape").symlink_to(self.outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "escapes"):
            self.target.delete("escape/victim.txt")
        (self.root / "config" / "link.tar").symlink_to(self.outside / "victim.txt")
        with self.assertRaisesRegex(ValueError, "regular file"):
            self.target.delete("config/link.tar")
        self.assertEqual((self.outside / "victim.txt").read_text(), "keep")
        self.assertTrue((self.root / "config" / "link.tar").is_symlink())

    def test_delete_and_missing(self) -> None:
        self.target.delete("config/a.tar")
        self.assertFalse((self.root / "config" / "a.tar").exists())
        with self.assertRaises(FileNotFoundError):
            self.target.delete("config/a.tar")

    def test_list_skips_symlinks(self) -> None:
        (self.root / "escape").symlink_to(self.outside, target_is_directory=True)
        (self.root / "config" / "link.tar").symlink_to(self.outside / "victim.txt")
        self.assertEqual([(o.name, o.size) for o in self.target.list()], [("config/a.tar", 3)])
        self.assertEqual(self.target.list(prefix="full/"), [])


class ReconcileTests(CatalogCase):
    def test_reports_missing_and_uncatalogued_without_deleting(self) -> None:
        records = self.add_series(4, location="nas-1")
        target = FakeTarget({r.name: r.size for r in records[1:]})
        target.objects["config/look-alike-config.tar.zst"] = 5
        target.objects[records[3].name] = 1  # size drift
        report = reconcile(self.catalog, target, "nas-1")
        self.assertEqual([r.artifact_id for r in report.missing], [records[0].artifact_id])
        self.assertEqual([o.name for o in report.uncatalogued], ["config/look-alike-config.tar.zst"])
        self.assertEqual([r.artifact_id for r, _ in report.size_mismatch], [records[3].artifact_id])
        self.assertFalse(report.clean)
        self.assertEqual(target.deleted, [])
        self.assertIn("config/look-alike-config.tar.zst", target.objects)
        self.assertEqual(len(self.catalog.list(location="nas-1")), 4)

    def test_uncatalogued_objects_never_groomed(self) -> None:
        records = self.add_series(3, location="nas-1")
        target = FakeTarget({r.name: r.size for r in records})
        for i in range(10):
            target.objects[f"config/stranger-{i}.tar.zst"] = 1
        manager = LifecycleManager(
            self.catalog, (RetentionRule("config", "nas-1", keep_count=1),), payload_digest=catalog_matching_digest
        )
        result = manager.apply(manager.plan(NOW), lambda _loc: target)
        self.assertTrue(result.complete)
        self.assertEqual(sorted(target.deleted), sorted(r.name for r in records[1:]))
        self.assertEqual(len([n for n in target.objects if "stranger" in n]), 10)

    def test_tombstoned_but_present_and_clean(self) -> None:
        records = self.add_series(2, location="nas-1")
        target = FakeTarget({r.name: r.size for r in records})
        self.assertTrue(reconcile(self.catalog, target, "nas-1").clean)
        self.catalog.record_deletion(records[1].artifact_id, reason="manual", actor="op")
        report = reconcile(self.catalog, target, "nas-1")
        self.assertEqual([o.name for o in report.tombstoned_but_present], [records[1].name])
        self.assertEqual(report.uncatalogued, ())


if __name__ == "__main__":
    unittest.main()
