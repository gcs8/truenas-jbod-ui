"""Synthetic regression coverage for destructive admin operations."""
import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml
from fastapi import HTTPException
from fastapi.routing import APIRoute
from admin_service.config import AdminSettings
from admin_service.routes import build_router
from app.config import Settings, SystemConfig, TrueNASConfig
from app.models.domain import DemoSystemRequest, HistoryAdoptRequest
from app.services.demo_system_factory import DemoSystemFactory
from history_service.store import HistoryStore
from tests.wait_bounds import HANG_TIMEOUT_SECONDS, wait_until


class DemoCollisionTests(unittest.TestCase):
    def test_collisions_preserve_both_files_even_with_stale_settings(self):
        for collision in ("system", "profile"):
            for replace in (False, True):
                with self.subTest(collision=collision, replace=replace), tempfile.TemporaryDirectory() as tmp:
                    config = Path(tmp) / "config.yaml"
                    profiles = Path(tmp) / "profiles.yaml"
                    config.write_text(yaml.safe_dump({"systems": [{"id": "demo-builder-lab", "label": "Keep", "truenas": {"host": "https://example.invalid"}}] if collision == "system" else []}))
                    profiles.write_text(yaml.safe_dump({"profiles": [{"id": "demo-builder-lab-chassis", "label": "Keep", "rows": 1, "columns": 1}] if collision == "profile" else []}))
                    before = (config.read_bytes(), profiles.read_bytes())
                    factory = DemoSystemFactory(str(config), str(profiles))
                    with self.assertRaisesRegex(ValueError, "already exists"):
                        factory.create_demo_system(DemoSystemRequest(replace_existing=replace), Settings(systems=[], profiles=[]))
                    self.assertEqual((config.read_bytes(), profiles.read_bytes()), before)

    def test_long_demo_id_cannot_overwrite_a_truncated_profile_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, profiles = Path(tmp) / "config.yaml", Path(tmp) / "profiles.yaml"
            config.write_text("systems: []\n")
            system_id = "a" * 256
            profiles.write_text(yaml.safe_dump({"profiles": [{"id": system_id, "label": "Keep", "rows": 1, "columns": 1}]}))
            before = config.read_bytes(), profiles.read_bytes()
            factory = DemoSystemFactory(str(config), str(profiles))
            with self.assertRaises(ValueError):
                factory.create_demo_system(DemoSystemRequest(system_id=system_id), Settings(systems=[], profiles=[]))
            self.assertEqual((config.read_bytes(), profiles.read_bytes()), before)

    def test_legacy_single_system_is_not_silently_displaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, profiles = Path(tmp) / "config.yaml", Path(tmp) / "profiles.yaml"
            config.write_text("truenas:\n  host: https://legacy.example.invalid\nsystems: []\n")
            profiles.write_text("profiles: []\n")
            before = config.read_bytes(), profiles.read_bytes()
            factory = DemoSystemFactory(str(config), str(profiles))
            with self.assertRaisesRegex(ValueError, "legacy"):
                factory.create_demo_system(DemoSystemRequest(), Settings(systems=[], profiles=[]))
            self.assertEqual((config.read_bytes(), profiles.read_bytes()), before)

    def test_failed_system_save_rolls_back_new_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, profiles = Path(tmp) / "config.yaml", Path(tmp) / "profiles.yaml"
            config.write_text("systems: []\n")
            profiles.write_text("# preserve bytes\nprofiles: []\n")
            factory = DemoSystemFactory(str(config), str(profiles))
            before = config.read_bytes(), profiles.read_bytes()
            with patch.object(factory.system_service, "save_system", side_effect=ValueError("synthetic failure")):
                with self.assertRaises(ValueError):
                    factory.create_demo_system(DemoSystemRequest(), Settings(systems=[], profiles=[]))
            self.assertEqual((config.read_bytes(), profiles.read_bytes()), before)


class PurgeProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = HistoryStore(str(Path(self.tmp.name) / "history.db"))
        # Alert rules participate in the existing history ownership lifecycle.
        with self.store._connect() as connection:
            columns = [row[1] for row in connection.execute("PRAGMA table_info(slot_events)")]
        self.assertIn("system_id", columns)
        self.settings = Settings(systems=[])
        self.routes = {r.path: r.endpoint for r in build_router(AdminSettings()).routes if isinstance(r, APIRoute)}
        self.preview = self.routes["/api/admin/history/orphaned"]
        self.purge = self.routes["/api/admin/history/purge-orphaned"]

    def seed(self, system_id):
        with self.store._connect() as connection:
            connection.execute("INSERT INTO slot_events (observed_at, system_id, enclosure_key, slot, slot_label, event_type, details_json) VALUES ('2026-01-01T00:00:00Z', ?, 'synthetic', 1, 'Bay 1', 'inserted', '{}')", (system_id,))

    def run_with_store(self, coroutine):
        with patch("admin_service.routes.reload_app_settings", return_value=self.settings), patch("admin_service.routes.get_history_store", return_value=self.store):
            return asyncio.run(coroutine)

    @contextmanager
    def held_scan(self):
        """Hold the first snapshot after reading SQLite, not its transaction."""
        captured, release = threading.Event(), threading.Event()
        exact = self.store.list_history_system_summaries

        def read():
            rows = exact()
            if not captured.is_set():
                captured.set()
                if not release.wait(HANG_TIMEOUT_SECONDS):
                    raise AssertionError("snapshot was not released")
            return rows

        with patch.object(self.store, "list_history_system_summaries", side_effect=read) as scan:
            try:
                yield captured, release, scan
            finally:
                release.set()

    async def defer_listing(self, captured):
        with patch("admin_service.routes.HISTORY_LIST_WAIT_SECONDS", 0):
            self.assertEqual((await self.preview()).status_code, 202)
        self.assertTrue(await asyncio.to_thread(captured.wait, HANG_TIMEOUT_SECONDS))

    async def join_listing(self, release):
        # The explicit request acquires the running scan before the loop releases it.
        asyncio.get_running_loop().call_soon(release.set)
        response = await self.preview(wait_for_preview=True)
        self.assertEqual(response.status_code, 200)
        return json.loads(response.body)

    def test_explicit_preview_joins_passive_scan_and_cached_token_rechecks_counts(self):
        self.seed("removed-one")

        async def scenario():
            with self.held_scan() as (captured, release, scan):
                await self.defer_listing(captured)
                self.seed("removed-one")
                joined = await self.join_listing(release)
                cached = json.loads((await self.preview()).body)
                self.assertEqual(scan.call_count, 1)
                self.assertEqual(joined["orphaned_systems"][0]["total_rows"], 1)
                self.assertEqual(cached["orphaned_systems"], joined["orphaned_systems"])
                self.assertNotEqual(cached["purge_preview_token"], joined["purge_preview_token"])
                with patch.object(self.store, "purge_orphaned_history", wraps=self.store.purge_orphaned_history) as purge:
                    with self.assertRaises(HTTPException) as rejected:
                        await self.purge({"preview_token": cached["purge_preview_token"], "confirm_irreversible": True})
                    self.assertEqual(rejected.exception.status_code, 409)
                    purge.assert_called_once_with([], expected_summaries=cached["orphaned_systems"])
            self.assertEqual(self.store.list_history_system_summaries()[0]["total_rows"], 2)

        self.run_with_store(scenario())

    def test_deferred_listing_expires_sixty_seconds_after_completion(self):
        self.seed("removed-one")

        async def scenario():
            loop = asyncio.get_running_loop()
            with self.held_scan() as (captured, release, scan), patch.object(loop, "time", return_value=100) as clock:
                await self.defer_listing(captured)
                clock.return_value = 120
                await self.join_listing(release)
                self.seed("removed-one")
                clock.return_value = 179.999
                cached = json.loads((await self.preview()).body)
                self.assertEqual(cached["orphaned_systems"][0]["total_rows"], 1)
                self.assertEqual(scan.call_count, 1)
                clock.return_value = 180
                fresh = json.loads((await self.preview()).body)
                self.assertEqual(fresh["orphaned_systems"][0]["total_rows"], 2)
                self.assertEqual(scan.call_count, 2)

        self.run_with_store(scenario())

    def test_mutation_during_short_wait_does_not_issue_stale_purge_token(self):
        self.seed("removed-one")

        async def scenario():
            token = json.loads((await self.preview()).body)["purge_preview_token"]
            with self.held_scan() as (captured, release, scan), patch(
                "admin_service.routes.HISTORY_LIST_WAIT_SECONDS", HANG_TIMEOUT_SECONDS,
            ):
                waiting = asyncio.create_task(self.preview())
                self.assertTrue(await asyncio.to_thread(captured.wait, HANG_TIMEOUT_SECONDS))
                purged = await self.purge({"preview_token": token, "confirm_irreversible": True})
                self.assertEqual(json.loads(purged.body)["summary"]["total_rows"], 1)
                release.set()
                response = await waiting
                self.assertEqual(response.status_code, 202)
                progress = json.loads(response.body)
                self.assertEqual(progress["status"], "counting")
                self.assertNotIn("orphaned_systems", progress)
                self.assertNotIn("purge_preview_token", progress)
                self.assertEqual(json.loads((await self.preview()).body)["orphaned_systems"], [])
                self.assertEqual(scan.call_count, 2)

        self.run_with_store(scenario())

    def test_delete_with_purge_invalidates_completed_listing(self):
        self.seed("removed-one")
        delete = self.routes["/api/admin/system-setup/{system_id}"]
        self.settings.systems = [SystemConfig(id="removed-one", label="Saved", truenas=TrueNASConfig())]

        def remove(system_id):
            self.settings.systems.clear()
            return "Saved", None

        async def scenario():
            with self.held_scan() as (captured, release, scan), patch(
                "admin_service.routes.SystemSetupService",
            ) as setup, patch("admin_service.routes.get_runtime_service"), patch(
                "admin_service.routes.build_runtime_payload", return_value={},
            ):
                setup.return_value.delete_system.side_effect = remove
                await self.defer_listing(captured)
                self.assertEqual((await self.join_listing(release))["orphaned_systems"], [])
                response = await delete("removed-one", purge_history=True)
                self.assertEqual(json.loads(response.body)["history_purge"]["summary"]["total_rows"], 1)
                self.assertEqual(json.loads((await self.preview()).body)["orphaned_systems"], [])
                self.assertEqual(scan.call_count, 2)

        self.run_with_store(scenario())

    def test_backup_import_invalidates_completed_listing(self):
        archive = Path(self.tmp.name) / "upload" / "backup"
        archive.parent.mkdir()
        archive.write_bytes(b"synthetic")
        request = SimpleNamespace(headers={
            "X-Backup-Inspection-Receipt": "receipt", "X-Backup-Expected-Encryption": "plaintext",
        })
        restore = self.routes["/api/admin/backup/import"]

        def import_bundle(*args, **kwargs):
            self.seed("restored")
            return {"ok": True}, SimpleNamespace(stopped_containers=[], restarted_containers=[], restart_failures={})

        async def scenario():
            with (
                self.held_scan() as (captured, release, scan),
                patch("admin_service.routes.stream_limited_request_body_to_file", return_value=archive),
                patch("admin_service.routes.get_backup_receipt_store"),
                patch("admin_service.routes.get_maintenance_service") as maintenance,
                patch("admin_service.routes.record_config_change"),
                patch("admin_service.routes.get_runtime_service"),
                patch("admin_service.routes.build_runtime_payload", return_value={}),
            ):
                maintenance.return_value.import_bundle_from_file.side_effect = import_bundle
                await self.defer_listing(captured)
                self.assertEqual((await self.join_listing(release))["orphaned_systems"], [])
                response = await restore(request, stop_services=False, restart_services=False)
                self.assertTrue(json.loads(response.body)["ok"])
                rows = json.loads((await self.preview()).body)["orphaned_systems"]
                self.assertEqual([(r["system_id"], r["total_rows"]) for r in rows], [("restored", 1)])
                self.assertEqual(scan.call_count, 2)

        self.run_with_store(scenario())

    def test_adoption_refresh_cannot_join_listing_that_predates_commit(self):
        self.seed("removed-one")
        self.settings.systems = [SystemConfig(id="target", label="Target", truenas=TrueNASConfig())]
        adopt = self.routes["/api/admin/history/adopt-removed-system"]
        writing, commit = threading.Event(), threading.Event()
        original = self.store.adopt_system_history

        def paused_adopt(*args, **kwargs):
            writing.set()
            if not commit.wait(HANG_TIMEOUT_SECONDS):
                raise AssertionError("adoption was not released")
            return original(*args, **kwargs)

        async def scenario():
            with patch.object(self.store, "adopt_system_history", side_effect=paused_adopt):
                payload = HistoryAdoptRequest(source_system_id="removed-one", target_system_id="target")
                adoption = asyncio.create_task(adopt(payload))
                try:
                    self.assertTrue(await asyncio.to_thread(writing.wait, HANG_TIMEOUT_SECONDS))
                    with self.held_scan() as (captured, release, scan):
                        await self.defer_listing(captured)
                        commit.set()
                        # The old worker remains held until the post-write scan starts.
                        await wait_until(lambda: scan.call_count >= 2 or adoption.done())
                        self.assertEqual(scan.call_count, 2, "adoption reused the pre-commit snapshot")
                        release.set()
                finally:
                    commit.set()
                    response = await adoption
                self.assertEqual(json.loads(response.body)["orphaned_systems"], [])
            self.assertEqual(self.store.list_history_system_summaries()[0]["system_id"], "target")

        self.run_with_store(scenario())

    def test_cold_listing_returns_progress_then_the_exact_completed_scan(self):
        self.seed("removed-one")
        release, counted = threading.Event(), threading.Event()
        exact = self.store.list_history_system_summaries

        def blocked():
            release.wait(5)
            result = exact()
            counted.set()
            return result

        async def scenario():
            with patch.object(self.store, "list_history_system_summaries", side_effect=blocked) as scan:
                try:
                    pending = await asyncio.gather(self.preview(), self.preview())
                    for response in pending:
                        self.assertEqual(response.status_code, 202, "the list must settle before the scan")
                        payload = json.loads(response.body)
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                        self.assertEqual(payload["status"], "counting")
                        self.assertGreaterEqual(payload["elapsed_seconds"], 0)
                        self.assertNotIn("orphaned_systems", payload)
                        self.assertNotIn("purge_preview_token", payload)
                finally:
                    release.set()
                # A different request can collect a scan that finished with no waiter.
                self.assertTrue(await asyncio.to_thread(counted.wait, 5))
                response = await self.preview()
                async with asyncio.timeout(5):
                    while response.status_code == 202:
                        await asyncio.sleep(0.01)
                        response = await self.preview()
                ready = json.loads(response.body)
                self.assertEqual(scan.call_count, 1)
                self.assertEqual([(s["system_id"], s["total_rows"]) for s in ready["orphaned_systems"]], [("removed-one", 1)])
                self.seed("removed-one")
                fresh = json.loads((await self.preview(wait_for_preview=True)).body)
                self.assertEqual(fresh["orphaned_systems"][0]["total_rows"], 2)
                with self.assertRaisesRegex(HTTPException, "Preview again"):
                    await self.purge({"preview_token": ready["purge_preview_token"], "confirm_irreversible": True})
                result = await self.purge({"preview_token": fresh["purge_preview_token"], "confirm_irreversible": True})
                self.assertEqual(json.loads(result.body)["summary"]["total_rows"], 2)
                self.assertEqual(json.loads((await self.preview()).body)["orphaned_systems"], [])

        self.run_with_store(scenario())

    def test_deferred_failure_is_reported_without_a_proof_and_next_read_recovers(self):
        release = threading.Event()
        calls = 0

        def scan():
            nonlocal calls
            calls += 1
            if calls == 1:
                release.wait(5)
                raise RuntimeError("synthetic read failure")
            return []

        async def scenario():
            with patch.object(self.store, "list_history_system_summaries", side_effect=scan):
                try:
                    self.assertEqual((await self.preview()).status_code, 202)
                finally:
                    release.set()
                with self.assertRaises(HTTPException) as rejected:
                    async with asyncio.timeout(5):
                        while (await self.preview()).status_code == 202:
                            await asyncio.sleep(0.01)
                self.assertEqual(rejected.exception.status_code, 500)
                self.assertEqual(rejected.exception.detail, "Unable to inspect orphaned history; see admin logs.")
                self.assertEqual(json.loads((await self.preview()).body)["orphaned_systems"], [])
                self.assertEqual(calls, 2)

        self.run_with_store(scenario())

    def test_purge_requires_preview_proof(self):
        self.seed("removed-one")
        with self.assertRaises(HTTPException) as caught:
            self.run_with_store(self.purge({}))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertTrue(self.store.list_history_system_summaries())

    def test_changed_row_count_requires_new_preview(self):
        self.seed("removed-one")
        preview = json.loads(self.run_with_store(self.preview()).body)
        self.seed("removed-one")
        with self.assertRaises(HTTPException) as caught:
            self.run_with_store(self.purge({"preview_token": preview["purge_preview_token"], "confirm_irreversible": True}))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.store.list_history_system_summaries()[0]["total_rows"], 2)

    def test_adopted_history_is_preserved_when_old_preview_is_submitted(self):
        self.seed("removed-one")
        preview = json.loads(self.run_with_store(self.preview()).body)
        self.store.adopt_system_history("removed-one", "saved-target")
        with self.assertRaises(HTTPException) as caught:
            self.run_with_store(self.purge({"preview_token": preview["purge_preview_token"], "confirm_irreversible": True}))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.store.list_history_system_summaries()[0]["system_id"], "saved-target")

    def test_missing_explicit_confirmation_preserves_rows(self):
        self.seed("removed-one")
        preview = json.loads(self.run_with_store(self.preview()).body)
        with self.assertRaises(HTTPException) as caught:
            self.run_with_store(self.purge({"preview_token": preview["purge_preview_token"]}))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.store.list_history_system_summaries()[0]["total_rows"], 1)

    def test_newest_name_is_shown_after_a_rename_and_the_purge_accepts_it(self):
        def observed(system_id, label, day):
            with self.store._connect() as connection:
                connection.execute("INSERT INTO metric_samples (observed_at, system_id, system_label, enclosure_key, slot, slot_label, metric_name, value_integer) VALUES (?, ?, ?, 'synthetic', 1, 'Bay 1', 'temperature', 30)", (day, system_id, label))

        observed("removed-one", "Zeta old", "2026-01-01T00:00:00+00:00")
        self.run_with_store(self.preview())  # The next count builds on this one.
        observed("removed-one", "Alpha new", "2026-02-01T00:00:00+00:00")
        observed("removed-one", None, "2026-02-02T00:00:00+00:00")
        with self.store._connect() as connection:  # A bay that was gone before the rename.
            connection.execute("INSERT INTO slot_state_current (system_id, system_label, enclosure_key, slot, slot_label, present, identify_active, last_seen_at) VALUES ('removed-one', 'Zeta old', 'synthetic', 2, 'Bay 2', 1, 0, '2026-01-01T00:00:00+00:00')")
        preview = json.loads(self.run_with_store(self.preview()).body)
        self.assertEqual([(s["system_label"], s["total_rows"]) for s in preview["orphaned_systems"]], [("Alpha new", 4)])
        result = json.loads(self.run_with_store(self.purge({"preview_token": preview["purge_preview_token"], "confirm_irreversible": True})).body)
        self.assertEqual(result["summary"]["total_rows"], 4)

    def test_preview_comparison_holds_sqlite_write_transaction(self):
        self.seed("removed-one")
        expected = self.store.list_history_system_summaries()
        original = self.store._list_history_system_summaries
        observations = []

        def observe(connection, **kwargs):
            observations.append(connection.in_transaction)
            return original(connection, **kwargs)

        with patch.object(self.store, "_list_history_system_summaries", side_effect=observe):
            self.store.purge_orphaned_history([], expected_summaries=expected)
        self.assertEqual(observations, [True])

    def test_changed_candidate_set_requires_repreview_then_exact_delete(self):
        self.seed("removed-one")
        preview = json.loads(self.run_with_store(self.preview()).body)
        self.assertIn("purge_preview_token", preview)
        self.seed("removed-two")
        with self.assertRaises(HTTPException) as caught:
            self.run_with_store(self.purge({"preview_token": preview["purge_preview_token"], "confirm_irreversible": True}))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(len(self.store.list_history_system_summaries()), 2)
        preview = json.loads(self.run_with_store(self.preview()).body)
        result = json.loads(self.run_with_store(self.purge({"preview_token": preview["purge_preview_token"], "confirm_irreversible": True})).body)
        self.assertEqual(sorted(result["summary"]["removed_system_ids"]), ["removed-one", "removed-two"])
        self.assertEqual(self.store.list_history_system_summaries(), [])
        with self.assertRaises(HTTPException):
            self.run_with_store(self.purge({"preview_token": preview["purge_preview_token"], "confirm_irreversible": True}))


class AdminOriginNoticeTests(unittest.TestCase):
    """#1972: unlisted hosts warn on load with the exact setting while POST stays 403."""

    def test_unlisted_host_warns_on_load_with_exact_setting_and_still_refuses_writes(self) -> None:
        import importlib.util
        import os
        if importlib.util.find_spec("fcntl") is None:
            self.skipTest("Admin app startup requires POSIX fcntl")
        import tests.admin_test_env  # noqa: F401
        from admin_service.config import get_admin_settings
        from admin_service.main import create_app
        from app.config import get_settings

        async def no_runtime(*_args, **_kwargs) -> dict:
            return {"available": False, "containers": []}

        async def request(app, method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, str]:
            messages: list[dict] = []
            sent = False

            async def receive() -> dict:
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message: dict) -> None:
                messages.append(message)

            await app(
                {
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
                    "query_string": b"", "root_path": "",
                    "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
                    "client": ("192.0.2.5", 12345), "server": ("nas-admin.example.test", 8082),
                },
                receive, send,
            )
            status = next(m["status"] for m in messages if m["type"] == "http.response.start")
            raw = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
            return status, raw.decode("utf-8", errors="replace")

        # This app's own History settings must not reach later tests.
        from admin_service.route_support import get_history_settings, get_history_store
        for cache in (get_history_settings, get_history_store):
            cache.cache_clear()
            self.addCleanup(cache.cache_clear)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.yaml"
            cfg.write_text("systems: []\n", encoding="utf-8")
            base_env = {
                "APP_CONFIG_PATH": str(cfg),
                "HISTORY_SQLITE_PATH": str(root / "history.db"),
                "ADMIN_HOST_PREP_TEMP_DIR": str(root / "host-prep"),
                "BACKUP_CONFIG_ENABLED": "false",
            }
            with patch("admin_service.route_support.build_runtime_payload", no_runtime):
                with patch.dict(os.environ, base_env, clear=True):
                    get_settings.cache_clear()
                    get_admin_settings.cache_clear()
                    app = create_app()
                    status_get, html = asyncio.run(request(app, "GET", "/", {"Host": "nas-admin.example.test:8082"}))
                    status_state, state_raw = asyncio.run(request(app, "GET", "/api/admin/state", {"Host": "nas-admin.example.test:8082"}))
                    status_post, _ = asyncio.run(request(
                        app, "POST", "/api/admin/system-setup",
                        {"Host": "nas-admin.example.test:8082", "Origin": "http://nas-admin.example.test:8082", "Content-Type": "application/json"},
                        b"{}",
                    ))
                    _, ip_state = asyncio.run(request(app, "GET", "/api/admin/state", {"Host": "192.0.2.10:8082"}))
                    _, local_state = asyncio.run(request(app, "GET", "/api/admin/state", {"Host": "localhost:8082"}))
                self.assertEqual((status_get, status_state, status_post), (200, 200, 403))
                self.assertIn("ADMIN_ALLOWED_HOSTS=nas-admin.example.test", html)
                self.assertIn("ADMIN_ALLOWED_HOSTS=nas-admin.example.test", json.loads(state_raw)["admin"]["write_origin_notice"])
                self.assertIsNone(json.loads(ip_state)["admin"]["write_origin_notice"])
                self.assertIsNone(json.loads(local_state)["admin"]["write_origin_notice"])

                with patch.dict(os.environ, {**base_env, "ADMIN_ALLOWED_HOSTS": "nas-admin.example.test"}, clear=True):
                    get_settings.cache_clear()
                    get_admin_settings.cache_clear()
                    app = create_app()
                    _, allowed_state = asyncio.run(request(app, "GET", "/api/admin/state", {"Host": "nas-admin.example.test:8082"}))
                self.assertIsNone(json.loads(allowed_state)["admin"]["write_origin_notice"])
                self.assertEqual(json.loads(allowed_state)["admin"]["accepted_origin"], "http://nas-admin.example.test:8082")
            get_settings.cache_clear()
            get_admin_settings.cache_clear()
