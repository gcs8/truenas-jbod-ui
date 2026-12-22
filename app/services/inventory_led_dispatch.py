"""Inventory helpers for locate-light dispatch and failure reporting."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager

from app.models.domain import LedAction, SlotView
from app.services.mapping_store import resolve_physical_mapping_scope
from app.services.ssh_probe import SSHCommandResult, SSHSession, ssh_exception_result, ssh_failure_public_summary
from app.services.truenas_ws import TrueNASAPIError, bounded_remote_reason


class InventoryLedDispatchMixin:
    @staticmethod
    def _led_pre_dispatch_error(message: str) -> TrueNASAPIError:
        exc = TrueNASAPIError(message)
        exc.not_dispatched = True
        return exc

    def _retire_mapping_targets(self, cache_keys) -> None:
        scopes = {resolve_physical_mapping_scope(key) for key in cache_keys or ()}
        for key, target in tuple(getattr(self, "_led_slot_targets", {}).items()):
            if cache_keys is None or key[0] in scopes or resolve_physical_mapping_scope(target.enclosure_id) in scopes:
                # The route may still owe CLEAR from before the mapping edit.
                # A fresh publication replaces this copy, never the pinned one.
                target.raw_status["mapping_refresh_pending"] = True

    async def _led_target_for_action(self, slot: int, enclosure: str | None, action: LedAction) -> SlotView:
        target = self._resolve_led_slot(slot, enclosure)
        scope = resolve_physical_mapping_scope(enclosure or (target.enclosure_id if target else None)
                                               or self._canonical_default_enclosure_id)
        clearing = action == LedAction.clear
        pinned = self._lit_targets.get((scope, slot)) if clearing else None
        if pinned:
            target = pinned
        if not target:
            raise self._led_pre_dispatch_error(f"Slot {slot:02d} is not present in the current snapshot.")
        if not clearing:
            if target.raw_status.get("mapping_refresh_pending"):
                raise self._led_pre_dispatch_error("Bay assignment changed. Refresh before using Identify.")
            # A remembered default, drawer or whole-shelf target can predate
            # a conflicting observation through another view of the same bay.
            for (_, number), other in self._led_slot_targets.items():
                if number == slot and resolve_physical_mapping_scope(other.enclosure_id) == scope:
                    if other.raw_status.get("mapping_refresh_pending"):
                        continue
                    if any(other.raw_status.get(k) for k in ("mapping_disputed", "mapping_displaced", "mapping_override")):
                        raise self._led_pre_dispatch_error(other.led_reason or "Disputed bay assignment.")
        if self._led_target_needs_snapshot_reread(target):
            snapshot = await self.get_snapshot(selected_enclosure_id=enclosure)
            current = next((item for item in snapshot.slots if item.slot == slot), None)
            if current is None:
                raise self._led_pre_dispatch_error(f"Slot {slot:02d} is not present in the current snapshot.")
            if pinned:
                # A BMC index or an unqualified SES target can be reassigned.
                # Do not redirect a cleanup to a new controller, shelf or bay.
                if (current.enclosure_id != pinned.enclosure_id or current.led_backend != pinned.led_backend
                        or current.ssh_ses_targets != pinned.ssh_ses_targets
                        or any(current.raw_status.get(k) != pinned.raw_status.get(k) for k in
                               ("bmc_controller_id", "bmc_physical_index", "bmc_slot_number"))):
                    raise self._led_pre_dispatch_error("The locate target changed. Verify the bay before clearing.")
            else:
                target = current
        conflict = any(target.raw_status.get(k) for k in ("mapping_disputed", "mapping_override", "mapping_displaced"))
        allowed = target.led_supported and not conflict
        if not target.led_backend or not (allowed or (clearing and conflict)):
            raise self._led_pre_dispatch_error(
                target.led_reason or f"LED control is not available for slot {slot:02d} on this system."
            )
        return target

    async def _run_locate_commands(
        self, session: SSHSession, commands: list[str],
        then: Callable[[list[SSHCommandResult]], list[str]] | None,
    ) -> list[tuple[SSHCommandResult, float]]:
        results: list[tuple[SSHCommandResult, float]] = []
        try:
            pending = commands
            while pending:
                for index, command in enumerate(pending):
                    started = time.perf_counter()
                    result = await session.run_command_owned(command)
                    # Before the first write only the read-only shelf check
                    # can have run. Never label a failed readback undispatched.
                    if (then is not None or index == 0) and (
                        result.local_failure is not None and result.local_failure.reason == "connection_budget"
                    ):
                        raise self._led_command_failure(
                            "SSH connection limit reached. Try again later.", result, not_dispatched=True,
                        )
                    results.append((result, max(0.0, time.perf_counter() - started)))
                if then is None:
                    break
                pending, then = then([result for result, _ in results]), None
            return results
        finally:
            await session.close_owned()

    def _bmc_led_inflight_map(self) -> dict[tuple[int, int], asyncio.Task[None]]:
        inflight = getattr(self, "_bmc_led_inflight", None)
        if inflight is None:
            inflight = {}
            self._bmc_led_inflight = inflight
        return inflight

    async def _run_bmc_drive_identify(
        self,
        controller_id: int,
        physical_index: int,
        active: bool,
    ) -> None:
        bmc_service = self.bmc_service
        assert bmc_service is not None
        drive_key = (controller_id, physical_index)
        inflight = self._bmc_led_inflight_map()
        while True:
            prior = inflight.get(drive_key)
            if prior is None or prior.done():
                break
            try:
                await asyncio.shield(prior)
            except asyncio.CancelledError:
                if not prior.cancelled():
                    raise
            except Exception:
                pass
        cancel_before_dispatch = threading.Event()

        def run_identify() -> None:
            if cancel_before_dispatch.is_set():
                return
            bmc_service.set_drive_identify(controller_id, physical_index, active)

        async def worker() -> None:
            if cancel_before_dispatch.is_set():
                return
            await asyncio.to_thread(run_identify)

        worker_task = asyncio.create_task(worker())
        inflight[drive_key] = worker_task

        def cleanup(done_task: asyncio.Task[None]) -> None:
            if not done_task.cancelled():
                done_task.exception()
            if inflight.get(drive_key) is done_task:
                inflight.pop(drive_key, None)

        worker_task.add_done_callback(cleanup)
        try:
            await asyncio.shield(worker_task)
        except asyncio.CancelledError:
            cancel_before_dispatch.set()
            raise

    @staticmethod
    @contextmanager
    def _led_ssh_error_boundary():
        try:
            yield
            return
        except TrueNASAPIError:
            raise  # Preserve the action's own refusals and dispatch state.
        except Exception as exc:
            result = ssh_exception_result("locate light", exc)
        raise TrueNASAPIError("SSH LED action failed.", reason=ssh_failure_public_summary(result))

    @staticmethod
    def _led_command_failure_detail(result: SSHCommandResult) -> str:
        return ssh_failure_public_summary(result, explain_local=True)

    @classmethod
    def _led_command_failure(
        cls,
        message: str,
        result: SSHCommandResult,
        *,
        not_dispatched: bool = False,
    ) -> TrueNASAPIError:
        """A fixed message; the action reason contains only projected SSH facts."""

        exc = TrueNASAPIError(message, reason=cls._led_command_failure_detail(result))
        exc.not_dispatched = not_dispatched
        return exc

    @staticmethod
    def _led_failure_text(exc: TrueNASAPIError) -> str:
        """One path's failure for the action response: the message and its reason."""

        reason = bounded_remote_reason(exc.reason)
        return f"{str(exc).rstrip('.')}: {reason}" if reason else str(exc)
