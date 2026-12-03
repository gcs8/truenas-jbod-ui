"""Reduce SES occupancy without separating a decision from its evidence."""

Presence = tuple[bool | None, str | None, bool]
SOURCE_STRENGTH = {
    None: 0,
    "sesutil_show": 10,
    "sg_ses_ec": 20,
    "sesutil_map": 30,
    "sg_ses_aes": 40,
    "sg_ses_join": 40,
    "enclosure_sysfs": 50,
}


def reduce_presence(existing: Presence, incoming: Presence) -> Presence:
    present, source, conflict = existing
    value, origin, disputed = incoming
    if value is None:
        return existing
    rank, other = SOURCE_STRENGTH.get(source, 0), SOURCE_STRENGTH.get(origin, 0)
    if present is None or other > rank:
        return incoming
    if other < rank:
        return existing
    if present != value:
        # Prefer presence on a tie, but keep the disagreement and the source
        # that supplied the positive observation, not the other one's label.
        return True, source if present else origin, True
    return present, source or origin, conflict or disputed


class DescriptorPresence:
    """One descriptor: positive evidence wins within its own report.

    Keep the decision without SAS address evidence too. Only after all bays
    are parsed can we know whether that address identifies a disk at all.
    """

    def __init__(self):
        self.present: bool | None = None
        self.without_address: bool | None = None

    def append(self, value: bool) -> None:
        self.without_address = bool(self.without_address or value)
        self.append_address(value)

    def append_address(self, value: bool) -> None:
        self.present = bool(self.present or value)
