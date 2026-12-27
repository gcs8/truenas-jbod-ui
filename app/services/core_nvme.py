"""TrueNAS CORE: read controller SMART, never infer a controller from an nvd unit."""
import re

from app.models.domain import SmartSummaryView
from app.services.parsers import parse_smartctl_summary
from app.services.quantastor_smart import is_placeholder_lun, smartctl_serial
from app.services.smart_read_failure import SmartSshFailure
from app.services.smartctl_status import smartctl_exit_failed, smartctl_exit_flags, smartctl_sudo_refusal
from app.services.ssh_probe import SSHCommandResult, ssh_failure_reason
from app.services.truenas_ws import CORE_NVD as NVD

_SETUP = "Sudo refused the NVMe controller lookup; in Admin, run Check setup and then Set up the user again."


def parse(payload: str, serial: str | None) -> SmartSummaryView:
    expected = (serial or "").strip()
    returned = smartctl_serial(payload)
    if not expected or is_placeholder_lun(expected) or not returned or is_placeholder_lun(returned):
        return SmartSummaryView(available=False, message="NVMe SMART withheld: a disk serial number is missing.")
    if returned != expected:
        return SmartSummaryView(available=False, message="NVMe SMART serial numbers differ. Refresh inventory and retry.")
    summary = SmartSummaryView.model_validate(parse_smartctl_summary(payload))
    # Controller health is shared. The first namespace's EUI need not be ours.
    summary.namespace_eui64 = None
    summary.transport_protocol = "NVMe"
    return summary


async def over_ssh(
    disk: str, serial: str | None, run_plan, smart_failure,
) -> tuple[SmartSummaryView | None, SmartSshFailure | None]:
    # FreeBSD 13 nsid opens /dev/<disk> read-only and issues NVME_GET_NSID.
    # devlist doesn't report nvd units. Keep both reads on one SSH session.
    if not NVD.fullmatch(disk):
        raise ValueError("Expected an nvd disk name")
    lookup = f"sudo -n /sbin/nvmecontrol nsid {disk}"

    def target(result: SSHCommandResult) -> str | None:
        if result.command != lookup or not result.ok or result.local_failure or result.exit_code != 0:
            return None
        match = re.fullmatch(r"(nvme[0-9]{1,10})[ \t]+([1-9][0-9]{0,9})", result.stdout.strip())
        if match and int(match[2]) < 0xffffffff:
            return f"/dev/{match[1]}"
        return None

    def planner(results: list[SSHCommandResult]) -> list[str]:
        if not results:
            return [lookup]
        if len(results) == 1 and (path := target(results[0])):
            return [f"sudo -n /usr/local/sbin/smartctl -x -j {path}"]
        return []

    results = await run_plan(planner, initial_commands=[lookup])
    path = target(results[0]) if results else None
    if not path:
        result = results[0] if results else None
        refusal = (smartctl_sudo_refusal(result.exit_code, result.stdout, result.stderr)
                   if result and result.exit_code is not None and not result.local_failure else None)
        kind = refusal or (ssh_failure_reason(result) if result else "no_output")
        message = _SETUP if refusal else "The NVMe controller could not be identified. Refresh inventory and retry."
        return None, SmartSshFailure(message, kind=kind, public_message=message,
                                     exit_status=result.exit_code if result and not result.local_failure else None)
    if len(results) != 2 or results[1].command not in planner(results[:1]):
        return None, SmartSshFailure("No controller reply", kind="no_output")
    result = results[1]
    if (result.local_failure or result.smartctl_sudo_failure or smartctl_exit_failed(result.exit_code)
            or not result.stdout.strip()):
        return None, smart_failure(result, path)
    summary = parse(result.stdout, serial)
    if summary.available:
        summary.smartctl_exit_status = result.exit_code
        summary.smartctl_status_flags = smartctl_exit_flags(result.exit_code)
    return summary, None
