"""TrueNAS CORE resolves an nvd namespace to a controller in disk.smartctl."""
from app.models.domain import SmartSummaryView
from app.services.parsers import parse_smartctl_summary
from app.services.quantastor_smart import is_placeholder_lun, smartctl_serial
from app.services.truenas_ws import CORE_NVD as NVD

__all__ = ["NVD", "parse"]


def parse(payload: str, serial: str | None) -> SmartSummaryView | None:
    summary = SmartSummaryView.model_validate(parse_smartctl_summary(payload))
    expected = (serial or "").strip()
    returned = smartctl_serial(payload)
    if not returned and not summary.available:
        return None  # No reading, not a reply identifying another disk.
    if not expected or is_placeholder_lun(expected) or not returned or is_placeholder_lun(returned):
        return SmartSummaryView(available=False, message="NVMe SMART withheld: a disk serial number is missing.")
    if returned != expected:
        return SmartSummaryView(available=False, message="NVMe SMART serial numbers differ. Refresh inventory and retry.")
    # Controller health is shared. The first namespace's EUI need not be ours.
    summary.namespace_eui64 = None
    summary.transport_protocol = "NVMe"
    return summary if summary.available else None
