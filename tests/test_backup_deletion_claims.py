"""Backup scheduler and API behaviour once a copy's deletion has been claimed."""

from __future__ import annotations

import contextlib
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from tests.test_backup_integration import SchedulerTestBase, asgi_call


class SchedulerDeletionClaimTests(SchedulerTestBase):
    def test_claimed_local_full_copies_earn_no_history_sidecar_credit(self) -> None:
        scheduler = self.make({"full": {"enabled": True}})
        earlier = []
        for _ in range(13):
            earlier.append(scheduler.run_now("full"))
            self.now += timedelta(days=1)
        newest = scheduler.run_now("full")
        self.now += timedelta(days=1)
        sidecar = self._paths.history_backup_dir / "history-20260922T030000Z.sqlite3"
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_bytes(b"last good sidecar snapshot")
        stamp = (self.now - timedelta(days=2)).timestamp()
        os.utime(sidecar, (stamp, stamp))

        for record in earlier:
            scheduler.catalog.claim_deletion(record, actor="scheduler", now=self.now)

        # Persisted deletion claims must not count toward the 14-copy FULL replacement floor.
        self.assertEqual(scheduler._verified_local_full_count(), 1)
        latest = scheduler.run_now("full")
        self.assertTrue(sidecar.exists(), "deletion-claimed FULLs earned sidecar replacement credit")
        self.assertEqual(scheduler._verified_local_full_count(), 2)
        self.assertNotEqual(latest.artifact_id, newest.artifact_id)

    def test_run_now_full_survives_mid_read_deletion_claim_during_sidecar_count(self) -> None:
        from history_service.backup_scheduler import service as scheduler_service

        scheduler = self.make({"full": {"enabled": True}})
        first = scheduler.run_now("full")
        self.now += timedelta(days=1)
        sidecar = self._paths.history_backup_dir / "history-20260922T030000Z.sqlite3"
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_bytes(b"sidecar snapshot")
        stamp = (self.now - timedelta(days=2)).timestamp()
        os.utime(sidecar, (stamp, stamp))

        # Corrupt the older copy so _verified_local_full_count tries to downgrade it,
        # and acquire a deletion claim right during its digest read.
        corrupt_path = self._paths.local_dir / first.name
        corrupt_path.write_bytes(b"X" * first.size)
        real_digest = scheduler_service.local_payload_digest

        def racing_digest(artifact, local):
            result = real_digest(artifact, local)
            if artifact.artifact_id == first.artifact_id and not scheduler.catalog.is_deletion_claimed(first.artifact_id):
                scheduler.catalog.claim_deletion(first, actor="scheduler", now=self.now)
            return result

        with patch.object(scheduler_service, "local_payload_digest", side_effect=racing_digest):
            second = scheduler.run_now("full")

        self.assertEqual(scheduler.catalog.get(second.artifact_id), second)
        self.assertTrue(scheduler.catalog.is_deletion_claimed(first.artifact_id))
        self.assertTrue(scheduler.catalog.get(first.artifact_id).verified)
        self.assertTrue(sidecar.exists())
        status = json.loads(self._paths.status_file.read_text(encoding="utf-8"))
        self.assertTrue(status["classes"]["full"]["ok"])
        self.assertEqual(status["classes"]["full"]["artifact_id"], second.artifact_id)

    def test_concurrent_sqlite_deletion_claim_cannot_cost_last_history_sidecar(self) -> None:
        import sqlite3

        from history_service.backup_archive.catalog import ArtifactCatalog

        scheduler = self.make({"full": {"enabled": True, "local_keep": 20}})
        earlier = []
        for _ in range(13):
            earlier.append(scheduler.run_now("full"))
            self.now += timedelta(days=1)

        sidecar = self._paths.history_backup_dir / "history-20260922T030000Z.sqlite3"
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_bytes(b"last required sidecar snapshot")
        stamp = (self.now - timedelta(days=2)).timestamp()
        os.utime(sidecar, (stamp, stamp))

        # Interleaving 1: a second SQLite connection claims one of the 14 FULLs
        # right after candidate digest checks finish and before sidecar cleanup
        # acquires the catalog write fence. Cleanup must count 13 and keep the sidecar.
        with ArtifactCatalog(scheduler.catalog.path) as peer:
            real_verify = scheduler._verify_local_full_candidates
            claimed = {"done": False}

            def verify_then_peer_claim(digests=None):
                verified = real_verify(digests)
                if not claimed["done"]:
                    claimed["done"] = True
                    peer.claim_deletion(earlier[0], actor="other-worker", now=self.now)
                return verified

            with patch.object(scheduler, "_verify_local_full_candidates", side_effect=verify_then_peer_claim):
                fourteenth = scheduler.run_now("full")

            self.assertEqual(scheduler.catalog.get(fourteenth.artifact_id), fourteenth)
            self.assertTrue(scheduler.catalog.is_deletion_claimed(earlier[0].artifact_id))
            self.assertTrue(sidecar.exists(), "concurrent SQLite deletion claim cost the last required sidecar")
            self.assertEqual(scheduler._verified_local_full_count(), 13)

            # Interleaving 2: while sidecar removal runs inside the catalog write fence,
            # a second SQLite connection cannot claim a FULL until cleanup commits.
            peer.release_deletion(earlier[0].artifact_id)
            self.now += timedelta(days=1)
            peer._connection.execute("PRAGMA busy_timeout = 50")
            real_remove = scheduler._remove_replaced_history_snapshots
            blocked_errors: list[sqlite3.OperationalError] = []

            def remove_while_probing_peer(replacement_at, *, keep_count):
                try:
                    peer.claim_deletion(earlier[0], actor="other-worker", now=self.now)
                except sqlite3.OperationalError as exc:
                    blocked_errors.append(exc)
                return real_remove(replacement_at, keep_count=keep_count)

            with patch.object(scheduler, "_remove_replaced_history_snapshots", side_effect=remove_while_probing_peer):
                scheduler.run_now("full")

            self.assertEqual(len(blocked_errors), 1, "sidecar cleanup must hold SQLite BEGIN IMMEDIATE against peer claims")
            self.assertIn("locked", str(blocked_errors[0]).lower())
            self.assertFalse(sidecar.exists())
            # After the fence commits, peer claims succeed normally.
            peer.claim_deletion(earlier[0], actor="other-worker", now=self.now)
            self.assertTrue(scheduler.catalog.is_deletion_claimed(earlier[0].artifact_id))


class SchedulerApiDeletionClaimTests(SchedulerTestBase):
    def test_verify_returns_409_when_deletion_is_claimed_for_damaged_missing_or_intact_copy(self) -> None:
        from history_service.backup_scheduler.api import build_app

        scheduler = self.make({"full": {"enabled": True}})
        older = scheduler.run_now("full")
        self.now += timedelta(days=1)
        scheduler.run_now("full")
        app = build_app(scheduler)

        scheduler.catalog.claim_deletion(older, actor="scheduler", now=self.now)
        local_path = self._paths.local_dir / older.name

        # 1. Intact copy under held deletion claim -> 409 (not swallowed as 200 ok=False).
        status, body = asgi_call(app, "POST", f"/internal/backups/{older.artifact_id}/verify")
        self.assertEqual(status, 409, body)
        self.assertIn("being deleted", json.loads(body)["detail"])
        self.assertTrue(scheduler.catalog.get(older.artifact_id).verified)
        self.assertIsNone(scheduler.detail(older.artifact_id)["last_verify"])

        # 2. Damaged copy under held deletion claim -> 409 (not 500).
        local_path.write_bytes(b"Z" * older.size)
        status, body = asgi_call(app, "POST", f"/internal/backups/{older.artifact_id}/verify")
        self.assertEqual(status, 409, body)
        self.assertIn("being deleted", json.loads(body)["detail"])
        self.assertTrue(scheduler.catalog.get(older.artifact_id).verified)
        self.assertIsNone(scheduler.detail(older.artifact_id)["last_verify"])

        # 3. Missing local copy under held deletion claim -> 409 (not 500).
        local_path.unlink()
        status, body = asgi_call(app, "POST", f"/internal/backups/{older.artifact_id}/verify")
        self.assertEqual(status, 409, body)
        self.assertIn("being deleted", json.loads(body)["detail"])
        self.assertTrue(scheduler.catalog.get(older.artifact_id).verified)
        self.assertIsNone(scheduler.detail(older.artifact_id)["last_verify"])

    def test_unpreserve_returns_200_when_tombstoned_right_after_commit(self) -> None:
        from history_service.backup_archive.catalog import ArtifactCatalog
        from history_service.backup_scheduler.api import build_app

        scheduler = self.make({"full": {"enabled": True}})
        older = scheduler.run_now("full")
        self.now += timedelta(days=1)
        scheduler.run_now("full")
        app = build_app(scheduler)

        status, _ = asgi_call(
            app,
            "POST",
            f"/internal/backups/{older.artifact_id}/preserve",
            {"reason": "hold"},
            {"X-Backup-Actor": "alice"},
        )
        self.assertEqual(status, 200)

        original_write = scheduler.catalog._write
        armed = {"fire": True}

        @contextlib.contextmanager
        def racing_write():
            with original_write() as connection:
                yield connection
            if armed["fire"]:
                armed["fire"] = False
                with ArtifactCatalog(scheduler.catalog.path) as peer:
                    peer.record_deletion(older.artifact_id, reason="concurrent groom", actor="scheduler", now=self.now)

        scheduler.catalog._write = racing_write  # type: ignore[method-assign]
        try:
            status, body = asgi_call(
                app,
                "DELETE",
                f"/internal/backups/{older.artifact_id}/preserve",
                headers={"X-Backup-Actor": "alice"},
            )
        finally:
            scheduler.catalog._write = original_write  # type: ignore[method-assign]

        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["artifact"]["preserved"])
        self.assertIsNone(scheduler.catalog.get(older.artifact_id))


if __name__ == "__main__":
    unittest.main()
