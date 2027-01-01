from __future__ import annotations

import logging
import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from admin_service.services.runtime_control import DockerRuntimeError, reserve_runtime_targets
from app.models.domain import DebugBundleExportRequest, SystemBackupExportRequest
from history_service import restore_recovery, work_folders
from history_service.backup_capacity import require_space
from history_service.store import HistoryStore
from history_service.system_backup import DEBUG_STATE_KEY, SystemBackupService

logger = logging.getLogger(__name__)

_MAINTENANCE_RESERVATION_TARGET = "\0admin-maintenance"


@dataclass(slots=True)
class MaintenanceOutcome:
    stopped_containers: list[str]
    restarted_containers: list[str]
    # Containers that were stopped for the operation but could not be started again.
    # The operation itself still completed; callers must surface these so the operator
    # knows what is still down.
    restart_failures: dict[str, str] = field(default_factory=dict)
    final_running_containers: list[str] = field(default_factory=list)


class MaintenanceStopError(DockerRuntimeError):
    """A requested service stop failed, so the maintenance operation was not attempted.

    Carries the containers that were already stopped and (best effort) restarted so the
    operator can see the runtime state the sidecar left behind.
    """

    def __init__(
        self,
        message: str,
        *,
        failed_key: str,
        stopped_containers: list[str],
        restarted_containers: list[str],
        restart_failures: dict[str, str],
        final_running_containers: list[str],
    ) -> None:
        super().__init__(message)
        self.failed_key = failed_key
        self.stopped_containers = list(stopped_containers)
        self.restarted_containers = list(restarted_containers)
        self.restart_failures = dict(restart_failures)
        self.final_running_containers = list(final_running_containers)


class MaintenanceOperationError(DockerRuntimeError):
    """The maintenance operation failed and one or more stopped services stayed down."""

    def __init__(
        self,
        operation_error: Exception,
        *,
        stopped_containers: list[str],
        restarted_containers: list[str],
        restart_failures: dict[str, str],
        final_running_containers: list[str],
    ) -> None:
        failure_detail = ", ".join(
            f"{key} ({reason})" for key, reason in restart_failures.items()
        )
        super().__init__(
            f"{operation_error} Maintenance cleanup could not restart: {failure_detail}."
        )
        self.operation_error = operation_error
        self.stopped_containers = list(stopped_containers)
        self.restarted_containers = list(restarted_containers)
        self.restart_failures = dict(restart_failures)
        self.final_running_containers = list(final_running_containers)


class AdminMaintenanceService:
    def __init__(
        self,
        backup_service,
        runtime_service,
        *,
        clean_backup_targets: list[str] | tuple[str, ...],
    ) -> None:
        self.backup_service = backup_service
        self.runtime_service = runtime_service
        self.clean_backup_targets = tuple(clean_backup_targets)
        self._reservation_targets = (
            *self.clean_backup_targets,
            _MAINTENANCE_RESERVATION_TARGET,
        )

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _stage_archive_snapshot(archive_path: Path) -> tuple[Path, Path]:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(archive_path, flags)
        except OSError as exc:
            raise ValueError("Backup bundle archive could not be opened.") from exc
        try:
            workspace = work_folders.make("truenas-jbod-ui-admitted-import-")
            snapshot = workspace / "bundle.archive"
            try:
                metadata = os.fstat(descriptor)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    raise ValueError("Backup bundle archive exceeds its size or type limits.")
                require_space(workspace, metadata.st_size, "Restore")
                copied = 0
                with os.fdopen(os.dup(descriptor), "rb", closefd=True) as source, snapshot.open(
                    "xb"
                ) as destination:
                    while chunk := source.read(1024 * 1024):
                        copied += len(chunk)
                        if copied > metadata.st_size:
                            raise ValueError("Backup bundle archive changed while being staged.")
                        destination.write(chunk)
                    if copied != metadata.st_size:
                        raise ValueError("Backup bundle archive changed while being staged.")
                    destination.flush()
                    os.fsync(destination.fileno())
                snapshot.chmod(0o400)
                workspace.chmod(0o500)
                return snapshot, workspace
            except Exception:
                shutil.rmtree(workspace, ignore_errors=True)
                raise
        finally:
            os.close(descriptor)

    def _stop_targets(
        self,
        initially_running: list[str],
        *,
        restart_on_failure: bool,
        active_keys: Callable[[list[str]], list[str]] | None = None,
    ) -> list[str]:
        """Stop every running clean-backup target, failing closed."""

        stopped: list[str] = []
        observe_active = active_keys or self.runtime_service.running_container_keys
        for key in initially_running:
            try:
                self.runtime_service.stop_container(key)
            except DockerRuntimeError as exc:
                logger.warning("Failed to stop container %s for maintenance: %s", key, exc)
                restarted: list[str] = []
                restart_failures: dict[str, str] = {}
                final_running: list[str] = []
                try:
                    observed_running: set[str] | None = set(
                        observe_active(initially_running)
                    )
                except DockerRuntimeError:
                    observed_running = None
                if observed_running is not None and key not in observed_running:
                    stopped.append(key)
                if restart_on_failure:
                    restarted, restart_failures, final_running = self._restore_initial_running(
                        initially_running,
                        stopped,
                    )
                elif observed_running is not None:
                    final_running = [
                        item for item in initially_running if item in observed_running
                    ]
                detail = f"Failed to stop container '{key}' before maintenance: {exc}"
                if stopped:
                    detail += f" Already stopped: {', '.join(stopped)}."
                    detail += f" Restarted: {', '.join(restarted) or 'none'}."
                if restart_failures:
                    detail += " Still stopped: " + ", ".join(
                        f"{failed_key} ({reason})" for failed_key, reason in restart_failures.items()
                    ) + "."
                raise MaintenanceStopError(
                    detail,
                    failed_key=key,
                    stopped_containers=stopped,
                    restarted_containers=restarted,
                    restart_failures=restart_failures,
                    final_running_containers=final_running,
                ) from exc
            stopped.append(key)
        return stopped

    def _restore_initial_running(
        self,
        initially_running: list[str],
        stopped: list[str],
    ) -> tuple[list[str], dict[str, str], list[str]]:
        """Best-effort restore with separate transition and final-state evidence."""

        start_errors: dict[str, str] = {}
        start_attempts: set[str] = set()
        try:
            currently_running = set(
                self.runtime_service.running_container_keys(initially_running)
            )
        except DockerRuntimeError:
            currently_running = set()
        for key in initially_running:
            if key in currently_running:
                continue
            start_attempts.add(key)
            try:
                self.runtime_service.start_container(key)
            except DockerRuntimeError as exc:
                logger.warning("Failed to restart container %s after maintenance: %s", key, exc)
                start_errors[key] = str(exc)
        try:
            final_running = set(
                self.runtime_service.running_container_keys(initially_running)
            )
        except DockerRuntimeError as exc:
            final_running = set()
            start_errors = {key: str(exc) for key in initially_running}
        restarted = [
            key
            for key in stopped
            if key in start_attempts and key in final_running
        ]
        failures = {
            key: start_errors.get(key, "not observed running after restart")
            for key in initially_running
            if key not in final_running
        }
        final_state = [key for key in initially_running if key in final_running]
        return restarted, failures, final_state

    def _run_with_quiesced_services(
        self,
        operation: Callable[[list[str]], Any],
        *,
        stop_services: bool,
        restart_services: bool,
        stop_targets: tuple[str, ...] | None = None,
        stop_any_unstopped: bool = False,
    ) -> tuple[Any, MaintenanceOutcome]:
        stopped_containers: list[str] = []
        restarted_containers: list[str] = []
        restart_failures: dict[str, str] = {}
        final_running_containers: list[str] = []
        initially_running: list[str] = []
        if stop_services:
            targets = self.clean_backup_targets if stop_targets is None else stop_targets
            active_keys = (
                getattr(
                    self.runtime_service,
                    "unstopped_container_keys",
                    self.runtime_service.running_container_keys,
                )
                if stop_any_unstopped
                else self.runtime_service.running_container_keys
            )
            initially_running = active_keys(targets)
            stopped_containers = self._stop_targets(
                initially_running,
                restart_on_failure=restart_services,
                active_keys=active_keys,
            )
        try:
            result = operation(stopped_containers)
        except Exception as operation_error:
            if stop_services and restart_services:
                (
                    restarted_containers,
                    restart_failures,
                    final_running_containers,
                ) = self._restore_initial_running(
                    initially_running,
                    stopped_containers,
                )
            if restart_failures:
                raise MaintenanceOperationError(
                    operation_error,
                    stopped_containers=stopped_containers,
                    restarted_containers=restarted_containers,
                    restart_failures=restart_failures,
                    final_running_containers=final_running_containers,
                ) from operation_error
            raise
        if stop_services and restart_services:
            (
                restarted_containers,
                restart_failures,
                final_running_containers,
            ) = self._restore_initial_running(
                initially_running,
                stopped_containers,
            )
        return result, MaintenanceOutcome(
            stopped_containers,
            restarted_containers,
            restart_failures,
            final_running_containers,
        )

    # --------------------------------------------------------------- operations

    def export_bundle(
        self,
        payload: SystemBackupExportRequest,
        *,
        stop_services: bool = False,
        restart_services: bool = True,
    ) -> tuple[Any, MaintenanceOutcome]:
        with reserve_runtime_targets(self._reservation_targets):
            def operation(_stopped: list[str]) -> Any:
                return self.backup_service.export_bundle_to_file(
                    encrypt=payload.encrypt,
                    passphrase=payload.passphrase,
                    packaging=payload.packaging,
                    included_paths=payload.included_paths,
                )

            return self._run_with_quiesced_services(
                operation,
                stop_services=stop_services,
                restart_services=restart_services,
            )

    def _debug_runtime_snapshot(self) -> dict[str, Any]:
        runtime = self.runtime_service.status_payload()
        if runtime.get("available"):
            return runtime
        # A health response cannot tell support whether a container stopped, so
        # the reason, the container state and the health check stay apart.
        reason = runtime.get("detail") or "Unknown (no runtime control)."
        return {
            "available": False, "mode": runtime.get("mode"), "detail": reason,
            "containers": [
                {
                    "key": card["key"], "label": card["label"], "running": None,
                    "status": "unknown", "status_text": reason,
                    "lifecycle_state": "unknown", "lifecycle_label": "Unknown",
                    "health_check": card.get("status"), "health_check_detail": card.get("status_text"),
                }
                for card in runtime.get("containers", [])
            ],
        }

    def export_debug_bundle(
        self,
        payload: DebugBundleExportRequest,
        *,
        stop_services: bool = True,
        restart_services: bool = True,
    ) -> tuple[Any, MaintenanceOutcome]:
        with reserve_runtime_targets(self._reservation_targets):
            include_debug_state = not payload.included_paths or DEBUG_STATE_KEY in payload.included_paths
            runtime_before = self._debug_runtime_snapshot() if include_debug_state else None

            def operation(stopped_containers: list[str]) -> Any:
                # Without runtime control nothing was stopped; don't ask every service twice.
                runtime_after_stop = (
                    self._debug_runtime_snapshot()
                    if runtime_before and runtime_before["available"]
                    else runtime_before
                )
                return self.backup_service.export_debug_bundle_to_file(
                    encrypt=payload.encrypt,
                    passphrase=payload.passphrase,
                    packaging=payload.packaging,
                    included_paths=payload.included_paths,
                    scrub_secrets=payload.scrub_secrets,
                    scrub_disk_identifiers=payload.scrub_disk_identifiers,
                    runtime_payload=(
                        {"before_stop": runtime_before, "after_stop": runtime_after_stop}
                        if include_debug_state
                        else None
                    ),
                    maintenance_payload=(
                        {
                            "stop_services": stop_services,
                            "restart_services": restart_services,
                            "stopped_containers": list(stopped_containers),
                        }
                        if include_debug_state
                        else None
                    ),
                )

            return self._run_with_quiesced_services(
                operation,
                stop_services=stop_services,
                restart_services=restart_services,
            )

    def settle_interrupted_restore(
        self,
        store: HistoryStore,
        choice: Literal["finish", "undo"],
        *,
        confirm_unpaused: bool = False,
    ) -> tuple[dict[str, Any], MaintenanceOutcome]:
        """Finish or undo it while the main UI and History are paused, as for a restore."""
        with reserve_runtime_targets((*self._reservation_targets, "ui", "history")):
            restore_recovery.require_waiting(store)

            def operation(stopped: list[str]) -> dict[str, Any]:
                self.runtime_service.require_restore_quiescence(stopped, confirm_unpaused=confirm_unpaused)
                return restore_recovery.settle(store, choice)

            result, outcome = self._run_with_quiesced_services(
                operation,
                stop_services=not confirm_unpaused,
                restart_services=True,
                stop_targets=("ui", "history"),
                stop_any_unstopped=True,
            )
            return {**result, "next_step": self._start_step(outcome, later=result["restore_again"])}, outcome

    def _start_step(self, outcome: MaintenanceOutcome, *, later: bool) -> str:
        """Which of the two does not run, apart from a failed restart, which is reported by itself.

        Nothing records who stopped them, the interrupted restore or a person, so none is started here.
        """
        runtime = self.runtime_service.status_payload()
        running = {card["key"]: card["running"] for card in runtime["containers"]} if runtime["available"] else {}
        names = {"ui": "the main UI", "history": "History"}
        down = [name for key, name in names.items() if running.get(key) is False and key not in outcome.stopped_containers]
        unknown = [name for key, name in names.items() if running.get(key) is None]
        when = "after that" if later else "now"
        steps = []
        if down:
            steps.append(f"Start {' and '.join(down)} {when}: {'they were' if len(down) > 1 else 'it was'} already stopped. "
                         "Use Start under Containers in Setup + Maintenance.")
        if unknown:
            steps.append(f"Admin can't tell whether {' and '.join(unknown)} {'are' if len(unknown) > 1 else 'is'} running. "
                         f"Start what is stopped {when}, and restart what still runs.")
        return " ".join(steps)

    def import_bundle_from_file(
        self,
        archive_path: Path,
        *,
        passphrase: str | None = None,
        expected_encrypted: bool | None = None,
        stop_services: bool = False,
        restart_services: bool = True,
        confirm_unpaused: bool = False,
        admission_callback: Callable[[str, str], None] | None = None,
        starting_callback: Callable[[], None] | None = None,
    ) -> tuple[dict[str, Any], MaintenanceOutcome]:
        # A custom pause list must not let another Admin action start a writer.
        with reserve_runtime_targets((*self._reservation_targets, "ui", "history")):
            snapshot, workspace = self._stage_archive_snapshot(archive_path)
            primary_error: Exception | None = None
            try:
                preflight = getattr(
                    self.backup_service,
                    "preflight_import_bundle_file",
                    self.backup_service.inspect_bundle_file,
                )
                preflighted = preflight(
                    snapshot,
                    passphrase=passphrase,
                    expected_encrypted=expected_encrypted,
                    identity_callback=admission_callback,
                )
                # The staged snapshot is read-only, so a matching digest at import time
                # means the history integrity check already covered these bytes.
                preflighted_digest = preflighted if isinstance(preflighted, str) else None

                def operation(stopped: list[str]) -> dict[str, Any]:
                    # Skipping automatic stops is not evidence of an offline restore.
                    self.runtime_service.require_restore_quiescence(
                        stopped,
                        confirm_unpaused=confirm_unpaused,
                    )
                    extra: dict[str, Any] = {}
                    if isinstance(self.backup_service, SystemBackupService):
                        extra["starting_callback"] = starting_callback
                    elif starting_callback is not None:
                        starting_callback()
                    return self.backup_service.import_bundle_from_file(
                        snapshot,
                        passphrase=passphrase,
                        expected_encrypted=expected_encrypted,
                        preflighted_archive_sha256=preflighted_digest,
                        **extra,
                    )

                return self._run_with_quiesced_services(
                    operation,
                    stop_services=stop_services,
                    restart_services=restart_services,
                    stop_targets=("ui", "history"),
                    stop_any_unstopped=True,
                )
            except Exception as exc:
                primary_error = exc
                raise
            finally:
                try:
                    workspace.chmod(0o700)
                    # The staged copy is read-only; make it writable again so the
                    # removal also works where a read-only file cannot be unlinked.
                    snapshot.chmod(0o600)
                    shutil.rmtree(workspace)
                except Exception:
                    if primary_error is not None:
                        raise RuntimeError(
                            f"{primary_error} Backup admission snapshot cleanup also failed."
                        ) from primary_error
                    raise RuntimeError("Backup admission snapshot cleanup failed.")
