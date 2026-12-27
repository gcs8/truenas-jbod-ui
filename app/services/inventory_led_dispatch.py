"""Inventory helpers for locate-light dispatch and failure reporting."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager

from app.services.ssh_probe import SSHCommandResult, SSHSession, ssh_exception_result, ssh_failure_public_summary
from app.services.truenas_ws import TrueNASAPIError, bounded_remote_reason


class InventoryLedDispatchMixin:
    @staticmethod
    def _led_pre_dispatch_error(message: str) -> TrueNASAPIError:
        exc = TrueNASAPIError(message)
        exc.not_dispatched = True
        return exc

    async def _run_locate_commands(
        self, session: SSHSession, commands: list[str],
        then: Callable[[list[SSHCommandResult]], list[str]] | None,
        *, reads_first: bool,
    ) -> list[tuple[SSHCommandResult, float]]:
        results: list[tuple[SSHCommandResult, float]] = []
        try:
            pending = commands
            while pending:
                # ``reads_first``: the first commands only read. Never repeat what ``then`` returns.
                session.reads_only = reads_first
                for index, command in enumerate(pending):
                    started = time.perf_counter()
                    result = await session.run_command_owned(command)
                    # Before the first write only the read-only shelf check
                    # can have run. Never label a failed readback undispatched.
                    if (reads_first or index == 0) and (
                        result.local_failure is not None and result.local_failure.reason == "connection_budget"
                    ):
                        raise self._led_command_failure(
                            "SSH connection limit reached. Try again later.", result, not_dispatched=True,
                        )
                    results.append((result, max(0.0, time.perf_counter() - started)))
                if then is None:
                    break
                pending, then, reads_first = then([result for result, _ in results]), None, False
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
        bay: tuple[int, str | None] | None = None,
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
            bmc_service.set_drive_identify(controller_id, physical_index, active, **({"bay": bay} if bay else {}))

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
