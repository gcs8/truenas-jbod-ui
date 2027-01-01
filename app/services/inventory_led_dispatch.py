"""Inventory helpers for locate-light dispatch and failure reporting."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager

from app.models.domain import InventorySnapshot, SlotView, slot_occupancy
from app.services.bay_lights import BMC_POSITION_KEYS, _other_serial, _plain, _says_nothing, _short
from app.services.inventory_snapshot_reads import SNAPSHOT_NO_ENCLOSURE_KEY
from app.services.parsers import normalize_text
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
        for lit in (self._core_light_fallbacks, self._lit_lights):
            for key in tuple(lit):
                if key[0] in enclosure_ids:
                    del lit[key]
        for enclosure_id in enclosure_ids:
            self._led_slot_target_sequences.pop(enclosure_id, None)
        self._led_targets_retired_at_sequence = max(self._led_targets_retired_at_sequence, request_sequence)

    @staticmethod
    def _light_key(view: SlotView) -> tuple[object, ...]:
        """One light of a bay. Its own API or SES light stays its own, but the BMC's position follows a disk.

        Without a bay number, only the place in the BMC's list tells two positions apart.
        """
        if view.led_backend != "supermicro_bmc":
            return (view.led_backend,)
        controller, index, *bay = (view.raw_status.get(key) for key in BMC_POSITION_KEYS[:4])
        return (view.led_backend, controller, index if bay[0] is None else index is not None, *bay)

    def _remember_lit_light(self, view: SlotView) -> None:
        self._lit_lights.setdefault((view.enclosure_id, view.slot), {})[self._light_key(view)] = view

    def _forget_lit_light(self, view: SlotView) -> SlotView | None:
        return self._lit_lights.get((view.enclosure_id, view.slot), {}).pop(self._light_key(view), None)

    def _lights_to_clear(self, view: SlotView) -> list[SlotView]:
        """The lights that Identify turned on for this bay.

        If none is known, for example after a restart, that is the bay's present light. The bay's own light goes off
        with it if the bay reports that one on.
        """
        present = self._light_key(view)
        if lit := self._lit_lights.get((view.enclosure_id, view.slot)):
            lights = [view if key == present else light for key, light in lit.items()]
            if present not in lit and view.raw_status.get("bmc_physical_index") is not None and any(
                key[:2] + key[3:] == present[:2] + present[3:] for key in lit
            ):
                lights.append(view)  # Without a bay number, the same drive can also have a new place in the list (#926).
            return lights
        status = view.raw_status
        if view.led_backend == "supermicro_bmc" and status.get("identify_active") and not status.get("bmc_identify_active"):
            own = "ssh" if view.ssh_ses_targets else "api" if self.system.truenas.platform in {"core", "scale"} else None
            if own:
                return [view, view.model_copy(update={"led_backend": own})]
        return [view]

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
