"""QuantaStor device-mapper paths shared by SSH SMART reads and exact sudo setup."""
import re
import shlex
from collections.abc import Awaitable, Callable

from app.services.ssh_probe import SSHCommandResult

# Common Python / awk ERE, applied before either consumer touches the path.
DM_PATH = (
    r"^(dm-[0-9]+|(dm-name-|mapper/|disk/by-dmuuid/(dm-uuid-)?mpath-|"
    r"disk/by-id/dm-(name-|uuid-mpath-))[a-zA-Z0-9_+.-]+)$"
)
_DM_PREFIXES = ("dm-", "mapper/", "disk/by-dmuuid/", "disk/by-id/dm-")

# Call from /dev. Never infer a map from an alias or from a crypt label.
DM_IDENTITY = r"""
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
"""

# One bounded, unprivileged lookup on the host about to run smartctl. Only
# descend a single CRYPT -> mpath edge. Never follow arbitrary dm stacks.
_RESOLVE = "export LC_ALL=C; cd /dev || exit 1\n" + DM_IDENTITY + r"""
resolve_map() {
    dm_identity "$1" || return 1
    case "$uuid" in
        mpath-?*) printf 'direct\n'; return ;;
        CRYPT-?*) ;;
        *) return 1 ;;
    esac
    set -- /sys/block/"$dm"/slaves/*
    [ "$#" = 1 ] && [ -L "$1" ] || return 1
    slave=${1##*/}
    case "$slave" in dm-[0-9]*) ;; *) return 1 ;; esac
    case "${slave#dm-}" in *[!0-9]*) return 1 ;; esac
    dm_identity "$slave" || return 1
    case "$uuid" in mpath-?*) printf '%s\n' "$dm" ;; *) return 1 ;; esac
}
for path do resolve_map "$path" || printf 'skip\n'; done
"""


async def resolve_smart_maps(
    candidates: list[str], host: str | None, run: Callable[..., Awaitable[SSHCommandResult]],
) -> list[str]:
    """Retain ordinary candidates in order, never fall back to unverified dm paths."""
    paths = [candidate.removeprefix("/dev/") for candidate in candidates]
    maps = dict.fromkeys(path for path in paths if path.startswith(_DM_PREFIXES))
    if not maps:
        return candidates
    probes = [path for path in maps if len(path) <= 280 and re.fullmatch(DM_PATH, path)
              and not re.search(r"-part[0-9]+$", path)][:16]
    resolved: dict[str, str] = {}
    if probes:
        command = shlex.join(["timeout", "4", "/bin/sh", "-c", _RESOLVE, "smart-maps", *probes])
        result = await run(command, host=host, timeout_seconds=5)
        replies = result.stdout.splitlines() if result.ok and len(result.stdout) <= 512 else []
        if len(replies) == len(probes):
            for path, reply in zip(probes, replies, strict=True):
                if reply == "direct":
                    resolved[path] = path
                elif re.fullmatch(r"dm-[0-9]{1,10}", reply):
                    resolved[path] = reply
    return list(dict.fromkeys(resolved.get(path, path) for path in paths if path not in maps or path in resolved))
