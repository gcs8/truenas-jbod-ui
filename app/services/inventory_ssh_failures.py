"""Local failure classification and paused results for inventory SSH batches."""

from __future__ import annotations

from datetime import datetime
from typing import Iterable

from app.services.ssh_probe import SSHCommandResult, SSHLocalFailure

# Why a read failed, in plain words. A reason not listed here says no more than that it failed.
SSH_READ_FAILURE_WORDS: dict[str, str] = {
    "device_busy": "the controller or device was busy and is read again at the next refresh",
    "timeout": "no answer in time",
    "channel_refused": "the SSH server refused another command",
    "command_not_found": "the command was not found on the host",
    "permission_denied": "permission was denied",
    "sudo_password_required": "sudo asked for a password",
}

# Local connection failures that pause optional SSH batches for a while.
SSH_CONNECTION_STARTUP_FAILURE_REASONS = frozenset(
    {"connection_refused", "host_unreachable", "protocol_error", "ssh_transport_failed", "timeout"}
)


class InventorySSHFailureMixin:
    @staticmethod
    def _paused_ssh_results(commands: Iterable[str], backoff_until: datetime) -> list[SSHCommandResult]:
        message = (
            "Skipping optional SSH command batch after a recent connection startup failure; "
            f"retry after {backoff_until.isoformat()}."
        )
        failure = SSHLocalFailure("retry_backoff", retry_after=backoff_until)
        return [
            SSHCommandResult(command=command, ok=False, stderr=message, exit_code=255, local_failure=failure)
            for command in commands
        ]

    @staticmethod
    def _optional_ssh_transport_failure(
        results: Iterable[SSHCommandResult],
    ) -> tuple[str, int | None, str | None] | None:
        """One local failure shared by every result, or None.

        The category, and the retry time of a paused host, come from the
        failure this process recorded, never from the result's text.
        """
        result_list = list(results)
        if not result_list:
            return None
        failures = [
            local_failure
            for result in result_list
            if not result.ok and isinstance(local_failure := getattr(result, "local_failure", None), SSHLocalFailure)
        ]
        if len(failures) != len(result_list):
            return None
        reasons = {failure.reason for failure in failures}
        if len(reasons) != 1:
            return None
        reason = next(iter(reasons))
        exit_codes = {result.exit_code for result in result_list}
        exit_code = next(iter(exit_codes)) if len(exit_codes) == 1 else None
        retry_at: str | None = None
        if reason in {"retry_backoff", "connection_budget"}:
            retry_times = {failure.retry_after for failure in failures}
            retry_after = next(iter(retry_times)) if len(retry_times) == 1 else None
            if isinstance(retry_after, datetime):
                retry_at = retry_after.isoformat()
        return reason, exit_code, retry_at

    @staticmethod
    def _is_ssh_connection_startup_failure(results: list[SSHCommandResult]) -> bool:
        if len(results) == 0:
            return False
        return all(
            not result.ok
            and isinstance(local_failure := getattr(result, "local_failure", None), SSHLocalFailure)
            and not local_failure.during_command
            and local_failure.reason in SSH_CONNECTION_STARTUP_FAILURE_REASONS
            for result in results
        )
