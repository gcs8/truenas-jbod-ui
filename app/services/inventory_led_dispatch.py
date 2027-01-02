"""Inventory helpers for locate-light dispatch and failure reporting."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from app.models.domain import InventorySnapshot, LedAction, SlotView, slot_occupancy
from app.services.bay_lights import _other_serial, _plain, _says_nothing, _short, withhold_light_off
from app.services.inventory_snapshot_reads import SNAPSHOT_NO_ENCLOSURE_KEY
from app.services.parsers import (
    ParsedSSHData,
    _apply_inferred_ses_profile,
    _infer_ses_slot_count,
    build_slot_candidates_from_ses_enclosures,
    normalize_device_name,
    normalize_text,
)
from app.services.ssh_probe import SSHCommandResult, SSHSession, ssh_exception_result, ssh_failure_public_summary
from app.services.truenas_ws import TrueNASAPIError, bounded_remote_reason


class InventoryLedDispatchMixin:
    @staticmethod
    def _locate_action_state(action: LedAction) -> bool | None:
        if action == LedAction.identify:
            return True
        if action == LedAction.clear:
            return False
        return None

    def _log_led_action(
        self,
        slot_view: SlotView,
        *,
        device: str,
        element: int,
        action: LedAction,
        exit_status: int | str | None,
        started: float,
    ) -> None:
        self._log_led_action_result(
            slot_view,
            device=device,
            element=element,
            action=action,
            exit_status=exit_status,
            duration_seconds=max(0.0, time.perf_counter() - started),
        )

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
        lit_map = self._lit_led_positions_map()
        for key in tuple(lit_map):
            if key[0] in enclosure_ids:
                del lit_map[key]
        self._ses_zero_based_enclosures_set().difference_update(enclosure_ids)
        for enclosure_id in enclosure_ids:
            self._led_slot_target_sequences.pop(enclosure_id, None)
        self._led_targets_retired_at_sequence = max(self._led_targets_retired_at_sequence, request_sequence)

    def _lit_led_positions_map(self) -> dict[tuple[str | None, int], set[tuple[object, ...]]]:
        lit = getattr(self, "_lit_led_positions", None)
        if lit is None:
            lit = {}
            self._lit_led_positions = lit
        return lit

    def _ses_zero_based_enclosures_set(self) -> set[str]:
        zero_based = getattr(self, "_ses_zero_based_enclosures", None)
        if zero_based is None:
            zero_based = set()
            self._ses_zero_based_enclosures = zero_based
        return zero_based

    def _apply_remembered_ses_slot_bases(
        self,
        ssh_data: ParsedSSHData,
        quantastor_ses_data: ParsedSSHData | None,
        selected_enclosure_id: str | None,
    ) -> tuple[ParsedSSHData, ParsedSSHData | None]:
        """Keep 0-based SES shelves from shifting by one when bay 0 stops reporting (#2336)."""
        zero_based = self._ses_zero_based_enclosures_set()
        for group in (ssh_data, quantastor_ses_data):
            if group is None:
                continue
            for enclosure in group.ses_enclosures:
                slot_zero = enclosure.slots.get(0)
                enclosure_id = normalize_text(enclosure.enclosure_id)
                if enclosure_id and slot_zero is not None and slot_zero.slot_number_source != "ses_element_id_fallback":
                    zero_based.add(enclosure_id)

        def refresh(group: ParsedSSHData | None) -> ParsedSSHData | None:
            if group is None or not group.ses_enclosures:
                return group
            changed = False
            for enclosure in group.ses_enclosures:
                enclosure_id = normalize_text(enclosure.enclosure_id)
                if enclosure_id in zero_based and enclosure.slot_base != 0 and enclosure.slots and 0 not in enclosure.slots:
                    old_count = _infer_ses_slot_count(enclosure)
                    enclosure.slot_base = 0
                    if enclosure.enclosure_label == f"{old_count} Bay SES":
                        enclosure.enclosure_label = None
                    if enclosure.profile_id is None:
                        _apply_inferred_ses_profile(enclosure)
                    changed = True
            if not changed or not (group.ses_slot_candidates or group.ses_slot_to_device):
                return group
            bound = max(
                self.settings.layout.slot_count,
                *(_infer_ses_slot_count(enc) for enc in group.ses_enclosures),
            )
            candidates, meta = build_slot_candidates_from_ses_enclosures(
                group.ses_enclosures,
                bound,
                self.system.truenas.enclosure_filter,
                selected_enclosure_id,
            )
            slot_to_device = {
                slot: device
                for slot, payload in candidates.items()
                if (device := normalize_device_name(payload.get("device_hint")))
            }
            return replace(
                group,
                ses_slot_candidates=candidates,
                ses_slot_to_device=slot_to_device,
                ses_selected_meta=meta or group.ses_selected_meta,
            )

        return refresh(ssh_data) or ssh_data, refresh(quantastor_ses_data)

    def _led_positions_for_slot(
        self,
        slot_view: SlotView,
        slot: int,
        *,
        backend: str | None = None,
    ) -> set[tuple[object, ...]]:
        """Hardware position(s) addressed by one locate command for this bay."""
        active_backend = backend or slot_view.led_backend
        if active_backend == "api":
            return {("api", slot_view.enclosure_id, slot + self.settings.layout.api_slot_number_base)}
        if active_backend == "ssh" or (active_backend == "ses_fallback" and self.system.truenas.platform == "core"):
            targets = [dict(t) for t in (slot_view.ssh_ses_targets or []) if isinstance(t, dict)]
            if not targets and slot_view.ssh_ses_device and slot_view.ssh_ses_element_id is not None:
                targets = [{"ses_device": slot_view.ssh_ses_device, "ses_element_id": slot_view.ssh_ses_element_id}]
            if not targets:
                return set()
            chosen = targets[0]
            if len(targets) > 1:
                enclosure_ids = {normalize_text(t.get("enclosure_id")) for t in targets}
                if len({t.get("ses_element_id") for t in targets}) != 1 or len(enclosure_ids) != 1 or None in enclosure_ids:
                    return set()
            elem = chosen.get("ses_element_id")
            if not isinstance(elem, int):
                return set()
            shelf = normalize_text(chosen.get("enclosure_id"))
            return {("sesutil", shelf, None if shelf else normalize_text(chosen.get("ses_device")), elem)}
        if active_backend in {"scale_sg_ses", "quantastor_sg_ses", "ses_fallback"}:
            targets = [dict(t) for t in (slot_view.ssh_ses_targets or []) if isinstance(t, dict)]
            if not targets and slot_view.ssh_ses_device and slot_view.ssh_ses_element_id is not None:
                targets = [{
                    "ses_device": slot_view.ssh_ses_device,
                    "ses_element_id": slot_view.ssh_ses_element_id,
                    "ses_slot_number": None,
                }]
            positions: set[tuple[object, ...]] = set()
            for target in targets:
                elem = target.get("ses_element_id")
                if not isinstance(elem, int):
                    continue
                shelf = normalize_text(target.get("enclosure_id"))
                positions.add((
                    "sg_ses",
                    shelf,
                    None if shelf else normalize_text(target.get("ses_device")),
                    target.get("ses_slot_number"),
                    elem,
                ))
            return positions
        if active_backend == "unifi_fault":
            vendor_slot = slot_view.raw_status.get("vendor_slot_number")
            return {("unifi_fault", vendor_slot)} if type(vendor_slot) is int and vendor_slot >= 1 else set()
        if active_backend == "supermicro_bmc":
            ctrl = slot_view.raw_status.get("bmc_controller_id")
            idx = slot_view.raw_status.get("bmc_physical_index")
            if isinstance(ctrl, int) and isinstance(idx, int):
                bmc_slot = slot_view.raw_status.get("bmc_slot_number")
                if isinstance(bmc_slot, int):
                    return {("supermicro_bmc", ctrl, slot_view.raw_status.get("bmc_enclosure_id"), bmc_slot)}
                return {("supermicro_bmc", ctrl, idx)}
        return set()

    def _record_lit_led_positions(
        self,
        bay: tuple[str | None, int],
        slot_view: SlotView,
        slot: int,
        *,
        backend: str | None = None,
        retired_at: int,
    ) -> None:
        if retired_at != self._led_targets_retired_at_sequence:
            return
        positions = self._led_positions_for_slot(slot_view, slot, backend=backend)
        if positions:
            self._lit_led_positions_map().setdefault(bay, set()).update(positions)

    def _reconcile_clear_led_positions(
        self,
        bay: tuple[str | None, int],
        slot_view: SlotView,
        slot: int,
        confirmation: dict[str, Any],
        disk_notice: str | None,
        *,
        api_succeeded: bool = False,
        ses_clear_attempted: bool = False,
        used_ses_fallback: bool = False,
    ) -> None:
        """Confirm Clear only when it actually cleared the hardware position that was lit (#2336)."""
        readback_ok = (
            confirmation.get("confirmed") is True
            and confirmation.get("identify_active") is False
            and not confirmation.get("partial")
        )
        attempted: set[tuple[object, ...]] = set()
        cleared: set[tuple[object, ...]] = set()
        if slot_view.led_backend == "api":
            if api_succeeded:
                api_pos = self._led_positions_for_slot(slot_view, slot, backend="api")
                attempted |= api_pos
                cleared |= api_pos
                if ses_clear_attempted:
                    ses_pos = self._led_positions_for_slot(slot_view, slot, backend="ses_fallback")
                    attempted |= ses_pos
                    if readback_ok:
                        cleared |= ses_pos
            elif used_ses_fallback:
                ses_pos = self._led_positions_for_slot(slot_view, slot, backend="ses_fallback")
                attempted |= ses_pos
                if readback_ok:
                    cleared |= ses_pos
        else:
            pos = self._led_positions_for_slot(slot_view, slot)
            attempted |= pos
            if not confirmation.get("readback_supported") or readback_ok:
                cleared |= pos

        lit_map = self._lit_led_positions_map()
        matched_lit = bool(lit_map.get(bay, set()) & cleared)
        if cleared:
            for key in tuple(lit_map):
                lit_map[key].difference_update(cleared)
                if not lit_map[key]:
                    del lit_map[key]
        remaining = lit_map.get(bay, set())
        if any(pos not in attempted for pos in remaining):
            withhold_light_off(
                slot_view.slot_label,
                confirmation,
                "this bay pointed to another hardware position when its light was turned on, so that light may still be on",
            )
        elif disk_notice and not matched_lit:
            if confirmation.get("identify_active") is not True:
                confirmation["identify_active"] = None
            confirmation["confirmed"] = False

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
    def changed_disk_notice(
        view: SlotView,
        shown_serial: str | None,
        *,
        refused: bool = False,
    ) -> str | None:
        """Name the disk that the reading behind this press has for a bay when the page showed another one (#1961, #2336).

        Identify is refused before any command when this triggers; Clear still
        runs so turning a light off stays possible. The disk can come from a
        saved assignment, so the text never says that it is in the bay. A bay
        that was not read, or a disk without a serial, is no proof of a change.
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
        tail = ", so no light was turned on" if refused else ""
        return f"The page was out of date: it showed disk {_short(shown)} in bay {view.slot_label}. When you pressed, the last reading had {latest} for that bay{tail}. Use Refresh to update the page."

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
