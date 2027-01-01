"""Select physical SMART paths on the QuantaStor node running the SSH plan."""
import json
import re
import shlex
from collections.abc import Callable, Mapping

from app.config import normalize_text
from app.models.domain import SlotView
from app.services.smart_read_failure import SmartSshFailure
from app.services.ssh_probe import SSHCommandResult


_DM_PATH = re.compile(
    r"dm-[0-9]+|(?:dm-name-|mapper/|disk/by-dmuuid/(?:dm-uuid-)?mpath-|"
    r"disk/by-id/dm-(?:name-|uuid-mpath-))[a-zA-Z0-9_+.-]+"
)
_DM_PREFIXES = ("dm-", "mapper/", "disk/by-dmuuid/", "disk/by-id/dm-")

# No sudo, recursion or arbitrary commands. Shell glob order is deterministic in
# the C locale. Each input produces one bounded WWID/path pair or a skip marker.
_RESOLVE = r"""export LC_ALL=C
cd /dev || exit 1
dev_root=$(pwd -P) || exit 1
dm_identity() {
    node=$1
    [ -b "$node" ] || return 1
    case "$node" in
        dm-[0-9]*) [ ! -L "$node" ] || return 1; dm=$node ;;
        *)
            [ -L "$node" ] || return 1
            # Preserve trailing newlines until the full physical path is checked.
            target=$(readlink -en "$node" && printf .) || return 1
            minor=${target#"$dev_root"/dm-}; minor=${minor%.}
            case "$minor" in ''|*[!0-9]*) return 1 ;; esac
            dm=dm-$minor ;;
    esac
    [ ! -e "/sys/block/$dm/partition" ] || return 1
    IFS= read -r uuid 2>/dev/null < "/sys/block/$dm/dm/uuid"
}

resolve_map() {
    dm_identity "$1" || return 1
    case "$uuid" in
        CRYPT-?*)
            set -- /sys/block/"$dm"/slaves/*
            [ "$#" = 1 ] && [ -L "$1" ] || return 1
            slave=${1##*/}
            case "$slave" in dm-[0-9]*) ;; *) return 1 ;; esac
            case "${slave#dm-}" in *[!0-9]*) return 1 ;; esac
            [ "$1" -ef "/sys/block/$slave" ] && dm_identity "$slave" || return 1 ;;
    esac
    case "$uuid" in mpath-?*) wwid=${uuid#mpath-} ;; *) return 1 ;; esac
    case "$wwid" in *[!a-zA-Z0-9_+.-]*) return 1 ;; esac
    [ "${#wwid}" -le 255 ] || return 1
    set -- /sys/block/"$dm"/slaves/*
    [ "$#" -le 256 ] || return 1
    for entry do
        node=${entry##*/}
        case "$node" in sd[a-z]*) ;; *) continue ;; esac
        case "${node#sd}" in *[!a-z]*) continue ;; esac
        [ -L "$entry" ] && [ "$entry" -ef "/sys/block/$node" ] || continue
        [ -b "$node" ] && [ ! -L "$node" ] && [ ! -e "$entry/partition" ] || continue
        if [ "$#" -gt 1 ] || [ -e "$entry/device/state" ]; then
            IFS= read -r state 2>/dev/null < "$entry/device/state" && [ "$state" = running ] || continue
        fi
        printf '%s %s\n' "$wwid" "$node"
        return
    done
    return 1
}
for path do resolve_map "$path" || printf 'skip\n'; done
"""


def _lun_text(value: str) -> str:
    return value.strip().lower().removeprefix("scsi-").removeprefix("wwn-").removeprefix("naa.")


_PLACEHOLDER_IDENTIFIERS = frozenset({
    "", "none", "null", "na", "n/a", "n.a.", "unknown", "unavailable", "empty", "default", "unset", "invalid",
    "not available", "not specified", "not present", "not applicable", "not set",
    "to be filled by o.e.m.", "to be filled by o.e.m", "to be filled by oem",
    "default string", "no serial", "no serial number", "system serial number",
    "123456789012",
})


def is_placeholder_lun(value: str) -> bool:
    """Only known sentinels mean absence; an opaque disk ID is still evidence."""
    text = " ".join(_lun_text(value).split())
    return (
        text in _PLACEHOLDER_IDENTIFIERS
        or re.fullmatch(r"[\W_]+|01234567(?:89abcdef)?|(?:0x)?(?:0[0\W_]*|3(?:0{16}|0{32}))", text) is not None
    )


def canonical_lun(value: object) -> str | None:
    """Compare disk identities, never SAS port addresses or shifted neighbors."""
    if not isinstance(value, str) or not value.isascii() or is_placeholder_lun(value):
        return None
    text = _lun_text(value)
    if text.startswith("0x"):
        text = text[2:]
        if not re.fullmatch(r"[0-9a-f]{1,255}", text):
            return None
    if not re.fullmatch(r"[a-z0-9_+.-]{1,255}", text):
        return None
    # scsi_id prepends a type nibble to 64- and 128-bit NAA designators.
    # A leading 3 at any other length belongs to the identifier itself.
    if re.fullmatch(r"3(?:[0-9a-f]{16}|[0-9a-f]{32})", text):
        return text[1:]
    return text


def reported_lun(value: object) -> str | None:
    """Retain opaque inventory identities without admitting them for map lookup."""
    return value.strip() if isinstance(value, str) and not is_placeholder_lun(value) else None


def smartctl_serial(payload: str, *, text: bool = False) -> str | None:
    """The serial number in a smartctl reply, or None."""
    if text:
        match = re.search(r"^\s*Serial [Nn]umber:\s*(.+)$", payload, re.MULTILINE)
        return normalize_text(match.group(1)) if match else None
    try:
        raw = json.loads(payload)
    except (ValueError, RecursionError):
        return None  # The parser reports the same payload as unavailable.
    serial = raw.get("serial_number") if isinstance(raw, dict) else None
    return normalize_text(serial) if isinstance(serial, str) else None


def reply_names_disk(slot: SlotView | None, lun: str | None, serials: list[str | None]) -> bool:
    """Whether a reply proves that it is this disk's. A reply that names another disk was refused before."""
    if slot is None:
        return False
    expected = normalize_text(slot.serial)
    if expected and not is_placeholder_lun(expected) and expected.lower() in {(serial or "").lower() for serial in serials}:
        return True
    return all(value and not is_placeholder_lun(value) for value in (slot.logical_unit_id, lun))


_UNPROVEN = (
    "SMART data not used: this SSH address may reach another node, and the reply has no matching serial number "
    "or LUN ID. Check that each node's own SSH address is in the system setup and answers."
)
UNPROVEN_DISK = SmartSshFailure(_UNPROVEN, kind="unproven_disk", public_message=_UNPROVEN)


def quantastor_lun(row: Mapping[str, object]) -> str | None:
    """Preserve the saved WWN spelling unless the SCSI ID contradicts it."""
    wwn, scsi = row.get("wwn"), row.get("scsiId")
    wwn_id, scsi_id = canonical_lun(wwn), canonical_lun(scsi)
    if isinstance(wwn, str) and wwn_id and (not scsi_id or wwn_id == scsi_id):
        return wwn.strip()
    return scsi.strip() if isinstance(scsi, str) and scsi_id else None


class SmartMapLookup:
    """Resolve the same inventory inputs independently on each HA host."""

    def __init__(self, candidates: list[str], slot: SlotView | None):
        self.paths = [path.removeprefix("/dev/") for path in candidates]
        self.direct = [path for path in self.paths if not path.startswith(_DM_PREFIXES)]
        self.probes = list(dict.fromkeys(
            path for path in self.paths if len(path) <= 280 and _DM_PATH.fullmatch(path)
            and not re.search(r"-part[0-9]+$", path)
        ))[:16]
        raw = slot.raw_status.get("disk_raw") if slot and isinstance(slot.raw_status, dict) else None
        row = raw if isinstance(raw, dict) else {}
        self.lun = canonical_lun(quantastor_lun(row) or (slot.logical_unit_id if slot else None))
        self.command = (shlex.join(["timeout", "4", "/bin/sh", "-c", _RESOLVE, "smart-maps", *self.probes])
                        if self.probes and self.lun else None)

    def resolve(
        self, results: dict[str, SSHCommandResult], failure: Callable[[SSHCommandResult, str], SmartSshFailure],
    ) -> tuple[list[str], SmartSshFailure | None]:
        def unavailable(kind: str, message: str):
            return self.direct, SmartSshFailure(message, kind=kind, public_message=message)

        if not self.command:
            return unavailable("unverified_dm", "Cannot verify a multipath path and logical unit for this disk.")
        result = results.get(self.command)
        if result is not None and (not result.ok or result.local_failure is not None):
            error = failure(result, "/dev/" + self.probes[0])
            if error.kind == "no_output":
                message = "The SSH multipath device lookup failed without output."
                error = SmartSshFailure(message, kind=error.kind, public_message=message, exit_status=error.exit_status)
            return self.direct, error
        replies = result.stdout.splitlines() if result and len(result.stdout) <= 4608 else []
        if len(replies) != len(self.probes) or any(
            line != "skip" and not re.fullmatch(r"[a-zA-Z0-9_+.-]{1,255} sd[a-z]{1,16}", line) for line in replies
        ):
            return unavailable("invalid_map_reply", "The SSH multipath lookup returned an incomplete or invalid response.")
        if all(line == "skip" for line in replies):
            return unavailable("unsupported_dm", "No active physical path through a single multipath map on this node.")
        resolved = {}
        for path, line in zip(self.probes, replies, strict=True):
            wwid, _, device = line.partition(" ")
            if device and canonical_lun(wwid) == self.lun:
                resolved[path] = device
        if not resolved:
            return unavailable("unverified_dm", "The multipath identity on this node does not match the selected disk.")
        paths = [resolved.get(path, path) for path in self.paths if path in resolved or not path.startswith(_DM_PREFIXES)]
        return list(dict.fromkeys(paths)), None


def smart_map_lookup(candidates: list[str], slot: SlotView | None) -> SmartMapLookup | None:
    if any(path.removeprefix("/dev/").startswith(_DM_PREFIXES) for path in candidates):
        return SmartMapLookup(candidates, slot)
    return None
