"""Classify failed SMART reads from source evidence, never diagnostic prose."""
from typing import Literal

from app.services.truenas_ws import TrueNASAPIError, classify_remote_failure


SmartFailureReason = Literal["refused", "unavailable"]
_SSH_REFUSALS = frozenset({
    "sudo_denied", "sudo_password_required", "auth_failed", "destination_not_approved",
    "host_key_rejected", "channel_refused",
})


class SmartSshFailure(str):
    """A SMART-over-SSH failure, with its origin recorded where it is produced.

    Only ``public_message`` is shown to the operator. ``kind`` and a real
    remote ``exit_status``, when known, are the facts used in the service log.
    """

    kind: str
    public_message: str | None
    exit_status: int | None

    def __new__(
        cls,
        text: str,
        *,
        kind: str,
        public_message: str | None = None,
        exit_status: int | None = None,
    ) -> "SmartSshFailure":
        failure = super().__new__(cls, text)
        failure.kind = kind
        failure.public_message = public_message
        failure.exit_status = exit_status if isinstance(exit_status, int) and not isinstance(exit_status, bool) else None
        return failure


def smart_failure_reason(error: str | TrueNASAPIError | None) -> SmartFailureReason:
    if isinstance(error, SmartSshFailure) and error.kind in _SSH_REFUSALS:
        return "refused"
    if isinstance(error, TrueNASAPIError):
        category, _ = classify_remote_failure(error)
        if category == "authentication_failed" or (category == "remote_error" and error.errname in {"EACCES", "EPERM"}):
            return "refused"
    return "unavailable"
