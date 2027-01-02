"""SMART metric failures stay visible and retryable (#1205).

A history pass that cannot read SMART metrics must not report that work as
collected. Healthy scopes keep their own samples, but failed scopes stay
degraded and are retried on the next pass instead of waiting a whole cadence.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import tempfile
from contextlib import closing
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from history_service.collector import HistoryCollector, ScopeSnapshot
from history_service.config import HistorySettings
from history_service.diagnostics import HistorySourceError
from history_service.store import HistoryStore
from history_service.domain import isoformat_utc, utcnow

TOTAL_FAILURE_REASON = "No history SMART metrics could be collected; every SMART request failed."
PARTIAL_FAILURE_REASON = "Some history SMART metric requests failed; metric collection was partial."


def _scope(system_id: str, enclosure_id: str, device: str) -> ScopeSnapshot:
    return ScopeSnapshot(
        system_id=system_id,
        system_label=f"{system_id} label",
        enclosure_id=enclosure_id,
        enclosure_label="Front Shelf",
        snapshot={
            "selected_system_id": system_id,
            "selected_system_label": f"{system_id} label",
            "selected_enclosure_id": enclosure_id,
            "selected_enclosure_label": "Front Shelf",
            "slots": [
                {
                    "slot": 0,
                    "present": True,
                    "serial": f"SERIAL-{device}",
                    "device_name": device,
                    "state": "OK",
                }
            ],
        },
    )


def _summary(temperature: int = 31) -> dict[int, dict[str, Any]]:
    return {
        0: {
            "available": True,
            "temperature_c": temperature,
            "power_on_hours": 1200,
            "bytes_read": 10,
            "bytes_written": 20,
        }
    }


def _non_string_observations() -> dict[str, str]:
    observed_at = "2026-01-01T00:00:00+00:00"

    def encoded(**fields: object) -> str:
        return json.dumps(
            {
                "temperature_c": {
                    "state": "unavailable",
                    "observed_at": observed_at,
                    **fields,
                }
            }
        )

    return {
        "state list": encoded(state=[]),
        "state object": encoded(state={}),
        "reason code list": encoded(reason_code=[]),
        "reason code object": encoded(reason_code={}),
        "observed at number": encoded(observed_at=1),
        "observed at list": encoded(observed_at=[]),
    }


class SmartMetricFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.store = HistoryStore(str(self.temp_dir / "history.db"))
        self.store.create_backup = MagicMock(return_value=None)  # type: ignore[method-assign]
        self.collector = HistoryCollector(
            HistorySettings(
                sqlite_path=str(self.temp_dir / "history.db"),
                backup_dir=str(self.temp_dir / "backups"),
                startup_grace_seconds=0,
                release_check_enabled=False,
            ),
            self.store,
        )
        self.collector._run_retention_if_due = MagicMock()  # type: ignore[method-assign]
        self.healthy = _scope("healthy-system", "enc-a", "da0")
        self.failing = _scope("failing-system", "enc-b", "da1")

    def _metric_rows(self, system_id: str | None = None) -> int:
        if system_id is None:
            return self.store.counts()["metric_sample_count"]
        with closing(sqlite3.connect(self.temp_dir / "history.db")) as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM metric_samples WHERE system_id = ?", (system_id,)
                ).fetchone()[0]
            )

    def _collect_summary(self, summary: dict[int, dict[str, Any]]) -> None:
        self.collector._enumerate_scopes = AsyncMock(return_value=[self.healthy])
        failure = {"side_effect": summary} if isinstance(summary, Exception) else {}
        self.collector._fetch_smart_summaries = AsyncMock(return_value=summary, **failure)
        asyncio.run(
            self.collector.run_once(
                force_fast=True,
                force_slow=True,
                include_due_intervals=False,
            )
        )

    def _set_observations(self, encoded: str) -> None:
        with closing(sqlite3.connect(self.temp_dir / "history.db")) as connection, connection:
            updated = connection.execute(
                """
                UPDATE slot_state_current
                SET metric_observations_json = ?
                WHERE system_id = 'healthy-system' AND enclosure_key = 'enc-a' AND slot = 0
                """,
                (encoded,),
            ).rowcount
        self.assertEqual(updated, 1)

    def _stored_observations(self) -> str:
        with closing(sqlite3.connect(self.temp_dir / "history.db")) as connection:
            return str(
                connection.execute(
                    """
                    SELECT metric_observations_json
                    FROM slot_state_current
                    WHERE system_id = 'healthy-system' AND enclosure_key = 'enc-a' AND slot = 0
                    """
                ).fetchone()[0]
            )

    def _smart_side_effect(self, failing_ids: set[str]):
        async def fetch(scope: ScopeSnapshot, present_slots: list[int], *, force_fresh: bool):
            if scope.system_id in failing_ids:
                raise RuntimeError("synthetic SMART batch timed out")
            return _summary()

        return fetch

    def test_collector_repairs_corrupt_observation_json_and_keeps_recording(self) -> None:
        self._collect_summary(_summary(31))
        invalid_values = {"malformed": "{", **_non_string_observations()}

        for index, (label, encoded) in enumerate(invalid_values.items(), start=34):
            with self.subTest(value=label):
                before = self._metric_rows("healthy-system")
                self._set_observations(encoded)

                self._collect_summary(_summary(index))

                self.assertGreater(self._metric_rows("healthy-system"), before)
                repaired = json.loads(self._stored_observations())
                self.assertEqual(
                    set(repaired),
                    {"annualized_bytes_read", "annualized_bytes_written"},
                )
                self.assertEqual({marker["state"] for marker in repaired.values()}, {"absent"})
                bundle = self.store.get_slot_history_bundle(
                    "healthy-system",
                    "enc-a",
                    0,
                    metric_limits={"temperature_c": 8, "power_on_hours": 8},
                )
                self.assertEqual(bundle["latest_values"]["temperature_c"], index)
                self.assertNotIn("metric_observations", bundle)

    def test_collector_treats_any_validator_exception_as_invalid_sql_input(self) -> None:
        self._collect_summary(_summary(31))
        before = self._metric_rows("healthy-system")

        with patch(
            "history_service.metric_observations.decode_metric_observations",
            side_effect=RuntimeError("synthetic validator failure"),
        ):
            self._collect_summary(_summary(34))

        self.assertGreater(self._metric_rows("healthy-system"), before)

    def test_corrupt_observation_json_is_ignored_by_slot_and_bulk_readers_once(self) -> None:
        from history_service.segment_reader import SegmentedHistoryReader

        self._collect_summary(_summary(31))
        corrupt_values = {
            "malformed": '{"private-provider-detail"',
            **_non_string_observations(),
        }
        limits = {"temperature_c": 8, "power_on_hours": 8}
        since = isoformat_utc(utcnow() - timedelta(hours=1))

        with (
            patch(
                "history_service.metric_observations._corrupt_warning_emitted",
                False,
                create=True,
            ),
            patch("history_service.metric_observations.logger") as observation_logger,
        ):
            for label, corrupt in corrupt_values.items():
                with self.subTest(value=label):
                    self._set_observations(corrupt)
                    for reader in (
                        HistoryStore(str(self.temp_dir / "history.db")),
                        SegmentedHistoryReader(
                            hot_path=self.temp_dir / "history.db",
                            segment_paths=[],
                        ),
                    ):
                        for payload in (
                            reader.get_slot_history_bundle(
                                "healthy-system",
                                "enc-a",
                                0,
                                metric_limits=limits,
                            ),
                            reader.list_scope_history(
                                "healthy-system",
                                "enc-a",
                                slots=[0],
                                metric_limits=limits,
                                since=since,
                            )[0],
                        ):
                            self.assertEqual(payload["latest_values"]["temperature_c"], 31)
                            self.assertEqual(payload["latest_values"]["power_on_hours"], 1200)
                            self.assertNotIn("metric_observations", payload)

        observation_logger.warning.assert_called_once()
        for corrupt in corrupt_values.values():
            self.assertNotIn(corrupt, str(observation_logger.warning.call_args))

    def test_only_a_provably_newer_sample_supersedes_an_outage(self) -> None:
        from history_service.metric_observations import apply_observations

        utc_marker = "2026-11-14T12:00:00+00:00"
        for sample_at, marker_at, keep_reading in (
            ("2026-11-14T20:00:00+09:00", utc_marker, False),
            ("2026-11-14T07:00:00.000001-05:00", utc_marker, True),
            ("2026-11-14T21:00:00+09:00", utc_marker, False),
            (utc_marker, "2026-11-14T07:30:00-05:00", False),
            ("2026-11-15T20:00:00", utc_marker, False),
            ("not-a-time", utc_marker, False),
        ):
            with self.subTest(sample_at=sample_at, marker_at=marker_at):
                name = "temperature_c"
                sample = {"value": 31, "observed_at": sample_at}
                marker = {"state": "unavailable", "observed_at": marker_at}
                bundle = apply_observations(
                    {"latest_values": {name: 31}, "metrics": {name: [sample.copy()]}},
                    json.dumps({name: marker}),
                )
                self.assertEqual(bundle["latest_values"][name], 31 if keep_reading else None)
                self.assertEqual(bundle.get("metric_observations", {}), {} if keep_reading else {name: marker})
                self.assertEqual(bundle["metrics"][name], [sample])

    def test_latest_metric_observation_is_not_a_lifetime_sample(self) -> None:
        from history_service.segment_reader import SegmentedHistoryReader

        self.collector._enumerate_scopes = AsyncMock(return_value=[self.healthy])
        metric = "power_on_hours"
        path = self.temp_dir / "history.db"
        limits = {metric: 8, "temperature_c": 8}
        since = isoformat_utc(utcnow() - timedelta(hours=1))
        for i, (fields, state) in enumerate((
            ({metric: 1200}, None),
            ({metric: None, "unread_fields": [metric, "power_on_days"]}, "refused"),
            ({}, "absent"),
            ({metric: -1}, "invalid"),
            ({metric: 2**40}, "invalid"),
            ({"available": False, "unavailable_reason": "refused"}, "refused"),
            ({metric: 0}, None),
        )):
            with self.subTest(state=state, pass_number=i):
                self.collector._fetch_smart_summaries = AsyncMock(return_value={
                    0: {"available": True, "temperature_c": 30, **fields},
                })
                asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))
                for reader in (HistoryStore(str(path)), SegmentedHistoryReader(hot_path=path, segment_paths=[])):
                    single = reader.get_slot_history_bundle("healthy-system", "enc-a", 0, metric_limits=limits)
                    bulk = reader.list_scope_history("healthy-system", "enc-a", slots=[0], metric_limits=limits, since=since)[0]
                    for payload in (single, bulk):
                        self.assertEqual(payload["latest_values"][metric], None if state else fields[metric])
                        self.assertEqual([s["value"] for s in payload["metrics"][metric]], [0, 1200] if i == 6 else [1200])
                        marker = payload.get("metric_observations", {}).get(metric)
                        if state:
                            self.assertEqual(marker["state"], state)
                            self.assertGreater(marker["observed_at"], payload["metrics"][metric][0]["observed_at"])
                        else:
                            self.assertIsNone(marker)
                    self.assertEqual(single.get("metric_observations"), bulk.get("metric_observations"))
                self.assertEqual(self.collector.status().get("invalid_power_on_hours_count"), sum(n <= i for n in (3, 4)))

    def test_smart_source_failures_reach_the_history_row(self) -> None:
        import json
        from app.config import Settings, SSHConfig, SystemConfig, TrueNASConfig
        from app.models.domain import InventorySnapshot, SlotView
        from app.services.ssh_probe import SSHCommandResult, SSHLocalFailure
        from app.services.truenas_ws import TrueNASAPIError
        from tests.inventory_fixtures import build_inventory_service

        scope = self.healthy
        self.collector._enumerate_scopes = AsyncMock(return_value=[scope])
        cases = (
            ("scale", "timeout", "unavailable"), ("scale", "sudo_denied", "refused"),
            ("linux", "connection_refused", "unavailable"), ("linux", "sudo_password_required", "refused"),
            ("core", "internal_error", "unavailable"), ("core", "auth_failed", "refused"),
            ("quantastor", "timeout", "unavailable"), ("quantastor", "destination_not_approved", "refused"),
            ("scale", "channel_refused", "refused"), ("scale", "host_key_rejected", "refused"),
            ("scale", "protocol_error", "unavailable"), ("scale", "no_output", "unavailable"),
            ("quantastor", "no_result", "unavailable"), ("scale", "no_result", "unavailable"),
        )
        for platform, kind, expected in cases:
            with self.subTest(platform=platform, kind=kind), tempfile.TemporaryDirectory() as directory:
                service = build_inventory_service(
                    Settings(), SystemConfig(id=scope.system_id, truenas=TrueNASConfig.model_validate({"platform": platform}),
                                             ssh=SSHConfig(enabled=True)), AsyncMock(), AsyncMock(), directory,
                )
                slot = SlotView(slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                                serial="SERIAL-da0", enclosure_id=scope.enclosure_id, device_name="da0",
                                smart_device_names=["da0"], raw_status={"disk_raw": {}})
                service.get_snapshot = AsyncMock(return_value=InventorySnapshot(
                    slots=[slot], refresh_interval_seconds=30, selected_enclosure_id=scope.enclosure_id))
                service.truenas_client.fetch_disk_smartctl.side_effect = TrueNASAPIError("synthetic API failure")

                async def failed_commands(planner, *, initial_commands, host):
                    if kind == "no_result":
                        return []
                    return [SSHCommandResult(command=initial_commands[0], ok=False, exit_code=1,
                                             local_failure=None if kind == "no_output" else SSHLocalFailure(kind))]

                service._run_ssh_planned_commands = AsyncMock(side_effect=failed_commands)

                async def fetch_batch(path, *, body, **kwargs):
                    self.assertEqual(path, "/api/slots/smart-batch")
                    items = await service.get_slot_smart_summaries(json.loads(body)["slots"], scope.enclosure_id)
                    return {"summaries": [item.model_dump(mode="json") for item in items]}

                self.collector._fetch_json = AsyncMock(side_effect=fetch_batch)
                asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))
                service._run_ssh_planned_commands.assert_awaited()
                bundle = self.store.get_slot_history_bundle(scope.system_id, scope.enclosure_id, 0,
                                                            metric_limits={"power_on_hours": 2})
                self.assertEqual(bundle["metric_observations"]["power_on_hours"]["state"], expected)
                self.assertEqual(bundle["metrics"]["power_on_hours"], [])

    def test_a_rejected_request_and_an_omitted_bay_are_not_device_absence(self) -> None:
        self.collector._enumerate_scopes = AsyncMock(return_value=[self.healthy])
        limits = {"power_on_hours": 8, "temperature_c": 8}
        def collect(result, *, slow=True):
            self.collector._fetch_smart_summaries = AsyncMock(side_effect=[result])
            asyncio.run(self.collector.run_once(force_fast=True, force_slow=slow, include_due_intervals=False))
        collect(_summary())
        for status_code in (401, 403):
            with self.subTest(status_code=status_code), self.assertRaises(HistorySourceError):
                collect(HistorySourceError.rejected("synthetic denial", status_code=status_code))
            bundle = self.store.get_slot_history_bundle("healthy-system", "enc-a", 0, metric_limits=limits)
            for name in limits:
                marker = bundle["metric_observations"][name]
                self.assertEqual(marker["state"], "unavailable")
                self.assertEqual(marker["reason_code"], "ui_api_auth_failed")
        collect({}, slow=False)
        bundle = self.store.get_slot_history_bundle("healthy-system", "enc-a", 0, metric_limits=limits)
        self.assertEqual(bundle["latest_values"], dict.fromkeys(limits))
        self.assertEqual(bundle["metric_observations"]["power_on_hours"]["reason_code"], "ui_api_auth_failed")
        self.assertNotIn("reason_code", bundle["metric_observations"]["temperature_c"])
        self.assertEqual(bundle["metric_observations"]["temperature_c"]["state"], "unavailable")
        self.assertEqual(bundle["sample_counts"], dict.fromkeys(limits, 1))

    def test_total_smart_failure_is_not_recorded_as_success(self) -> None:
        self.collector._enumerate_scopes = AsyncMock(return_value=[self.failing])  # type: ignore[method-assign]
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._smart_side_effect({"failing-system"})
        )

        with self.assertRaises(HistorySourceError) as raised:
            asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))

        self.assertEqual(str(raised.exception), TOTAL_FAILURE_REASON)
        status = self.collector.status()
        self.assertIsNone(status["last_success_at"])
        self.assertIsNone(status["last_fast_metrics_at"])
        self.assertIsNone(status["last_slow_metrics_at"])
        self.assertEqual(self._metric_rows(), 0)
        self.assertEqual(self.collector.degraded_reason(), TOTAL_FAILURE_REASON)
        failed_stage = next(
            entry for entry in self.collector.last_collection_stage_timings if entry["stage"] == "smart.failed"
        )
        self.assertEqual(failed_stage["system_id"], "failing-system")
        self.assertTrue(failed_stage["force_fresh"])
        self.assertIn("timed out", failed_stage["error"])

    def test_total_smart_failure_is_retried_and_recovers_on_the_next_due_pass(self) -> None:
        self.collector._enumerate_scopes = AsyncMock(return_value=[self.failing])  # type: ignore[method-assign]
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._smart_side_effect({"failing-system"})
        )
        try:
            asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))
        except HistorySourceError:
            pass  # The failed pass itself is covered above; this test is about the retry.

        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._smart_side_effect(set()))  # type: ignore[method-assign]
        asyncio.run(self.collector.run_once(include_due_intervals=True))

        self.collector._fetch_smart_summaries.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertTrue(self.collector._fetch_smart_summaries.await_args.kwargs["force_fresh"])  # type: ignore[attr-defined]
        self.assertGreater(self._metric_rows("failing-system"), 0)
        status = self.collector.status()
        self.assertIsNotNone(status["last_success_at"])
        self.assertIsNotNone(status["last_fast_metrics_at"])
        self.assertIsNotNone(status["last_slow_metrics_at"])
        self.assertIsNone(self.collector.degraded_reason())

    def test_failing_scope_does_not_block_healthy_sibling_and_stays_degraded(self) -> None:
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, self.failing]
        )
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._smart_side_effect({"failing-system"})
        )

        asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))

        status = self.collector.status()
        self.assertIsNotNone(status["last_success_at"])
        self.assertIsNotNone(status["last_fast_metrics_at"])
        self.assertIsNotNone(status["last_slow_metrics_at"])
        self.assertGreater(self._metric_rows("healthy-system"), 0)
        self.assertEqual(self._metric_rows("failing-system"), 0)
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)

    def test_failed_scope_is_retried_before_its_cadence_is_due_again(self) -> None:
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, self.failing]
        )
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._smart_side_effect({"failing-system"})
        )
        asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))
        fast_cadence = self.collector.last_fast_metrics_at
        slow_cadence = self.collector.last_slow_metrics_at

        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._smart_side_effect(set()))  # type: ignore[method-assign]
        asyncio.run(self.collector.run_once(include_due_intervals=True))

        fetch = self.collector._fetch_smart_summaries
        fetch.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertEqual(fetch.await_args.args[0].system_id, "failing-system")  # type: ignore[attr-defined]
        self.assertTrue(fetch.await_args.kwargs["force_fresh"])  # type: ignore[attr-defined]
        self.assertGreater(self._metric_rows("failing-system"), 0)
        # The retry covers the failed scope only; it is not a new cadence pass.
        self.assertEqual(self.collector.last_fast_metrics_at, fast_cadence)
        self.assertEqual(self.collector.last_slow_metrics_at, slow_cadence)
        self.assertIsNone(self.collector.degraded_reason())

    def test_failed_scope_that_leaves_a_complete_census_stops_degrading(self) -> None:
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, self.failing]
        )
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._smart_side_effect({"failing-system"})
        )
        asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)

        self.collector._enumerate_scopes = AsyncMock(return_value=[self.healthy])  # type: ignore[method-assign]
        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._smart_side_effect(set()))  # type: ignore[method-assign]
        asyncio.run(self.collector.run_once(include_due_intervals=True))

        self.collector._fetch_smart_summaries.assert_not_awaited()  # type: ignore[attr-defined]
        self.assertIsNone(self.collector.degraded_reason())

    def test_quick_refresh_does_not_spend_a_pending_slow_retry(self) -> None:
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, self.failing]
        )
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._smart_side_effect({"failing-system"})
        )
        asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))

        # A Quick refresh is fast-only and must never request a fresh SMART read.
        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._smart_side_effect(set()))  # type: ignore[method-assign]
        asyncio.run(
            self.collector.run_once(
                force_fast=True, force_slow=False, include_due_intervals=False, cached_root_only=True
            )
        )

        fetch = self.collector._fetch_smart_summaries
        self.assertTrue(fetch.await_args_list)  # type: ignore[attr-defined]
        self.assertTrue(all(not call.kwargs["force_fresh"] for call in fetch.await_args_list))  # type: ignore[attr-defined]
        # The slow debt is still owed, so the collector stays degraded.
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)

        # The next scheduled pass pays the slow debt with a fresh read.
        fetch.reset_mock()  # type: ignore[attr-defined]
        asyncio.run(self.collector.run_once(include_due_intervals=True))

        fetch.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertEqual(fetch.await_args.args[0].system_id, "failing-system")  # type: ignore[attr-defined]
        self.assertTrue(fetch.await_args.kwargs["force_fresh"])  # type: ignore[attr-defined]
        self.assertIsNone(self.collector.degraded_reason())

    def _leave_failing_scope_owing_a_retry(self, started: datetime) -> None:
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, self.failing]
        )
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._smart_side_effect({"failing-system"})
        )
        with patch("history_service.collector.utcnow", return_value=started):
            asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)

    def _run_one_scheduled_pass(self, now: datetime) -> list[str]:
        """Drive one real scheduler pass and return the run results it reported."""

        results: list[str] = []

        def observe(**kwargs: Any) -> None:
            results.append(kwargs["result"])

        async def stop_after_first_pass() -> None:
            self.collector._stopping.set()
            raise asyncio.TimeoutError

        with (
            patch("history_service.collector.utcnow", return_value=now),
            patch("history_service.collector.observe_history_collection_run", side_effect=observe),
            patch.object(self.collector._stopping, "wait", side_effect=stop_after_first_pass),
            patch("history_service.collector.logger"),
        ):
            asyncio.run(asyncio.wait_for(self.collector._run_loop(), timeout=30))
        return results

    def test_scheduled_retry_that_fails_again_is_not_recorded_as_success(self) -> None:
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_failing_scope_owing_a_retry(started)
        success_at = self.collector.last_success_at
        fast_cadence = self.collector.last_fast_metrics_at
        slow_cadence = self.collector.last_slow_metrics_at
        rows = self._metric_rows()

        # Neither shared cadence is due one second later: only the debt is retried.
        self.collector._fetch_smart_summaries.reset_mock()  # type: ignore[attr-defined]
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=1)):
            with self.assertRaises(HistorySourceError) as raised:
                asyncio.run(self.collector.run_once(include_due_intervals=True))

        self.assertEqual(str(raised.exception), TOTAL_FAILURE_REASON)
        fetch = self.collector._fetch_smart_summaries
        fetch.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertEqual(fetch.await_args.args[0].system_id, "failing-system")  # type: ignore[attr-defined]
        self.assertEqual(self.collector.last_success_at, success_at)
        self.assertEqual(self.collector.last_fast_metrics_at, fast_cadence)
        self.assertEqual(self.collector.last_slow_metrics_at, slow_cadence)
        self.assertEqual(self._metric_rows(), rows)
        self.assertEqual(self.collector.degraded_reason(), TOTAL_FAILURE_REASON)
        # The debt survives the failed retry and is paid by the next good one.
        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._smart_side_effect(set()))  # type: ignore[method-assign]
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=2)):
            asyncio.run(self.collector.run_once(include_due_intervals=True))
        self.collector._fetch_smart_summaries.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertTrue(self.collector._fetch_smart_summaries.await_args.kwargs["force_fresh"])  # type: ignore[attr-defined]
        self.assertGreater(self._metric_rows("failing-system"), 0)
        self.assertIsNone(self.collector.degraded_reason())

    def test_scheduler_counts_a_failed_retry_only_pass_as_a_failure(self) -> None:
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_failing_scope_owing_a_retry(started)
        success_at = self.collector.last_success_at

        results = self._run_one_scheduled_pass(started + timedelta(seconds=1))

        self.assertEqual(results, ["error"])
        self.assertEqual(self.collector.background_consecutive_failures, 1)
        self.assertEqual(self.collector.last_success_at, success_at)
        self.assertEqual(self.collector.last_error, TOTAL_FAILURE_REASON)
        self.assertEqual(self.collector.degraded_reason(), "The last background collection failed.")

    def test_control_scheduler_records_a_successful_retry_only_pass(self) -> None:
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_failing_scope_owing_a_retry(started)
        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._smart_side_effect(set()))  # type: ignore[method-assign]

        results = self._run_one_scheduled_pass(started + timedelta(seconds=1))

        self.assertEqual(results, ["success"])
        self.collector._fetch_smart_summaries.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertEqual(self.collector.background_consecutive_failures, 0)
        self.assertEqual(self.collector.last_success_at, isoformat_utc(started + timedelta(seconds=1)))
        self.assertGreater(self._metric_rows("failing-system"), 0)
        self.assertIsNone(self.collector.degraded_reason())

    def _failing_scope_with_bay(self, *, present: bool, presence_known: bool) -> ScopeSnapshot:
        scope = _scope("failing-system", "enc-b", "da1")
        slot = scope.snapshot["slots"][0]
        slot["present"] = present
        slot["presence_known"] = presence_known
        if not presence_known:
            slot["state"] = "unknown"
        return scope

    def test_unread_bay_occupancy_keeps_the_retry_debt_until_a_real_read(self) -> None:
        # Refs #1295: a pass that could not read the bay's occupancy read no
        # SMART either, so it must not pay or forget the scope's retry debt.
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_failing_scope_owing_a_retry(started)
        self.assertEqual(
            self.collector._pending_smart_metric_scopes.get(("failing-system", "enc-b")),
            frozenset({"fast", "slow"}),
        )

        unread = self._failing_scope_with_bay(present=False, presence_known=False)
        self.collector._enumerate_scopes = AsyncMock(return_value=[self.healthy, unread])  # type: ignore[method-assign]
        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._smart_side_effect(set()))  # type: ignore[method-assign]
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=1)):
            asyncio.run(self.collector.run_once(include_due_intervals=True))

        self.collector._fetch_smart_summaries.assert_not_awaited()  # type: ignore[attr-defined]
        self.assertEqual(
            self.collector._pending_smart_metric_scopes.get(("failing-system", "enc-b")),
            frozenset({"fast", "slow"}),
        )
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)

        # Occupancy is readable again before either cadence is due: the debt
        # is paid by a fresh read, and only then does degradation clear.
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, self.failing]
        )
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=2)):
            asyncio.run(self.collector.run_once(include_due_intervals=True))

        fetch = self.collector._fetch_smart_summaries
        fetch.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertEqual(fetch.await_args.args[0].system_id, "failing-system")  # type: ignore[attr-defined]
        self.assertTrue(fetch.await_args.kwargs["force_fresh"])  # type: ignore[attr-defined]
        self.assertGreater(self._metric_rows("failing-system"), 0)
        self.assertNotIn(("failing-system", "enc-b"), self.collector._pending_smart_metric_scopes)
        self.assertIsNone(self.collector.degraded_reason())

    def test_control_confirmed_empty_bay_settles_the_retry_debt(self) -> None:
        # A bay read as empty is authoritative absence: nothing is left to read.
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_failing_scope_owing_a_retry(started)

        empty = self._failing_scope_with_bay(present=False, presence_known=True)
        self.collector._enumerate_scopes = AsyncMock(return_value=[self.healthy, empty])  # type: ignore[method-assign]
        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._smart_side_effect(set()))  # type: ignore[method-assign]
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=1)):
            asyncio.run(self.collector.run_once(include_due_intervals=True))

        self.collector._fetch_smart_summaries.assert_not_awaited()  # type: ignore[attr-defined]
        self.assertNotIn(("failing-system", "enc-b"), self.collector._pending_smart_metric_scopes)
        self.assertIsNone(self.collector.degraded_reason())

    def _two_bay_failing_scope(self, *, second_bay: str) -> ScopeSnapshot:
        """Failing scope with bay 0 present and bay 1 present, empty or unread."""

        scope = _scope("failing-system", "enc-b", "da1")
        second = {
            "slot": 1,
            "present": second_bay != "empty",
            "serial": "SERIAL-da2",
            "device_name": "da2",
            "state": "OK",
        }
        if second_bay == "unread":
            second["present"] = False
            second["presence_known"] = False
            second["state"] = "unknown"
        elif second_bay == "empty":
            second["presence_known"] = True
            second["serial"] = None
            second["device_name"] = None
        scope.snapshot["slots"].append(second)
        return scope

    def _two_bay_smart_side_effect(self, failing_ids: set[str]):
        async def fetch(scope: ScopeSnapshot, present_slots: list[int], *, force_fresh: bool):
            if scope.system_id in failing_ids:
                raise RuntimeError("synthetic SMART batch timed out")
            return {slot: _summary()[0] for slot in present_slots}

        return fetch

    def _leave_both_bays_owing_a_retry(self, started: datetime) -> None:
        both = self._two_bay_failing_scope(second_bay="present")
        self.collector._enumerate_scopes = AsyncMock(return_value=[self.healthy, both])  # type: ignore[method-assign]
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._two_bay_smart_side_effect({"failing-system"})
        )
        with patch("history_service.collector.utcnow", return_value=started):
            asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)
        self.assertEqual(
            self.collector._pending_smart_metric_scopes.get(("failing-system", "enc-b")),
            frozenset({"fast", "slow"}),
        )

    def test_read_of_one_bay_keeps_the_retry_debt_of_an_unread_sibling(self) -> None:
        # Refs #1401: both bays owe a failed SMART read. The next pass reads
        # bay 0 but cannot read bay 1's occupancy, so bay 1 was not read and
        # its debt and the degradation it causes must stay.
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)

        sibling_unread = self._two_bay_failing_scope(second_bay="unread")
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, sibling_unread]
        )
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._two_bay_smart_side_effect(set())
        )
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=1)):
            asyncio.run(self.collector.run_once(include_due_intervals=True))

        fetch = self.collector._fetch_smart_summaries
        fetch.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertEqual(fetch.await_args.args[1], [0])  # type: ignore[attr-defined]
        self.assertTrue(fetch.await_args.kwargs["force_fresh"])  # type: ignore[attr-defined]
        self.assertEqual(
            self.collector._pending_smart_metric_scopes.get(("failing-system", "enc-b")),
            frozenset({"fast", "slow"}),
        )
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)

        # Bay 0's debt is paid: while bay 1 stays unread there is nothing this
        # scope can pay, so no further SMART read is forced for bay 0.
        fetch.reset_mock()  # type: ignore[attr-defined]
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=2)):
            asyncio.run(self.collector.run_once(include_due_intervals=True))
        fetch.assert_not_awaited()  # type: ignore[attr-defined]
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)

        # Bay 1 is readable again: its own read pays its debt.
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, self._two_bay_failing_scope(second_bay="present")]
        )
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=3)):
            asyncio.run(self.collector.run_once(include_due_intervals=True))
        fetch.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertEqual(fetch.await_args.args[1], [0, 1])  # type: ignore[attr-defined]
        self.assertTrue(fetch.await_args.kwargs["force_fresh"])  # type: ignore[attr-defined]
        self.assertNotIn(("failing-system", "enc-b"), self.collector._pending_smart_metric_scopes)
        self.assertIsNone(self.collector.degraded_reason())

    def test_control_read_of_one_bay_with_an_empty_sibling_clears_the_debt(self) -> None:
        # The sibling was read as empty, so nothing in the scope is left to read.
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)

        sibling_empty = self._two_bay_failing_scope(second_bay="empty")
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, sibling_empty]
        )
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._two_bay_smart_side_effect(set())
        )
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=1)):
            asyncio.run(self.collector.run_once(include_due_intervals=True))

        fetch = self.collector._fetch_smart_summaries
        fetch.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertEqual(fetch.await_args.args[1], [0])  # type: ignore[attr-defined]
        self.assertNotIn(("failing-system", "enc-b"), self.collector._pending_smart_metric_scopes)
        self.assertIsNone(self.collector.degraded_reason())

    # Per-bay debt transitions (#1401). Each test checks the debt of every bay,
    # not only the scope's union, and ends with the read that pays it.

    BOTH_KINDS = frozenset({"fast", "slow"})
    FAILING_KEY = ("failing-system", "enc-b")

    def _bay_debts(self) -> dict[int, frozenset[str]] | None:
        return self.collector._pending_smart_metric_bays.get(self.FAILING_KEY)

    def _pass(self, scopes: list[ScopeSnapshot], seconds: int, *, incomplete: bool = False, **kwargs: Any) -> None:
        async def enumerate_scopes(**_kwargs: Any) -> list[ScopeSnapshot]:
            if incomplete:
                self.collector._scope_enumeration_complete = False
            return scopes

        self.collector._enumerate_scopes = AsyncMock(side_effect=enumerate_scopes)  # type: ignore[method-assign]
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._two_bay_smart_side_effect(set())
        )
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=seconds)):
            asyncio.run(self.collector.run_once(**kwargs))

    def _batch_pass(self, summaries: list[dict[str, Any]], seconds: int) -> AsyncMock:
        """One scheduled pass through the real batch reader; only the HTTP JSON is synthetic."""

        both = self._two_bay_failing_scope(second_bay="present")
        self.collector._enumerate_scopes = AsyncMock(return_value=[self.healthy, both])  # type: ignore[method-assign]
        self.collector._fetch_smart_summaries = HistoryCollector._fetch_smart_summaries.__get__(  # type: ignore[method-assign]
            self.collector
        )
        fetch_json = AsyncMock(return_value={"summaries": summaries})
        self.collector._fetch_json = fetch_json  # type: ignore[method-assign]
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=seconds)):
            asyncio.run(self.collector.run_once(include_due_intervals=True))
        return fetch_json

    def _assert_batch_retry_pays_both_bays(self, seconds: int) -> None:
        fetch_json = self._batch_pass(
            [{"slot": slot, "summary": _summary()[0]} for slot in (0, 1)], seconds
        )
        fetch_json.assert_awaited_once()
        self.assertEqual(fetch_json.await_args.kwargs["body"], b'{"slots": [0, 1]}')  # type: ignore[union-attr]
        self.assertEqual(fetch_json.await_args.kwargs["params"].get("fresh"), "true")  # type: ignore[union-attr]
        self.assertIsNone(self._bay_debts())
        self.assertIsNone(self.collector.degraded_reason())

    def test_successful_batch_that_omits_a_bays_summary_keeps_that_bays_debt(self) -> None:
        # A present bay with no summary in a successful batch was not read.
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)

        fetch_json = self._batch_pass([{"slot": 0, "summary": _summary()[0]}], seconds=1)

        fetch_json.assert_awaited_once()
        self.assertEqual(fetch_json.await_args.kwargs["body"], b'{"slots": [0, 1]}')  # type: ignore[union-attr]
        self.assertGreater(self._metric_rows("failing-system"), 0)
        self.assertEqual(self._bay_debts(), {1: self.BOTH_KINDS})
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)
        self._assert_batch_retry_pays_both_bays(seconds=2)

    def test_successful_batch_with_an_unavailable_summary_keeps_that_bays_debt(self) -> None:
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)

        fetch_json = self._batch_pass(
            [
                {"slot": 0, "summary": _summary()[0]},
                {"slot": 1, "summary": {"available": False, "message": "Synthetic SMART read unavailable"}},
            ],
            seconds=1,
        )

        fetch_json.assert_awaited_once()
        self.assertGreater(self._metric_rows("failing-system"), 0)
        self.assertEqual(self._bay_debts(), {1: self.BOTH_KINDS})
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)
        self._assert_batch_retry_pays_both_bays(seconds=2)

    def test_control_successful_batch_with_every_summary_pays_every_bay(self) -> None:
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)
        self._assert_batch_retry_pays_both_bays(seconds=1)

    def test_failed_retry_keeps_the_debt_of_an_unread_sibling(self) -> None:
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)
        unread = self._two_bay_failing_scope(second_bay="unread")
        self.collector._enumerate_scopes = AsyncMock(return_value=[self.healthy, unread])  # type: ignore[method-assign]
        self.collector._fetch_smart_summaries = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._two_bay_smart_side_effect({"failing-system"})
        )
        with patch("history_service.collector.utcnow", return_value=started + timedelta(seconds=1)):
            asyncio.run(self.collector.run_once(force_fast=True, include_due_intervals=False))

        self.assertEqual(self.collector._fetch_smart_summaries.await_args.args[1], [0])  # type: ignore[attr-defined]
        self.assertEqual(self._bay_debts(), {0: self.BOTH_KINDS, 1: self.BOTH_KINDS})
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)

        self._pass([self.healthy, self._two_bay_failing_scope(second_bay="present")], seconds=2)
        self.assertTrue(self.collector._fetch_smart_summaries.await_args.kwargs["force_fresh"])  # type: ignore[attr-defined]
        self.assertIsNone(self._bay_debts())
        self.assertIsNone(self.collector.degraded_reason())

    def test_fast_only_read_pays_only_fast_and_only_read_bays(self) -> None:
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)

        unread = self._two_bay_failing_scope(second_bay="unread")
        self._pass([self.healthy, unread], seconds=1, force_fast=True, include_due_intervals=False)

        self.assertEqual(self._bay_debts(), {0: frozenset({"slow"}), 1: self.BOTH_KINDS})
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)

    def test_zero_slot_snapshot_keeps_every_bays_debt(self) -> None:
        # An empty slot list reads no bay as empty; it is not a confirmed-empty scope.
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)

        no_slots = _scope("failing-system", "enc-b", "da1")
        no_slots.snapshot["slots"] = []
        self._pass([no_slots], seconds=1, force_fast=True, include_due_intervals=False)

        self.collector._fetch_smart_summaries.assert_not_awaited()  # type: ignore[attr-defined]
        self.assertEqual(self._bay_debts(), {0: self.BOTH_KINDS, 1: self.BOTH_KINDS})
        self.assertIsNotNone(self.collector.degraded_reason())

        self._pass([self.healthy, self._two_bay_failing_scope(second_bay="present")], seconds=2)
        self.assertIsNone(self._bay_debts())
        self.assertIsNone(self.collector.degraded_reason())

    def test_bay_missing_from_the_slot_list_keeps_its_debt_until_it_is_read(self) -> None:
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)

        only_bay_0 = _scope("failing-system", "enc-b", "da1")
        self._pass([self.healthy, only_bay_0], seconds=1)
        self.collector._fetch_smart_summaries.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertEqual(self._bay_debts(), {1: self.BOTH_KINDS})
        self.assertEqual(self.collector.degraded_reason(), PARTIAL_FAILURE_REASON)

        self._pass([self.healthy, only_bay_0], seconds=2)
        self.collector._fetch_smart_summaries.assert_not_awaited()  # type: ignore[attr-defined]
        self.assertEqual(self._bay_debts(), {1: self.BOTH_KINDS})

        self._pass([self.healthy, self._two_bay_failing_scope(second_bay="present")], seconds=3)
        self.collector._fetch_smart_summaries.assert_awaited_once()  # type: ignore[attr-defined]
        self.assertIsNone(self._bay_debts())
        self.assertIsNone(self.collector.degraded_reason())

    def test_cached_root_pass_keeps_the_debt_of_an_absent_scope(self) -> None:
        # A cached-root census is not authoritative about which scopes exist.
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)

        self._pass([self.healthy], seconds=1, cached_root_only=True, include_due_intervals=False)
        self.assertEqual(self._bay_debts(), {0: self.BOTH_KINDS, 1: self.BOTH_KINDS})
        self.assertIsNotNone(self.collector.degraded_reason())

        # Control: a complete census without the scope settles its debt.
        self._pass([self.healthy], seconds=2)
        self.assertIsNone(self._bay_debts())
        self.assertIsNone(self.collector.degraded_reason())

    def test_incomplete_census_keeps_the_debt_of_an_absent_scope(self) -> None:
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)

        self._pass([self.healthy], seconds=1, incomplete=True)
        self.assertEqual(self._bay_debts(), {0: self.BOTH_KINDS, 1: self.BOTH_KINDS})
        self.assertIsNotNone(self.collector.degraded_reason())

        self._pass([self.healthy], seconds=2)
        self.assertIsNone(self._bay_debts())
        self.assertIsNone(self.collector.degraded_reason())

    def test_bay_that_left_the_layout_owes_nothing(self) -> None:
        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self._leave_both_bays_owing_a_retry(started)

        # The layout still has bay 1, so a list without it only means that it was not read.
        self.failing.snapshot["layout_rows"] = [[0, 1]]
        self._pass([self.healthy, self.failing], seconds=1)
        self.assertEqual(self._bay_debts(), {1: self.BOTH_KINDS})

        self.failing.snapshot["layout_rows"] = [[0, None]]
        self._pass([self.healthy, self.failing], seconds=2)
        self.assertIsNone(self._bay_debts())
        self.assertIsNone(self.collector.degraded_reason())

    def test_bay_removed_from_saved_storage_view_owes_nothing(self) -> None:
        from app.models.domain import slot_occupancy
        from history_service.scope_enumeration import build_storage_view_scopes

        def view_scope(layout: list[int], slots: list[int]) -> ScopeSnapshot:
            return build_storage_view_scopes(
                "failing-system",
                {"selected_system_label": "Failing", "selected_system_platform": "scale"},
                {"views": [{
                    "id": "card", "label": "Card", "source": "inventory_binding",
                    "slot_layout": [layout],
                    "slots": [{"slot_index": i, "present": True, "serial": f"SANITIZED-{i}"} for i in slots],
                }]},
                slot_occupancy_fn=slot_occupancy,
            )[0]

        started = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.collector._enumerate_scopes = AsyncMock(return_value=[self.healthy, view_scope([0, 1], [0, 1])])  # type: ignore[method-assign]
        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._two_bay_smart_side_effect({"failing-system"}))  # type: ignore[method-assign]
        with patch("history_service.collector.utcnow", return_value=started):
            asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))
        key = ("failing-system", "storage-view:card")
        self.assertEqual(self.collector._pending_smart_metric_bays[key], {0: self.BOTH_KINDS, 1: self.BOTH_KINDS})
        self._pass([self.healthy, view_scope([0, 1], [0])], seconds=1)
        self.assertEqual(self.collector._pending_smart_metric_bays[key], {1: self.BOTH_KINDS})
        self._pass([self.healthy, view_scope([0], [0])], seconds=2)
        self.assertNotIn(key, self.collector._pending_smart_metric_bays)
        self.assertIsNone(self.collector.degraded_reason())

    def test_quick_refresh_of_one_view_does_not_delay_the_other_systems(self) -> None:
        self._pass([self.healthy, self.failing], seconds=0)
        interval = self.collector.settings.fast_interval_seconds
        self._pass([self.healthy], seconds=interval - 1, force_fast=True, include_due_intervals=False, cached_root_only=True)
        self._pass([self.healthy, self.failing], seconds=interval)
        fetch = self.collector._fetch_smart_summaries
        self.assertEqual([call.args[0].system_id for call in fetch.await_args_list],  # type: ignore[attr-defined]
                         [self.healthy.system_id, "failing-system"])

    def test_control_healthy_pass_advances_cadence_without_retry(self) -> None:
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, self.failing]
        )
        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._smart_side_effect(set()))  # type: ignore[method-assign]

        asyncio.run(self.collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False))

        self.assertIsNone(self.collector.degraded_reason())
        self.assertIsNotNone(self.collector.last_fast_metrics_at)
        self.assertIsNotNone(self.collector.last_slow_metrics_at)
        self.assertEqual(self.collector._fetch_smart_summaries.await_count, 2)  # type: ignore[attr-defined]

        self.collector._fetch_smart_summaries.reset_mock()  # type: ignore[attr-defined]
        asyncio.run(self.collector.run_once(include_due_intervals=True))

        self.collector._fetch_smart_summaries.assert_not_awaited()  # type: ignore[attr-defined]

    def test_control_due_cadence_still_collects_every_scope(self) -> None:
        self.collector._enumerate_scopes = AsyncMock(  # type: ignore[method-assign]
            return_value=[self.healthy, self.failing]
        )
        self.collector._fetch_smart_summaries = AsyncMock(side_effect=self._smart_side_effect(set()))  # type: ignore[method-assign]
        stale = isoformat_utc(utcnow() - timedelta(days=1))
        self.collector.last_fast_metrics_at = stale
        self.collector.last_slow_metrics_at = stale

        asyncio.run(self.collector.run_once(include_due_intervals=True))

        self.assertEqual(self.collector._fetch_smart_summaries.await_count, 2)  # type: ignore[attr-defined]
        self.assertNotEqual(self.collector.last_fast_metrics_at, stale)
        self.assertNotEqual(self.collector.last_slow_metrics_at, stale)

    def test_core_inventory_temperature_survives_smart_failure_but_not_a_stale_inventory(self) -> None:
        snapshot = self.healthy.snapshot
        snapshot.update(selected_system_platform="core", sources={"api": {"enabled": True, "ok": True}})
        slot = snapshot["slots"][0]
        slot["device_name"] = "nvd7"
        kept = _summary(69)
        kept[0].update(unavailable_since=isoformat_utc(utcnow() - timedelta(hours=1)), smart_health_status="PASSED")
        start = utcnow()
        for tick, (summary, temp) in enumerate((
            ({0: {"available": False, "unavailable_reason": "unavailable"}}, 31), (kept, 32),
            (kept, None), (kept, 33), (kept, 34),
        )):
            now = start + timedelta(minutes=5 * tick)
            slot["temperature_c"] = temp
            snapshot["disk_temperatures_at"] = isoformat_utc(now if tick != 3 else start)
            if tick == 4:
                snapshot["stale_notice"] = "Last known inventory"
            with patch("history_service.collector.utcnow", return_value=now):
                self._collect_summary(summary)
            bundle = self.store.get_slot_history_bundle(
                self.healthy.system_id, self.healthy.enclosure_id, 0,
                metric_limits={"temperature_c": 10, "power_on_hours": 10},
            )
            self.assertEqual(bundle["sample_counts"]["temperature_c"], min(tick + 1, 2))
            self.assertEqual(bundle["latest_values"]["temperature_c"], temp if tick < 2 else None)
            self.assertEqual(bundle["sample_counts"]["power_on_hours"], 0)
            self.assertEqual(bundle["metric_observations"]["power_on_hours"]["state"], "unavailable")
            self.assertEqual(self.collector.last_max_temperature_celsius, 31 if tick == 0 else 32)
            self.assertEqual(self.collector.last_temperature_evidence_at, isoformat_utc(min(now, start + timedelta(minutes=5))))
            self.assertIsNone(self.collector.last_smart_failure_evidence_at)

    def test_core_counts_each_inventory_temperature_read_once(self) -> None:
        snapshot, failed = self.healthy.snapshot, {0: {"available": False, "unavailable_reason": "unavailable"}}
        snapshot.update(selected_system_platform="core", sources={"api": {"enabled": True, "ok": True}})
        slot, start = snapshot["slots"][0], utcnow() + timedelta(minutes=1)

        def collect(now: datetime, at: datetime, value: int, summary: Any = failed) -> None:
            slot["temperature_c"], snapshot["disk_temperatures_at"] = value, isoformat_utc(at)
            with patch("history_service.collector.utcnow", return_value=now):
                self._collect_summary(summary)

        def recorded() -> list[int]:
            bundle = self.store.get_slot_history_bundle(self.healthy.system_id, self.healthy.enclosure_id, 0, metric_limits={"temperature_c": 60})
            return [row["value"] for row in reversed(bundle["metrics"]["temperature_c"])]

        # An ordinary pass gets what the pass before it had refreshed, just under or just over five minutes old.
        collect(start, start, 40)
        for tick in range(1, 13):
            now = start + timedelta(seconds=302 * tick)
            collect(now, now - timedelta(seconds=301 if tick % 2 else 299), 40 + tick)
        self.assertEqual(recorded(), [40 + tick for tick in range(13)])
        read = now - timedelta(seconds=299)
        for seconds in (30, 240):  # Asked again at once, or a refresh that never finished: the same read.
            collect(now + timedelta(seconds=seconds), read, 52)
        collect(now + timedelta(minutes=5), now - timedelta(minutes=5, seconds=2), 99)  # Too old to be this pass's.
        self.assertEqual(recorded()[-2:], [51, 52])
        # A pass in which every SMART request fails keeps the temperature, and its retry doesn't add it again.
        later = now + timedelta(minutes=10)
        for seconds in (0, 30):
            with self.assertRaises(HistorySourceError):
                collect(later + timedelta(seconds=seconds), later, 53, HistorySourceError.error_reply("smart"))
        self.assertEqual(recorded()[-2:], [52, 53])
        # History restarts while the main UI still serves a read from before.
        self.collector._core_temperatures_at.clear()
        self.collector.started_at = isoformat_utc(later + timedelta(minutes=1))
        collect(later + timedelta(minutes=2), later, 53)
        collect(later + timedelta(minutes=7), later + timedelta(minutes=2, seconds=1), 54)
        self.assertEqual(recorded()[-3:], [52, 53, 54])

    def test_core_counts_a_temperature_read_late_in_a_long_pass_but_not_one_from_the_future(self) -> None:
        self.healthy.snapshot.update(selected_system_platform="core", sources={"api": {"enabled": True, "ok": True}})
        self.healthy.snapshot["slots"][0]["temperature_c"] = 41
        failed = {0: {"available": False, "unavailable_reason": "unavailable"}}
        start = utcnow() + timedelta(minutes=1)
        for index, (late, ahead, count) in enumerate(((150, 0, 1), (0, 150, 1), (150, 30, 2))):
            begin = start + timedelta(minutes=5 * index)
            now = {"t": begin}

            async def enumerate_scopes(*_args: Any, late: int = late, ahead: int = ahead, **_kwargs: Any) -> list:
                now["t"] += timedelta(seconds=late)  # Other systems came first.
                self.healthy.snapshot["disk_temperatures_at"] = isoformat_utc(now["t"] + timedelta(seconds=ahead))
                return [self.healthy]

            self.collector._enumerate_scopes = enumerate_scopes  # type: ignore[method-assign]
            self.collector._fetch_smart_summaries = AsyncMock(return_value=failed)
            with patch("history_service.collector.utcnow", side_effect=lambda: now["t"]):
                asyncio.run(self.collector.run_once(force_fast=True, include_due_intervals=False))
            bundle = self.store.get_slot_history_bundle(self.healthy.system_id, self.healthy.enclosure_id, 0, metric_limits={"temperature_c": 9})
            self.assertEqual(bundle["sample_counts"].get("temperature_c", 0), count, (late, ahead))

    def test_core_counts_a_current_temperature_beside_a_failed_ssh_read_and_smart_only_disks_as_before(self) -> None:
        snapshot = self.healthy.snapshot
        snapshot.update(selected_system_platform="core", sources={"api": {"enabled": True, "ok": True}, "ssh": {"enabled": True, "ok": False}})
        slot, start = snapshot["slots"][0], utcnow() + timedelta(minutes=1)
        # Six passes without SMART, then six in which only the cached SMART answer has a temperature.
        for tick in range(12):
            now = start + timedelta(minutes=5 * tick)
            slot["temperature_c"] = 40 + tick if tick < 6 else None
            snapshot["disk_temperatures_at"] = isoformat_utc(now - timedelta(seconds=40))
            summary = {0: {"available": False, "unavailable_reason": "unavailable"}} if tick < 6 else {0: {"available": True, "temperature_c": 60 + tick}}
            with patch("history_service.collector.utcnow", return_value=now):
                self._collect_summary(summary)
        bundle = self.store.get_slot_history_bundle(self.healthy.system_id, self.healthy.enclosure_id, 0, metric_limits={"temperature_c": 20})
        self.assertEqual([row["value"] for row in reversed(bundle["metrics"]["temperature_c"])], [40, 41, 42, 43, 44, 45, 66, 67, 68, 69, 70, 71])

    def test_healthy_default_intervals_over_one_hour_collect_every_temperature_sample(self) -> None:
        from app.config import Settings, SSHConfig, SystemConfig, TrueNASConfig
        from app.models.domain import InventorySnapshot, SlotView
        from app.services.ssh_probe import SSHCommandResult
        from tests.inventory_fixtures import build_inventory_service

        for platform, device in (("scale", "sda"), ("linux", "sda"), ("core", "nvd7")):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as directory:
                store = HistoryStore(str(Path(directory) / "history.db"))
                store.create_backup = MagicMock(return_value=None)  # type: ignore[method-assign]
                collector = HistoryCollector(
                    HistorySettings(
                        sqlite_path=str(Path(directory) / "history.db"),
                        backup_dir=str(Path(directory) / "backups"),
                        startup_grace_seconds=0,
                        release_check_enabled=False,
                    ),
                    store,
                )
                collector._run_retention_if_due = MagicMock()  # type: ignore[method-assign]
                scope = _scope(f"sys-{platform}", "enc-a", device)
                collector._enumerate_scopes = AsyncMock(return_value=[scope])  # type: ignore[method-assign]
                system = SystemConfig(
                    id=scope.system_id,
                    truenas=TrueNASConfig.model_validate({"platform": platform}),
                    ssh=SSHConfig(enabled=platform != "core", host="host.example.test"),
                )
                api = AsyncMock()
                temp = {"value": 40}

                def smart_json() -> str:
                    return json.dumps({
                        "serial_number": f"SERIAL-{device}",
                        "device": {"name": f"/dev/{device}", "protocol": "NVMe" if platform == "core" else "SCSI"},
                        "smart_status": {"passed": True},
                        "temperature": {"current": temp["value"]},
                        "power_on_time": {"hours": 1200},
                    })

                api.smartctl_batch.side_effect = lambda disks, args, **kw: [smart_json() for _ in disks]
                api.fetch_disk_smartctl.side_effect = lambda *_a, **_kw: smart_json()
                service = build_inventory_service(
                    Settings(), system, api,
                    MagicMock(run_command=AsyncMock(side_effect=lambda cmd: SSHCommandResult(cmd, True, stdout=smart_json()))),
                    directory,
                )
                slot = SlotView(
                    slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                    serial=f"SERIAL-{device}", enclosure_id=scope.enclosure_id,
                    device_name=device, smart_device_names=[device], temperature_c=40,
                )
                service.get_snapshot = AsyncMock(return_value=InventorySnapshot(
                    slots=[slot], refresh_interval_seconds=30, selected_enclosure_id=scope.enclosure_id,
                ))
                now = {"t": datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)}

                async def run_hour() -> None:
                    async def fetch_batch(path: str, *, params: dict[str, Any] | None = None, body: str, **_kw: Any) -> dict[str, Any]:
                        fresh = (params or {}).get("fresh") == "true"
                        items = await service.get_slot_smart_summaries(
                            json.loads(body)["slots"], scope.enclosure_id,
                            allow_stale_cache=not fresh, bypass_negative_cache=fresh,
                        )
                        return {"summaries": [item.model_dump(mode="json") for item in items]}

                    collector._fetch_json = AsyncMock(side_effect=fetch_batch)  # type: ignore[method-assign]
                    for tick in range(13):
                        now["t"] = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc) + timedelta(minutes=5 * tick)
                        temp["value"] = 40 + (tick % 4)
                        if platform == "core":
                            # The fast pass reads the current inventory, even while SMART refreshes.
                            slot.temperature_c = temp["value"]
                            scope.snapshot.update(selected_system_platform=platform, disk_temperatures_at=isoformat_utc(now["t"]),
                                                  sources={"api": {"enabled": True, "ok": True}}, slots=[slot.model_dump(mode="json")])
                        await collector.run_once(include_due_intervals=True)
                        # Let any healthy background SMART refresh finish 1 s after the tick.
                        now["t"] += timedelta(seconds=1)
                        pending = [task for task in service._smart_refresh_tasks.values() if not task.done()]
                        if pending:
                            await asyncio.gather(*pending)

                with (
                    patch("app.services.inventory.utcnow", side_effect=lambda: now["t"]),
                    patch("app.models.domain.utcnow", side_effect=lambda: now["t"]),
                    patch("app.services.slot_detail_store.utcnow", side_effect=lambda: now["t"]),
                    patch("history_service.collector.utcnow", side_effect=lambda: now["t"]),
                    patch("history_service.domain.utcnow", side_effect=lambda: now["t"]),
                ):
                    asyncio.run(run_hour())

                bundle = store.get_slot_history_bundle(
                    scope.system_id, scope.enclosure_id, 0,
                    metric_limits={"temperature_c": 32, "power_on_hours": 8},
                )
                self.assertEqual(bundle["sample_counts"]["temperature_c"], 13)
                if platform == "core":
                    self.assertEqual([row["value"] for row in bundle["metrics"]["temperature_c"]],
                                     [40 + tick % 4 for tick in reversed(range(13))])
                self.assertIsNotNone(bundle["latest_values"]["temperature_c"])
                self.assertNotIn("temperature_c", bundle.get("metric_observations") or {})

    def test_fifty_minute_outage_keeps_unavailable_state_debt_across_restart_until_recovery(self) -> None:
        from app.config import Settings, SSHConfig, SystemConfig, TrueNASConfig
        from app.models.domain import InventorySnapshot, SlotView
        from app.services.snapshot_export import SnapshotExportService
        from app.services.ssh_probe import SSHCommandResult, SSHLocalFailure
        from tests.inventory_fixtures import build_inventory_service

        with tempfile.TemporaryDirectory() as directory:
            store = HistoryStore(str(Path(directory) / "history.db"))
            store.create_backup = MagicMock(return_value=None)  # type: ignore[method-assign]
            collector = HistoryCollector(
                HistorySettings(
                    sqlite_path=str(Path(directory) / "history.db"),
                    backup_dir=str(Path(directory) / "backups"),
                    startup_grace_seconds=0,
                    release_check_enabled=False,
                ),
                store,
            )
            collector._run_retention_if_due = MagicMock()  # type: ignore[method-assign]
            scope = _scope("sys-linux", "enc-a", "sda")
            collector._enumerate_scopes = AsyncMock(return_value=[scope])  # type: ignore[method-assign]
            system = SystemConfig(
                id=scope.system_id,
                truenas=TrueNASConfig.model_validate({"platform": "linux"}),
                ssh=SSHConfig(enabled=True, host="host.example.test"),
            )
            slot = SlotView(
                slot=0, slot_label="00", row_index=0, column_index=0, present=True,
                serial="SERIAL-sda", enclosure_id=scope.enclosure_id,
                device_name="sda", smart_device_names=["sda"],
            )
            state = {"down": False, "temp": 41, "poh": 1200}

            def make_service():
                async def run_cmd(cmd: str) -> SSHCommandResult:
                    if state["down"]:
                        return SSHCommandResult(cmd, False, exit_code=1, local_failure=SSHLocalFailure("timeout"))
                    return SSHCommandResult(cmd, True, stdout=json.dumps({
                        "serial_number": "SERIAL-sda",
                        "device": {"name": "/dev/sda", "protocol": "SCSI"},
                        "smart_status": {"passed": True},
                        "temperature": {"current": state["temp"]},
                        "power_on_time": {"hours": state["poh"]},
                    }))

                svc = build_inventory_service(
                    Settings(), system, AsyncMock(), MagicMock(run_command=AsyncMock(side_effect=run_cmd)), directory,
                )
                svc.get_snapshot = AsyncMock(return_value=InventorySnapshot(
                    slots=[slot], refresh_interval_seconds=30, selected_enclosure_id=scope.enclosure_id,
                ))
                return svc

            holder = {"svc": make_service()}
            now = {"t": datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)}

            async def run_outage() -> None:
                async def fetch_batch(path: str, *, params: dict[str, Any] | None = None, body: str, **_kw: Any) -> dict[str, Any]:
                    fresh = (params or {}).get("fresh") == "true"
                    items = await holder["svc"].get_slot_smart_summaries(
                        json.loads(body)["slots"], scope.enclosure_id,
                        allow_stale_cache=not fresh, bypass_negative_cache=fresh,
                    )
                    return {"summaries": [item.model_dump(mode="json") for item in items]}

                collector._fetch_json = AsyncMock(side_effect=fetch_batch)  # type: ignore[method-assign]

                async def drain_bg() -> None:
                    pending = [t for t in holder["svc"]._smart_refresh_tasks.values() if not t.done()]
                    if pending:
                        await asyncio.gather(*pending)

                # t=0: initial healthy read.
                await collector.run_once(force_fast=True, force_slow=True, include_due_intervals=False)
                first_cached = next(iter(holder["svc"]._smart_cache.values()))
                self.assertEqual(collector.last_max_temperature_celsius, 41.0)

                # t=5m: outage starts, a failed fresh read marks the kept cache entry, and fast debt is pending.
                now["t"] += timedelta(minutes=5, seconds=5)
                state["down"] = True
                collector._set_pending_smart_metric_bays((scope.system_id, scope.enclosure_id), {0: frozenset({"fast"})})
                await holder["svc"].get_slot_smart_summary(0, scope.enclosure_id, bypass_negative_cache=True)

                # Live page still gets the dated reading with unavailable_since and no unavailable_reason.
                live_page = await holder["svc"].get_slot_smart_summary(0, scope.enclosure_id, allow_stale_cache=True)
                self.assertEqual(live_page.smart_health_status, "PASSED")
                self.assertEqual(live_page.health_read_at, first_cached.health_read_at)
                self.assertIsNotNone(live_page.unavailable_since)
                self.assertIsNone(live_page.unavailable_reason)

                # 50 minutes of 5-minute fast passes during the outage, with a server restart in the middle.
                for step in range(1, 11):
                    now["t"] = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc) + timedelta(minutes=5 * step + 5)
                    if step == 5:
                        holder["svc"] = make_service()
                    await collector.run_once(force_fast=True, force_slow=False, include_due_intervals=True)
                    await drain_bg()
                    bundle = store.get_slot_history_bundle(
                        scope.system_id, scope.enclosure_id, 0,
                        metric_limits={"temperature_c": 32, "power_on_hours": 8},
                    )
                    self.assertEqual(bundle["sample_counts"]["temperature_c"], 1)
                    self.assertEqual(bundle["metric_observations"]["temperature_c"]["state"], "unavailable")
                    self.assertEqual([s["value"] for s in bundle["metrics"]["temperature_c"]], [41])
                    self.assertEqual(collector.last_max_temperature_celsius, 41.0)
                    self.assertEqual(
                        collector._pending_smart_metric_bays.get((scope.system_id, scope.enclosure_id)),
                        {0: frozenset({"fast"})},
                    )
                    self.assertEqual(collector.degraded_reason(), PARTIAL_FAILURE_REASON)
                    exported = SnapshotExportService._build_exported_history_entry(
                        bundle, bundle["metrics"], bundle["events"],
                    )
                    self.assertIsNone(exported["latest_values"]["temperature_c"])

                # Recovery: first good read replaces the kept reading, clears the mark, debt, and observation.
                state["down"] = False
                state["temp"] = 44
                state["poh"] = 1201
                now["t"] += timedelta(minutes=5)
                await collector.run_once(force_fast=True, force_slow=True, include_due_intervals=True)
                await drain_bg()
                bundle = store.get_slot_history_bundle(
                    scope.system_id, scope.enclosure_id, 0,
                    metric_limits={"temperature_c": 32, "power_on_hours": 8},
                )
                self.assertEqual(bundle["sample_counts"]["temperature_c"], 2)
                self.assertEqual(bundle["latest_values"]["temperature_c"], 44)
                self.assertNotIn("temperature_c", bundle.get("metric_observations") or {})
                self.assertEqual(collector._pending_smart_metric_bays, {})
                self.assertIsNone(collector.degraded_reason())
                # Next stale hit after recovery has no unavailable_since.
                now["t"] += timedelta(minutes=6)
                with patch.object(holder["svc"], "_schedule_background_smart_refresh"):
                    post = await holder["svc"].get_slot_smart_summary(0, scope.enclosure_id, allow_stale_cache=True)
                self.assertIsNone(post.unavailable_since)

            with (
                patch("app.services.inventory.utcnow", side_effect=lambda: now["t"]),
                patch("app.models.domain.utcnow", side_effect=lambda: now["t"]),
                patch("app.services.slot_detail_store.utcnow", side_effect=lambda: now["t"]),
                patch("history_service.collector.utcnow", side_effect=lambda: now["t"]),
                patch("history_service.domain.utcnow", side_effect=lambda: now["t"]),
            ):
                asyncio.run(run_outage())


if __name__ == "__main__":
    unittest.main()
