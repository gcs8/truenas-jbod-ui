"""Inventory helpers for locate-light dispatch and failure reporting."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar

from app.models.domain import InventorySnapshot, LedAction, SlotView, slot_occupancy
from app.services.bay_lights import _other_serial, _plain, _says_nothing, _short
from app.services.inventory_refresh_waits import SnapshotStateBusyError, _await_retained
from app.services.inventory_snapshot_reads import (
    InventoryDiscoveryUnavailable,
    SNAPSHOT_NO_ENCLOSURE_KEY,
    discovery_failure_reason,
)
from app.services.parsers import normalize_text
from app.services.ssh_probe import SSHCommandResult, SSHSession, ssh_exception_result, ssh_failure_public_summary
from app.services.truenas_ws import TrueNASAPIError, bounded_remote_reason

LED_COLD_START_READ_TIMEOUT_SECONDS = 30.0
_LED_CACHE_ONLY: ContextVar[bool] = ContextVar("_led_cache_only", default=False)


@contextmanager
def led_cache_only(active: bool = True):
    token = _LED_CACHE_ONLY.set(True) if active else None
    try:
        yield
    finally:
        if token is not None:
            _LED_CACHE_ONLY.reset(token)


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

    # Which light belongs to which bay.

    def _remember_led_snapshot(
        self,
        cache_key: str,
        snapshot: InventorySnapshot,
        *,
        request_sequence: int | None = None,
    ) -> None:
        # An incomplete read can come back with another shelf than the requested
        # one. Its lights belong to that shelf only.
        scope_keys = {snapshot.selected_enclosure_id or cache_key}
        for scope_key in scope_keys:
            if request_sequence is not None:
                if (
                    request_sequence < self._led_targets_retired_at_sequence
                    and scope_key not in (self._canonical_enclosure_options or {})
                ):
                    continue
                previous_sequence = self._led_slot_target_sequences.get(scope_key, -1)
                if previous_sequence > request_sequence:
                    continue
                self._led_slot_target_sequences[scope_key] = request_sequence
            for target_key in tuple(self._led_slot_targets):
                if target_key[0] == scope_key:
                    self._led_slot_targets.pop(target_key, None)
            for slot_view in snapshot.slots:
                self._led_slot_targets[(scope_key, slot_view.slot)] = slot_view.model_copy(deep=True)

    def _forget_led_targets(self, enclosure_ids: set[str], *, request_sequence: int) -> None:
        """Drop remembered locate targets on retired enclosures.

        A retired shelf's old /dev/sesN can be reassigned to another shelf, so
        a stale tab must not keep sending locate commands through it. Raising
        the retirement watermark blocks an older in-flight build from
        remembering those targets again, without keeping a record per id.
        """
        if not enclosure_ids:
            return
        for target_key, target in tuple(self._led_slot_targets.items()):
            if target_key[0] in enclosure_ids or target.enclosure_id in enclosure_ids:
                self._led_slot_targets.pop(target_key, None)
        for key in tuple(self._core_light_fallbacks):
            if key[0] in enclosure_ids:
                del self._core_light_fallbacks[key]
        for enclosure_id in enclosure_ids:
            self._led_slot_target_sequences.pop(enclosure_id, None)
        self._led_targets_retired_at_sequence = max(self._led_targets_retired_at_sequence, request_sequence)

    def _resolve_led_slot(self, slot: int, selected_enclosure_id: str | None) -> SlotView | None:
        request_scope = selected_enclosure_id or self._canonical_default_enclosure_id or SNAPSHOT_NO_ENCLOSURE_KEY
        remembered = self._led_slot_targets.get((request_scope, slot))
        if remembered is not None:
            return remembered
        snapshot = (
            self._cache.get(selected_enclosure_id)
            if selected_enclosure_id is not None
            else self.peek_cached_snapshot(exact=True)
        )
        if snapshot is not None and (
            selected_enclosure_id is None
            or snapshot.selected_enclosure_id == selected_enclosure_id
        ):
            self._remember_led_snapshot(request_scope, snapshot)
            request_scope = snapshot.selected_enclosure_id or request_scope
        return self._led_slot_targets.get((request_scope, slot))

    @staticmethod
    def changed_disk_notice(view: SlotView, shown_serial: str | None) -> str | None:
        """Name the disk that the reading behind this press has for a bay when the page showed another one (#1961).

        The light belongs to the bay, so this only informs. The disk can come
        from a saved assignment, so the text never says that it is in the bay.
        A bay that was not read, or a disk without a serial, is no proof of a
        change.
        """
        shown = normalize_text(shown_serial)
        if not shown:
            return None
        serial = normalize_text(view.serial)
        if serial:
            # Sources write one serial with or without dashes or a suffix, or have a word instead. That proves nothing.
            if not _other_serial(serial, shown) or _says_nothing(_plain(serial)) or _says_nothing(_plain(shown)):
                return None
            latest = f"disk {_short(serial)}" + (f" ({view.device_name})" if view.device_name else "")
        elif slot_occupancy(view) == "empty" and not _says_nothing(_plain(shown)):
            latest = "no disk"
        else:
            return None
        return f"The page was out of date: it showed disk {_short(shown)} in bay {view.slot_label}. When you pressed, the last reading had {latest} for that bay. Use Refresh to update the page."

    @staticmethod
    def _led_target_needs_snapshot_reread(slot_view: SlotView) -> bool:
        """Whether a remembered locate target must be refreshed before a press.

        SES targets are checked inside the locate session against the shelf
        their device reported, so they need a recorded shelf ID. The TrueNAS
        API addresses the bay by enclosure ID and slot, and a UniFi NVR's bays
        are fixed in its one chassis; neither can reach another drive. A
        controller rescan can renumber a Supermicro BMC's drives, so the press
        looks the bay up in the BMC's current list. Only a drive without a bay
        number there needs a reread (#926).
        """
        backend = slot_view.led_backend
        if backend == "supermicro_bmc":
            return not isinstance(slot_view.raw_status.get("bmc_slot_number"), int)
        if backend == "unifi_fault":
            return False
        if backend == "api":
            # Its SSH fallback runs the SES path, so that target must be checkable.
            if not (slot_view.ssh_ses_device and slot_view.ssh_ses_element_id is not None):
                return False
        elif backend not in {"ssh", "scale_sg_ses", "quantastor_sg_ses"}:
            return False
        targets = [target for target in (slot_view.ssh_ses_targets or []) if isinstance(target, dict)]
        if not targets:
            return True
        return any(not normalize_text(target.get("enclosure_id")) for target in targets)

    def _forget_led_target(self, slot: int, selected_enclosure_id: str | None) -> None:
        request_scope = selected_enclosure_id or self._canonical_default_enclosure_id or SNAPSHOT_NO_ENCLOSURE_KEY
        self._led_slot_targets.pop((request_scope, slot), None)

    async def _read_led_slot(
        self,
        slot: int,
        action: LedAction,
        selected_enclosure_id: str | None,
        *,
        unknown_error: type[BaseException],
        read_context: Callable[[], AbstractContextManager[object]] = nullcontext,
    ) -> SlotView:
        slot_view = self._resolve_led_slot(slot, selected_enclosure_id)
        cold_named = (
            slot_view is None and selected_enclosure_id is not None and not _LED_CACHE_ONLY.get()
            and self.peek_cached_snapshot(selected_enclosure_id=selected_enclosure_id, exact=True) is None
        )
        cold_default = (
            slot_view is None and selected_enclosure_id is None and not _LED_CACHE_ONLY.get()
            and self.peek_cached_snapshot(exact=True) is None
        )
        if cold_named:
            reads = self.__dict__.setdefault("_cold_led_reads", {})
            read = reads.get(selected_enclosure_id)
            if read is None or read.done():
                with read_context():
                    read = asyncio.create_task(self.get_snapshot(selected_enclosure_id=selected_enclosure_id))
                reads[selected_enclosure_id] = read
                read.add_done_callback(lambda done, key=selected_enclosure_id: (
                    reads.pop(key, None) if reads.get(key) is done else None,
                    None if done.cancelled() else done.exception(),
                ))
            timeout = asyncio.timeout(LED_COLD_START_READ_TIMEOUT_SECONDS)
            try:
                async with timeout:
                    snapshot = await _await_retained(read)
            except TimeoutError:
                if not timeout.expired():
                    raise
                raise self._led_pre_dispatch_error(
                    "Timed out reading the inventory for this bay. No light was changed; refresh and try again."
                ) from None
            except (InventoryDiscoveryUnavailable, SnapshotStateBusyError):
                raise self._led_pre_dispatch_error("This shelf couldn't be read just now. Refresh and try again.") from None
            except BaseException as exc:
                if isinstance(exc, unknown_error):
                    raise self._led_pre_dispatch_error(
                        f"Slot {self.printed_bay(slot, selected_enclosure_id, guess=True)} is not present in the current snapshot."
                    ) from None
                raise
        elif cold_default or (slot_view is not None and self._led_target_needs_snapshot_reread(slot_view)):
            # A remembered target is used without a snapshot read only when the
            # press itself can confirm it reaches this bay. Otherwise read the
            # current snapshot first, as before #926.
            snapshot = await self.get_snapshot(selected_enclosure_id=selected_enclosure_id)
        else:
            snapshot = None

        if snapshot is not None:
            shelf = selected_enclosure_id or self._canonical_default_enclosure_id
            if (cold_named and (snapshot.selected_enclosure_id != selected_enclosure_id or discovery_failure_reason(snapshot))) or (
                shelf and snapshot.selected_enclosure_id not in (None, shelf)
            ):
                raise self._led_pre_dispatch_error("This shelf couldn't be read just now. Refresh and try again.")
            slot_view = next((item for item in snapshot.slots if item.slot == slot), None)
            if (
                slot_view and slot_view.led_backend == "supermicro_bmc" and action != LedAction.clear
                and self._snapshot_has_trusted_topology(snapshot) and self._read_failure(snapshot)
            ):
                # The BMC names no bay for this drive, so only a new list can say where it is.
                raise self._led_pre_dispatch_error(
                    "The disk list couldn't be read just now, and an older one could light another bay. Refresh and try again."
                )
        if not slot_view:
            raise self._led_pre_dispatch_error(f"Slot {self.printed_bay(slot, selected_enclosure_id, guess=True)} is not present in the current snapshot.")
        return slot_view
