"""Finds the serial numbers and IDs of disks in any text, in whatever spelling a system writes them.

First the values that disk fields hold are learned, then every other text is searched for them. A subclass decides
which fields those are and what stands in place of a value. The debug bundle and the redacted snapshot use it.
"""

from __future__ import annotations

import re
import string
from collections.abc import Callable
from typing import Any

# A value found under several kinds gets the alias of the first one listed.
_KIND_ORDER = {kind: order for order, kind in enumerate((
    "serial", "logical_unit_id", "gptid", "sas_address", "lunid", "multipath_lunid", "uuid", "namespace_eui64",
    "namespace_nguid", "attached_sas_address", "persistent_id", "candidate_id", "disk_identity_key", "device", "identifier",
    "transport_address",
))}
# Replaced in their own field only: a PCI address names a socket, and the parts of a key are searched for.
_ONLY_IN_ITS_FIELD = {"transport_address", "disk_identity_key"}

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_NOT_ALNUM = re.compile(r"[^0-9a-z]+")
_PATH_PREFIX = re.compile(
    r"^(?:/dev/)?(?:(?:disk/by-[a-z]+/)?dm-name-|disk/by-[a-z]+/|gptid/|multipath/|mapper/|\{\$?[a-z_]+\}\$?)?"
)
_PART_OF_NAME = re.compile(r"((?:/dev/)?disk/by-[a-z]+/.+|(?:ata|scsi|nvme|usb)-.+)-part\d+")
_ID_PREFIX = r"(?:(?:naa|eui|uuid)\.)?(?:0x)?"
_PREFIX_BEFORE = re.compile(rf"{_ID_PREFIX}(?:(?<![0-9a-z])[23])?$")
_OTHER_HEX = re.compile(rf"(?:wwn-)?{_ID_PREFIX}([0-9a-f]{{8,}})")
# 32 or 16 hex digits, also in groups: a UUID, 50:00:c5:..., or smartctl's "5 000c50 0...".
_GROUPED = tuple(rf"[0-9a-f](?:[ :-]?[0-9a-f]){{{digits - 1}}}" for digits in (32, 16))
_GROUPED_HEX_ANYWHERE = tuple(re.compile(rf"(?=({grouped}))") for grouped in _GROUPED)
# What udev, device mapper, GEOM, ESXi and the TrueNAS API put before a disk ID. The ten digits belong to "vml.".
_WRAPPER = (
    r"/|dev/|vmfs/(?:devices/disks|volumes)/|disk/by-[a-z]+/|(?:gptid|multipath|mapper)/|dm-(?:uuid|name)-|part\d+-|mpath-|enc-|luks-"
    r"|(?:scsi|wwn|nvme)-|(?:naa|eui|uuid)\.|0x|\{\$?[a-z_]+\}\$?|(?P<luks>crypt-luks[12]-)|(?P<vml>vml\.[0-9a-f]{10})"
)
# Only after a wrapper: the type digit of scsi_id (3 for a WWN, 2 for an EUI-64) and the ending of a partition or path.
# The digit goes only if the rest is a whole ID: "naa.2...:1" keeps its 2. An ending is lower case, as the systems
# write it. LUKS adds the name, "vml." the start of the model.
_WRAPPED_ID = re.compile(
    rf"(?P<wrapper>(?:{_WRAPPER})+)?(?(wrapper)[23]??)(?P<id>{'|'.join(_GROUPED)})(?(vml)(?:[0-9a-f]{{12}})?)"
    r"(?(luks)(?:-.+)?|(?(wrapper)(?-i:(?:[-_]part|p|s|:)\d+)?))", re.IGNORECASE,
)
# What follows these is a serial number. Only GEOM adds the partition or slice.
_WRAPPED_SERIAL = re.compile(
    r"(?:(?:/dev/)?(?P<geom>diskid/disk-)|\{\$?serial\}\$?)(?P<whole>(?P<serial>.+?)(?(geom)(?-i:[ps]\d+)?))", re.IGNORECASE,
)
# A name made of parts: "ata-MODEL_SERIAL", "t10.ATA_____MODEL_SERIAL" or the "SERIAL_WWN" of TrueNAS.
_SERIAL_AT_END = re.compile(
    r"(?:.*/)?(?:(?:ata|scsi|nvme|usb)-|t10\.).*_((?:WD-)?(?=[A-Z]*\d)(?=\d*[A-Z])[0-9A-Z]{8,})"
    r"(?:_\d{1,3})?(?:-part\d+|-\d+:\d+|:\d+)?", re.IGNORECASE,
)
_SERIAL_AND_WWN = re.compile(
    r"(?:\{\$?serial_lunid\}\$?)?([0-9A-Z-]{6,})\s*_(?:0x)?([0-9A-F]{32}|[0-9A-F]{16})", re.IGNORECASE,
)
_HEX_ID = re.compile(r"[0-9a-f]{16}|[0-9a-f]{32}")
# As multipath names a disk, or ESXi with a model of any length behind it.
# With "vml.01", all of it is the serial number in hex.
_SCSI_ID = re.compile(
    r"(?:3|(vml\.[0-9a-f]{10}))(?P<id>(?<=vml\.01.{8})[0-9a-f]{16,}|6[0-9a-f]{31}|[0-9a-f]{16}|[0-9a-f]{32})(?(1)[0-9a-f]*)",
    re.IGNORECASE,
)
_GROUP_SEPARATORS = re.compile(r"[ :-]")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_KERNEL_NAME = re.compile(
    r"(?:sd|hd|vd|xvd|da|ada|nda|nvd|nvme|disk|dm-|mpath|md|mmcblk|pass|sg|ses|bsg|cd|sr|loop|zd|zram|mfid|mfisyspd|"
    r"aacd|c\d{1,2}t)[a-z]{0,3}\d{0,4}(?:[a-z]{1,2}\d{1,3}){0,3}"
)
_PLACEHOLDERS = {
    "notavailable", "notreported", "notspecified", "notapplicable", "unavailable", "undefined", "unsupported",
    "defaultstring", "tobefilledbyoem", "serialnumber", "noserial", "virtualdisk", "harddisk",
    "profiles", "mappings", "overrides", "segments", "sqlite3",  # In the names of the bundle's own files.
}
# Events that describe a bay or a pool. Any other event names a disk in its values.
_EVENTS_WITHOUT_A_DISK = {"slot_state_changed", "slot_topology_changed"}
_BETWEEN_NAMES = re.compile(r"""[\s,;()"'|]+""")
_SEED = 6
_LONGEST_NAME = 512


def _lower(text: str) -> str:
    """Lower case for ASCII only, so that every character keeps its place."""
    return text.lower() if text.isascii() else text.translate(_ASCII_LOWER)


def _ungrouped(plain: str) -> str:
    """An ID without the separators of its groups. Anything else stays."""
    digits = _GROUP_SEPARATORS.sub("", plain)
    return digits if _HEX_ID.fullmatch(digits) else plain


class IdentifierSearch:
    def __init__(self) -> None:
        self._fields: set[tuple[str, str]] = set()  # Kind and value of each disk field, as read.
        self._shelf_names: set[str] = set()
        self._aliases: dict[str, str] = {}
        # What _sort_out makes of them, once something asks for it.
        self._values: dict[str, tuple[int, str, str]] | None = None
        self._serials: dict[str, str] = {}  # Lower case -> as read.
        self._whole: set[str] = set()  # Never unwrapped.
        self._same: dict[str, str] = {}  # What is left of a wrapped value -> the serial number that is written like it.
        self._spellings: dict[str, str] = {}  # Lower case, without the path -> plain spelling.
        self._from_names: set[str] = set()  # Serial numbers read from the end of a longer name.
        self._direct_serials: set[str] = set()
        self._named_only: set[str] = set()
        self._upper: set[str] = set()
        self._read: set[str] = set()
        self._systems: set[str] = set()
        self._models: set[str] = set()
        self._shelves: set[str] = set()
        self._search: dict[str, list[int]] | None = None
        self._keys: dict[str, str] = {}
        self._inside_words: dict[str, bool] = {}
        self._replaced: dict[str, str] = {}

    def _alias(self, key: str) -> str:
        """What stands in place of the value known as ``key``."""
        raise NotImplementedError

    @property
    def _known(self) -> dict[str, tuple[int, str, str]]:
        """Plain spelling -> (order of its kind, spelling as read, kind)."""
        return self._sort_out() if self._values is None else self._values

    def _sort_out(self) -> dict[str, tuple[int, str, str]]:
        """Decide what each value is once all are read, so that the order of reading doesn't matter."""
        known = self._values = {}
        self._search = None
        fields = sorted(self._fields)
        self._serials = {_lower(text): text for kind, text in reversed(fields) if kind == "serial"}
        # What only an event names is a serial number, too, also when a field that no text is searched for has it.
        shelf_ids = {self._unwrapped(name) for name in self._shelf_names}
        held = {
            form for kind, text in fields
            if kind not in _ONLY_IN_ITS_FIELD | {"event"}
            and not (kind == "identifier" and self._unwrapped(text) in shelf_ids)
            and not _WRAPPED_SERIAL.fullmatch(text)
            for form in (_lower(text), self._unwrapped(text))
        }
        fields = sorted(
            ("serial" if kind == "event" and self._is_a_new_serial(text, held) else kind, text) for kind, text in fields
        )
        self._serials = {_lower(text): text for kind, text in reversed(fields) if kind == "serial"}
        others = [text for kind, text in fields if kind != "serial"]
        self._whole = set(self._serials)
        # "{serial}0x…" says that this is all of a serial number.
        self._whole.update([self._unwrapped(text) for text in others if _WRAPPED_SERIAL.fullmatch(text)])
        self._same = {}
        for text in others:
            plain = self._unwrapped(text)
            for left, whole in ((plain, _lower(text)), (_ungrouped(plain), plain)):
                if whole in self._whole and left not in self._whole:
                    self._same.setdefault(left, whole)
        self._shelves = {self._plain("identifier", name) for name in self._shelf_names}
        self._spellings = {}
        self._upper = set()
        # What an event names depends on all the others.
        for event in (False, True):
            for kind, text in fields:
                if (kind == "event") is event:
                    kind = self._event_kind(text) if event else kind
                    plain = self._plain(kind, text)
                    # The smallest spelling, so that every bundle has the same alias.
                    entry = (_KIND_ORDER.get(kind, len(_KIND_ORDER)), text, kind)
                    keys = {plain}
                    extra: set[str] = set()
                    if event or kind != "serial":
                        unwrapped = self._unwrapped(text)
                        extra = {unwrapped, _ungrouped(unwrapped)}
                        keys |= {key for key in extra if key not in self._serials} | {self._key(kind, text)}
                    for key in keys:
                        known[key] = min(known.get(key, entry), entry)
                    if kind != "device" and text.isupper():
                        self._upper |= keys | extra
                    spelling = _lower(text) if kind == "serial" else _PATH_PREFIX.sub("", _lower(text), count=1)
                    self._spellings.setdefault(spelling, plain)
        self._named_only = self._from_names - self._direct_serials - {
            self._plain(kind, text) for kind, text in fields if kind not in _ONLY_IN_ITS_FIELD | {"serial"}
        }
        return known

    def _is_a_new_serial(self, text: str, held: set[str]) -> bool:
        lowered = _lower(text)
        return lowered not in held and lowered == self._unwrapped(text) and not _KERNEL_NAME.fullmatch(lowered)

    def _key(self, kind: str, text: str) -> str:
        """The spelling under which a value is known.

        A serial number is never unwrapped, so two of them always differ. Any other value loses its known
        wrappers. If what is left is known, it is that serial number or ID.
        """
        if self._values is None:
            self._sort_out()
        plain = self._plain(kind, text.strip())
        return self._same.get(plain, plain)

    def _plain(self, kind: str, text: str) -> str:
        lowered = _lower(text)
        return lowered if kind == "serial" or lowered in self._whole else self._unwrapped(text)

    def _unwrapped(self, text: str) -> str:
        lowered = _lower(text)
        if len(text) > _LONGEST_NAME:
            return lowered
        if match := _WRAPPED_SERIAL.fullmatch(text):
            # "…p1" is a partition unless a serial number is written exactly so.
            return _lower(match["whole" if self._serials.get(_lower(match["whole"])) == match["whole"] else "serial"])
        if match := _WRAPPED_ID.fullmatch(text):
            written = _lower(match["id"])
            return written if written in self._serials else _GROUP_SEPARATORS.sub("", written)
        name = _PATH_PREFIX.sub("", _PART_OF_NAME.sub(r"\1", lowered), count=1)
        match = _OTHER_HEX.fullmatch(name)
        return match[1] if match else name

    def _learn(self, kind: str, value: Any, *, from_name: bool = False) -> None:
        text = str(value or "").strip()
        if not text:
            return
        if kind == "serial" and not from_name:
            lowered = _lower(text)
            if lowered not in self._direct_serials:
                self._direct_serials.add(lowered)
                self._values = None
        if (kind, text) in self._fields:
            return
        if kind == "device" and ", " in text:
            for name in text.split(", "):
                self._learn(kind, name)
            return
        if kind == "disk_identity_key" and text.count("|") == 2:
            serial, _, persistent_id = text.split("|")
            self._learn("serial", serial)
            self._learn("gptid", persistent_id)
        if kind == "serial" or len(text) > _LONGEST_NAME:
            pass
        elif match := _SERIAL_AND_WWN.fullmatch(text):
            self._learn("serial", match[1])
            self._learn("logical_unit_id", match[2])
        elif match := _SERIAL_AT_END.fullmatch(text):
            self._from_names.add(_lower(match[1]))
            self._learn("serial", match[1], from_name=True)
        elif (match := _WRAPPED_SERIAL.fullmatch(text)) and not match["geom"]:
            self._learn("serial", match["serial"])
        self._fields.add((kind, text))
        self._values = None

    def _learn_from_text(self, text: str) -> None:
        """Learn the serial numbers and IDs in the device names of a text, such as "naa.5000c5..." or "ata-MODEL_SERIAL"."""
        if text in self._read or len(text) < _SEED:
            return
        self._read.add(text)
        for name in {text, *(word.rstrip(".:") for word in _BETWEEN_NAMES.split(text))}:
            if name[:1] == "{" and (match := _SERIAL_AND_WWN.fullmatch(name)):
                self._learn("serial", match[1])
                self._learn("lunid", match[2])
            elif match := _SERIAL_AT_END.fullmatch(name):
                self._from_names.add(_lower(match[1]))
                self._learn("serial", match[1], from_name=True)
            elif (match := _WRAPPED_SERIAL.fullmatch(name)) and not (match["geom"] and _BETWEEN_NAMES.search(name)):
                self._learn("serial", match["serial"])  # GEOM writes no spaces: what follows one is the rest of the text.
            elif (match := _WRAPPED_ID.fullmatch(name)) and match["wrapper"] or (match := _SCSI_ID.fullmatch(name)):
                self._learn("lunid", match["id"])

    def _learn_name(self, field: str, value: Any) -> None:
        """Names that an ordinary text may hold, although a disk field holds the same."""
        names = {
            "system_id": self._systems, "default_system_id": self._systems, "model": self._models,
            "enclosure_identifier": self._shelf_names,
        }.get(field)
        if names is not None and isinstance(value, str):
            name = value.strip() if names is self._shelf_names else _lower(value.strip())
            if name not in names:
                names.add(name)
                self._values = None

    # --- The search for those values in everything else ---

    def _how_to_find(self, plain: str) -> bool | None:
        """None: too ordinary to search for. True: also inside a longer word."""
        _, spelling, kind = self._known[plain]
        if (kind in _ONLY_IN_ITS_FIELD or (kind == "identifier" and plain in self._shelves)) and (
            whole := self._same.get(plain)
        ) in self._known:
            _, spelling, kind = self._known[whole]
        core = _NOT_ALNUM.sub("", plain)
        if (
            kind in _ONLY_IN_ITS_FIELD
            or len(plain) < _SEED or len(core) < 6 or len(set(core)) < 3
            or core in _PLACEHOLDERS
            # Kernel names are lower case. A serial number such as "HD7W2VA592" only has the same form.
            or (kind in {"device", "identifier"} and _KERNEL_NAME.fullmatch(plain) and plain in spelling)
            # The slot details list the shelf's own ID among the identifiers of a disk.
            or (kind == "identifier" and plain in self._shelves)
            # A WWN or UUID is never taken for a name.
            or (plain in self._systems | self._models and not _HEX_ID.fullmatch(plain))
            or (plain in self._named_only and any(plain in model for model in self._models))
        ):
            return None
        if core.isalpha():
            return False if kind != "device" and len(core) >= 8 and (spelling.isupper() or plain in self._upper) else None
        if core.isdigit():
            return None if len(core) < 8 else len(core) >= 12
        return len(core) >= 8

    def _searched(self) -> dict[str, list[int]]:
        """The first characters of the values to search for, with the lengths that start so, longest first."""
        known = self._known
        if self._search is None:
            how = {plain: self._how_to_find(plain) for plain in known}
            plain_of = self._spellings | {plain: plain for plain in known}
            self._keys = {spelling: self._same.get(plain, plain) for spelling, plain in plain_of.items()}
            self._inside_words = {
                spelling: bool(how[plain]) for spelling, plain in plain_of.items() if how[plain] is not None
            }
            lengths: dict[str, set[int]] = {}
            for spelling in self._inside_words:
                lengths.setdefault(spelling[:_SEED], set()).add(len(spelling))
            self._search = {start: sorted(found, reverse=True) for start, found in lengths.items()}
            self._replaced = {}
        return self._search

    def sweep_text(self, text: str) -> str:
        search = self._searched()
        if not search or len(text) < _SEED:
            return text
        if (known := self._replaced.get(text)) is not None:
            return known
        result = text if _DIGEST.fullmatch(text) else self._replace(text, search)
        if len(text) <= 256:
            if len(self._replaced) >= 100_000:
                self._replaced.clear()
            self._replaced[text] = result
        return result

    def _grouped(self, lowered: str) -> dict[int, tuple[int, str]]:
        """Where a known ID stands in groups: start -> end and the ID."""
        found: dict[int, tuple[int, str]] = {}
        for grouped in _GROUPED_HEX_ANYWHERE:
            for match in grouped.finditer(lowered):
                plain = _GROUP_SEPARATORS.sub("", match[1])
                if plain != match[1] and plain in self._inside_words:
                    found.setdefault(match.start(), (match.end(1), plain))
        return found

    def _replace(self, text: str, search: dict[str, list[int]]) -> str:
        """Replace from left to right, and the longest known value at each place."""
        lowered = _lower(text)
        grouped = self._grouped(lowered)
        end, position, parts = 0, 0, []
        last = len(text) - _SEED
        while position <= last:
            stop, value = grouped.get(position, (position, ""))
            for length in search.get(lowered[position:position + _SEED], ()):
                after = position + length
                if after < stop:
                    break
                found = lowered[position:after]
                if (inside_words := self._inside_words.get(found)) is not None and (inside_words or not (
                    lowered[max(position - 1, 0):position].isalnum() or lowered[after:after + 1].isalnum()
                )):
                    stop, value = after, found
                    break
            if not value:
                position += 1
                continue
            prefix = _PREFIX_BEFORE.search(lowered, max(end, position - 7), position)
            parts += text[end:prefix.start() if prefix else position], self._alias(self._keys[value])
            end = position = stop
        return "".join((*parts, text[end:])) if parts else text

    def _event_value(self, event_type: Any, value: Any, change: Callable[[str, Any], Any], *, learning: bool = False) -> Any:
        """The old or new value of an event, as ``summarize_record`` in domain.py writes it."""
        if not isinstance(value, str) or not value or event_type in _EVENTS_WITHOUT_A_DISK:
            return value
        if event_type == "slot_multipath_changed":
            first, *rest = value.split(" / ")
            if first not in {"no multipath", "direct path set"}:
                first = change("device", first)
            for index, part in enumerate(rest):
                word, _, names = part.partition(" ")
                if word in {"active", "primary", "failed"} and names:
                    rest[index] = f"{word} {change('device', names)}"
            return " / ".join((str(first), *rest))
        if value == "unknown disk":
            return value
        return change("event" if learning else self._event_kind(value), value)

    def _event_kind(self, value: str) -> str:
        """The event doesn't say which field of the disk this is. A wrapped value is no serial number."""
        key = self._key("identifier", value)
        kind = self._known[key][2] if key in self._known else None
        if kind is None or kind in _ONLY_IN_ITS_FIELD or (kind == "identifier" and key in self._shelves):
            kind = "device" if _KERNEL_NAME.fullmatch(key) else "serial"
        return "gptid" if kind == "serial" and key != _lower(value.strip()) else kind
