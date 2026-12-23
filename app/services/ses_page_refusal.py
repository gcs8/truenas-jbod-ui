"""An SES page that was read but left out because it is too large (#1308)."""
from __future__ import annotations

from dataclasses import dataclass

SES_PAGE_LABELS = {"aes": "AES page", "ec": "enclosure status page", "join": "joined page"}


@dataclass(slots=True, frozen=True)
class SESPageRefusal:
    """An `sg_ses` page left out because it exceeds the per-page budget.

    `reason` is "elements" or "characters"; `count` is what the page held and
    `limit` the budget it exceeded. A refusal is not "no enclosure": the page
    was read and its evidence was left out (#1308).
    """

    page: str
    reason: str
    count: int
    limit: int
    ses_device: str | None = None

    def describe(self, host: str | None = None) -> str:
        label = SES_PAGE_LABELS.get(self.page, f"{self.page} page")
        source = self.ses_device or "an SES device"
        where = f"{source} on {host}" if host else source
        return (
            f"{label} from {where} was refused: it has {self.count} {self.reason}, over the limit of "
            f"{self.limit} per page. Its enclosure evidence is left out of this refresh."
        )
