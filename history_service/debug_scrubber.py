"""Replaces secrets and disk identifiers in a debug bundle.

Disk identifiers go in two layers. Fields that are known to hold one get an
alias, the same alias for the same value everywhere. Then every other text of
the bundle is searched for the values that those fields held, because a note,
a label or a field that somebody adds later can hold one too.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import string
from collections.abc import Callable, Iterable
from contextlib import closing
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml

# Every field that holds a disk identifier, with the kind that names its alias.
# A value found under several kinds gets the alias of the first one listed.
# tests/test_debug_bundle_identifiers.py fails for a field nobody decided about.
IDENTIFIER_FIELDS = {
    "serial": "serial",
    "serials": "serial",
    "logical_unit_id": "logical_unit_id",
    "gptid": "gptid",
    "sas_address": "sas_address",
    "lunid": "lunid",
    "multipath_lunid": "multipath_lunid",
    "uuid": "uuid",
    "namespace_eui64": "namespace_eui64",
    "namespace_nguid": "namespace_nguid",
    "attached_sas_address": "attached_sas_address",
    "persistent_id": "persistent_id",
    "candidate_id": "candidate_id",
    "disk_identity_key": "disk_identity_key",
    **dict.fromkeys(
        (
            "device_name", "device_names", "smart_device_names", "sg_device",
            "path_device_name", "alternate_path_device", "multipath_device",
            "multipath_primary_path", "multipath_alternate_path", "multipath_active_paths",
            "multipath_passive_paths", "multipath_failed_paths", "multipath_other_paths",
        ),
        "device",
    ),
    "identifiers": "identifier",
    "transport_address": "transport_address",
}
_KIND_ORDER = {kind: order for order, kind in enumerate(dict.fromkeys(IDENTIFIER_FIELDS.values()))}
# Replaced in their own field only: a PCI address names a socket, and the parts of a key are searched for.
_ONLY_IN_ITS_FIELD = {"transport_address", "disk_identity_key"}

README_LINES = (
    "Serial numbers, WWN, LUN and GPT IDs, SAS addresses and multipath names have the same alias in every file,",
    "also inside notes, labels and other text. This can't find:",
    "- a value that no disk field in the selected files holds, such as a serial number in a note about a disk "
    "that the app no longer lists",
    "- short or ordinary values: under 6 letters and digits, plain words, numbers under 8 digits, kernel names "
    "such as sda or da1, and values that are also a system ID or a model name. They are replaced only in disk fields",
    "- a value of 6 or 7 characters, or a number under 12 digits, that touches other letters or digits",
    "- a value that is shortened or encoded, as inside key and certificate files, or a serial number with other "
    "separators than in its disk field",
    "- a WWN that a disk field holds only with the 3 of scsi_id before it, and without scsi- or a path",
    "- a serial number that is only inside a longer name, such as ata-MODEL_SERIAL, unless it is the last part, has "
    "8 or more letters and digits with both among them, and isn't part of a model name",
    "A binary certificate that has a serial number in it as plain text can't be opened after the replacement.",
    "Names and IDs of systems, shelves and bays stay, unless they contain a disk identifier.",
    "An alias is a short hash. Someone who knows a serial number can check whether it is in this bundle.",
    "Look through the bundle before you share it.",
)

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
    r"/|dev/|vmfs/devices/disks/|disk/by-[a-z]+/|(?:gptid|multipath|mapper)/|dm-(?:uuid|name)-|part\d+-|mpath-|enc-|luks-"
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
_FAILED_DISK = "failed_disk:"  # In history_maintenance_state, such a name goes on with the fields of the disk as JSON.
_SEED = 6
_LONGEST_NAME = 512


def _lower(text: str) -> str:
    """Lower case for ASCII only, so that every character keeps its place."""
    return text.lower() if text.isascii() else text.translate(_ASCII_LOWER)


class DebugScrubber:
    SECRET_FIELD_NAMES = {
        "api_key",
        "api_password",
        "refresh_token",
        "password",
        "sudo_password",
        "passphrase",
        "bootstrap_password",
        "bootstrap_sudo_password",
        "public_key",
        "private_key",
        "token_secret",
        "access_key_id",
        "secret_access_key",
    }
    HOST_FIELD_NAMES = {
        "host", "truenas_host", "ssh_host", "tls_server_name", "connect_host", "server_hostname", "hostname", "domain",
        "service_url", "public_url", "public_origin", "endpoint_url",
    }
    USER_FIELD_NAMES = {"api_user", "ssh_user", "bootstrap_user", "service_user", "user", "username", "token_id"}
    # A name that ends in _file or _path is one, too, unless it holds a disk's device.
    PATH_FIELD_NAMES = {
        "key_path",
        "known_hosts_path",
        "tls_ca_bundle_path",
        "config_file",
        "runtime_overrides_file",
        "profile_file",
        "mapping_file",
        "sas_fabric_alias_file",
        "slot_detail_cache_file",
        "log_file",
        "history_db",
        "bundle_path",
        "source_path",
        "private_path",
        "public_path",
        "runtime_private_path",
        "runtime_public_path",
        "root",
        "export_path",
        "mount_parent",
        "share",
        "bucket",
        "key_id",
    }
    KNOWN_SUFFIXES = {".yaml", ".yml", ".json", ".pem", ".crt", ".cer", ".key", ".pub", ".log", ".txt", ".db", ".sqlite3"}
    COMMAND_FIELD_NAMES = {"commands", "ssh_commands"}
    # The only words of a saved command that stay: they tell support what is read, and nothing about the system.
    KNOWN_PROGRAMS = frozenset(
        "blkid camcontrol cat diskinfo dmidecode echo egrep esxcli find geom glabel gmultipath gpart grep ipmitool ledctl ls"
        " lsblk lspci lsscsi mdadm midclt mprutil mpsutil multipath multipathd nvme pciconf perccli64 qs sas2ircu sas3ircu"
        " sesutil sg_inq sg_ses sg_vpd smartctl smp_discover storcli storcli64 sysctl ubntstorage udevadm uname zfs zpool".split()
    )
    HOST_LIST_FIELD_NAMES = {"extra_hosts", "ssh_extra_hosts"}

    def __init__(
        self,
        *,
        scrub_secrets: bool = True,
        scrub_disk_identifiers: bool = True,
    ) -> None:
        self.scrub_secrets = scrub_secrets
        self.scrub_disk_identifiers = scrub_disk_identifiers
        self._host_aliases: dict[str, str] = {}
        self._path_aliases: dict[str, str] = {}
        self._user_aliases: dict[str, str] = {}
        self._device_count = 0
        # Plain spelling -> (order of its kind, spelling as read, kind), and the alias once it is used.
        self._known: dict[str, tuple[int, str, str]] = {}
        self._aliases: dict[str, str] = {}
        self._spellings: dict[str, tuple[str, str]] = {}  # Lower case, without the path -> kind and value as read.
        self._from_names: set[str] = set()  # Serial numbers read from the end of a longer name.
        self._systems: set[str] = set()
        self._models: set[str] = set()
        self._shelves: set[str] = set()
        self._search: dict[str, list[int]] | None = None
        self._keys: dict[str, str] = {}
        self._inside_words: dict[str, bool] = {}
        self._replaced: dict[str, str] = {}
        self._history_values: dict[Path, dict[str, dict[str, set[Any]]]] = {}

    @staticmethod
    def _kind(field: str, parent: str | None, outer: str | None = None) -> str | None:
        """The kind of a field, or that of the field around it, as for the old and new value of an event."""
        if field == "name" and parent == "multipath":
            return "device"
        return IDENTIFIER_FIELDS.get(field) or (None if field == "label" else outer)

    def scrub_payload(self, value: Any) -> Any:
        """Replace the secrets and learn the identifiers. ``sweep`` replaces those once every source was read."""
        if self.scrub_disk_identifiers:
            self._learn_payload(value)
        return self._scrub_secret_fields(value) if self.scrub_secrets else value

    def _scrub_secret_fields(self, value: Any, parent_key: str | None = None) -> Any:
        if isinstance(value, dict):
            scrubbed: dict[str, Any] = {}
            for key, child in value.items():
                key_text = str(key)
                normalized_key = key_text.lower()
                if normalized_key in self.COMMAND_FIELD_NAMES and child:
                    scrubbed[key_text] = [
                        self._hidden_command(command) for command in (child if isinstance(child, list) else [child])
                    ]
                elif normalized_key in self.SECRET_FIELD_NAMES:
                    scrubbed[key_text] = self._secret_placeholder(normalized_key, child)
                elif normalized_key in self.HOST_FIELD_NAMES:
                    scrubbed[key_text] = self.alias_host(child)
                elif normalized_key in self.USER_FIELD_NAMES:
                    scrubbed[key_text] = self.alias_user(child)
                elif normalized_key in self.PATH_FIELD_NAMES or (
                    isinstance(child, str) and normalized_key not in IDENTIFIER_FIELDS
                    and (normalized_key.endswith(("_file", "_path")) or (normalized_key == "path" and "/" in child))
                ):
                    scrubbed[key_text] = self.alias_path(child)
                elif normalized_key == "details_json" and isinstance(child, str):
                    scrubbed[key_text] = self._change_json_text(child, self._scrub_secret_fields)
                else:
                    scrubbed[key_text] = self._scrub_secret_fields(child, normalized_key)
            return scrubbed
        if isinstance(value, list):
            if parent_key in self.HOST_LIST_FIELD_NAMES:
                return [self.alias_host(item) for item in value]
            return [self._scrub_secret_fields(item, parent_key) for item in value]
        return value

    @classmethod
    def _hidden_command(cls, command: Any) -> str:
        words = [word.rsplit("/", 1)[-1] for word in str(command).split() if not word.startswith("-")]
        program = next((word for word in words if word != "sudo"), "")
        return f"REDACTED-COMMAND ({program})" if program in cls.KNOWN_PROGRAMS else "REDACTED-COMMAND"

    def scrub_json_text(self, raw_text: str | bytes, category: str = "details_json") -> Any:
        if not self.scrub_secrets and not self.scrub_disk_identifiers:
            return raw_text
        return self._change_json_text(
            raw_text, lambda value: self.sweep(self._scrub_secret_fields(value) if self.scrub_secrets else value), category,
        )

    def _change_json_text(self, raw_text: str | bytes, change: Callable[[Any], Any], category: str = "details_json") -> Any:
        try:
            decoded = json.loads(raw_text)
        except (ValueError, RecursionError):
            return self._secret_placeholder(category, raw_text)
        return json.dumps(change(decoded), sort_keys=True)

    def alias_host(self, value: Any) -> Any:
        text = str(value or "").strip()
        if not text:
            return value
        if text in self._host_aliases:
            return self._host_aliases[text]
        alias_host = f"redacted-host-{len(self._host_aliases) + 1:02d}.invalid"
        if "://" in text:
            try:
                parsed = urlsplit(text)
                port = f":{parsed.port}" if parsed.port else ""
                alias_value = urlunsplit((parsed.scheme or "https", f"{alias_host}{port}", parsed.path, "", ""))
            except ValueError:  # Not a usable address.
                alias_value = alias_host
        else:
            alias_value = alias_host
        self._host_aliases[text] = alias_value
        return alias_value

    def alias_user(self, value: Any) -> Any:
        text = str(value or "").strip()
        if not text:
            return value
        if text not in self._user_aliases:
            self._user_aliases[text] = f"user-{len(self._user_aliases) + 1:02d}"
        return self._user_aliases[text]

    def alias_path(self, value: Any) -> Any:
        text = str(value or "").strip()
        if not text:
            return value
        if text not in self._path_aliases:
            suffix = Path(text).suffix if Path(text).suffix.lower() in self.KNOWN_SUFFIXES else ""
            self._path_aliases[text] = f"/redacted/path-{len(self._path_aliases) + 1:02d}{suffix}"
        return self._path_aliases[text]

    def alias_identifier(self, kind: str, value: Any) -> Any:
        text = str(value or "").strip()
        if not text:
            return value
        if kind == "device" and ", " in text:  # History joins the paths of a disk.
            return ", ".join(self.alias_identifier(kind, name) for name in text.split(", "))
        key = self._key(kind, text)
        if key not in self._known:
            self._learn(kind, text)
        return self._alias(key)

    def _alias(self, key: str) -> str:
        if key not in self._aliases:
            _, spelling, kind = self._known[key]
            if kind == "device":
                self._device_count += 1
                self._aliases[key] = f"device-{self._device_count:02d}"
            else:
                self._aliases[key] = self._hashed(kind, spelling)
        return self._aliases[key]

    @staticmethod
    def _hashed(category: str, text: str) -> str:
        digest = hashlib.sha256(f"{category}:{text}".encode("utf-8", "surrogatepass")).hexdigest()[:12]
        return f"{category}-{digest}"

    @staticmethod
    def _secret_placeholder(category: str, value: Any) -> Any:
        if value is None or value == "":
            return value
        return f"REDACTED-{category.upper()}"

    # --- What the sources of this bundle hold ---

    def _key(self, kind: str, text: str) -> str:
        """The spelling under which a value is known.

        A serial number is never unwrapped, so two of them always differ. Any other value loses its known
        wrappers. If what is left is known, it is that serial number or ID.
        """
        text = text.strip()
        lowered = _lower(text)
        if kind == "serial" or lowered in self._known or len(text) > _LONGEST_NAME:
            return lowered
        if match := _WRAPPED_SERIAL.fullmatch(text):
            # "…p1" is a partition unless a serial number is written exactly so.
            known = self._known.get(_lower(match["whole"]))
            return _lower(match["whole" if known and known[1] == match["whole"] else "serial"])
        if match := _WRAPPED_ID.fullmatch(text):
            written = _lower(match["id"])
            return written if written in self._known else _GROUP_SEPARATORS.sub("", written)
        name = _PATH_PREFIX.sub("", _PART_OF_NAME.sub(r"\1", lowered), count=1)
        match = _OTHER_HEX.fullmatch(name)
        return match[1] if match else name

    def _learn(self, kind: str, value: Any) -> None:
        text = str(value or "").strip()
        if not text:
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
            self._learn("serial", match[1])
        key = self._key(kind, text)
        # The smallest spelling, so that the alias doesn't depend on the order of reading.
        entry = (_KIND_ORDER.get(kind, len(_KIND_ORDER)), text, kind)
        if key not in self._known or entry < self._known[key]:
            self._known[key] = entry
            self._search = None
        spelling = _lower(text) if kind == "serial" else _PATH_PREFIX.sub("", _lower(text), count=1)
        if spelling not in self._spellings:
            self._spellings[spelling] = kind, text
            self._search = None

    def _learn_payload(self, value: Any, name: str = "", parent: str = "", kind: str | None = None) -> None:
        if isinstance(value, list):
            for item in value:
                self._learn_payload(item, name, parent, kind)
        elif isinstance(value, dict):
            for key, child in value.items():
                field = str(key).lower()
                self._learn_payload(child, field, name, self._kind(field, name, kind))
        elif kind is not None:
            self._learn(kind, value)
        elif name == "details_json":
            self._learn_json_text(value)
        else:
            self._learn_name("system_id" if (parent, name) == ("systems", "id") else name, value)

    def _learn_json_text(self, raw_text: Any) -> None:
        if raw_text in {None, "", "{}"}:
            return
        try:
            self._learn_payload(json.loads(raw_text))
        except (TypeError, ValueError, RecursionError):
            pass  # Replaced as a whole later.

    def _learn_name(self, field: str, value: Any) -> None:
        """Names that an ordinary text may hold, although a disk field holds the same."""
        names = {
            "system_id": self._systems, "default_system_id": self._systems, "model": self._models,
            "enclosure_identifier": self._shelves,
        }.get(field)
        if names is not None and isinstance(value, str):
            name = self._key("identifier", value) if names is self._shelves else _lower(value.strip())
            if name not in names:
                names.add(name)
                self._search = None

    # --- The search for those values in everything else ---

    def _how_to_find(self, plain: str) -> bool | None:
        """None: too ordinary to search for. True: also inside a longer word."""
        _, spelling, kind = self._known[plain]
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
            or (plain in self._from_names and any(plain in model for model in self._models))
        ):
            return None
        if core.isalpha():
            return False if kind != "device" and len(core) >= 8 and spelling.isupper() else None
        if core.isdigit():
            return None if len(core) < 8 else len(core) >= 12
        return len(core) >= 8

    def _searched(self) -> dict[str, list[int]]:
        """The first characters of the values to search for, with the lengths that start so, longest first."""
        if self._search is None:
            how = {plain: self._how_to_find(plain) for plain in self._known}
            self._keys = {spelling: self._key(*read) for spelling, read in self._spellings.items()}
            self._keys.update({plain: plain for plain in self._known})
            self._inside_words = {
                spelling: bool(how[plain]) for spelling, plain in self._keys.items() if how[plain] is not None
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
            for length in search.get(lowered[position:position + _SEED], ()):
                stop = position + length
                value = lowered[position:stop]
                if (inside_words := self._inside_words.get(value)) is not None and (inside_words or not (
                    lowered[max(position - 1, 0):position].isalnum() or lowered[stop:stop + 1].isalnum()
                )):
                    break
            else:
                if position not in grouped:
                    position += 1
                    continue
                stop, value = grouped[position]
            prefix = _PREFIX_BEFORE.search(lowered, max(end, position - 7), position)
            parts += text[end:prefix.start() if prefix else position], self._alias(self._keys[value])
            end = position = stop
        return "".join((*parts, text[end:])) if parts else text

    def sweep(self, value: Any, parent: str | None = None, kind: str | None = None) -> Any:
        """Replace every disk field, and every known identifier in the texts, keys and numbers of ``value``."""
        if not self.scrub_disk_identifiers:
            return value
        if isinstance(value, dict):
            swept: dict[Any, Any] = {}
            for key, child in value.items():
                field = str(key).lower()
                new_key = self.sweep(key)
                while new_key in swept:  # Two spellings of one value: keep both entries.
                    new_key = f"{new_key}-2"
                if field == "details_json" and isinstance(child, str):
                    swept[new_key] = self._change_json_text(child, self.sweep)
                else:
                    swept[new_key] = self.sweep(child, field, self._kind(field, parent, kind))
            return swept
        if isinstance(value, (list, tuple)):
            return [self.sweep(item, parent, kind) for item in value]
        if kind is not None:
            return self.alias_identifier(kind, value)
        if isinstance(value, str):
            return self.sweep_text(value)
        if isinstance(value, bytes):
            return self.sweep_text(value.decode("latin-1")).encode("latin-1")
        if type(value) is int and (text := self.sweep_text(str(value))) != str(value):
            return text
        return value

    def sweep_members(self, members: Iterable[Any]) -> None:
        """The last step before packing: no member keeps a known identifier, whatever wrote it.

        The history databases went through ``scrub_history_file`` already.
        """
        if not self.scrub_disk_identifiers:
            return
        members = list(members)
        taken = {member.archive_path for member in members}
        for member in members:
            # Only these files have a name of the user's own. All others keep the name that the bundle gives them.
            if member.group_key in {"ssh_keys", "tls_trust"}:
                root, folder, name = member.archive_path.split("/", 2)
                root = f"{root}/{folder}/"
                new = path = PurePosixPath(self.sweep(name))
                number = 1
                while str(new) != name and f"{root}{new}" in taken:  # Never the name of another file.
                    number += 1
                    new = path.with_name(f"{path.stem}-{number}{path.suffix}")
                taken.add(f"{root}{new}")
                member.archive_path, member.key = f"{root}{new}", f"{member.group_key}:{new}"
            member.source_path = self.sweep(member.source_path)
            if member.file_path is not None and member.group_key == "history_db":
                continue
            raw = member.content
            if raw is None:
                if member.file_path is None:
                    continue
                raw = member.file_path.read_bytes()
            swept = self._sweep_file(raw, PurePosixPath(member.archive_path).suffix)
            if swept != raw:
                member.content, member.file_path = swept, None
                member.verified_size_bytes = member.verified_sha256 = None

    def sweep_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        """The names and keys of the bundle itself are final here. The rest comes from the settings."""
        swept = dict(manifest)
        if self.scrub_secrets:
            manifest = manifest | {
                name: [{**row, "source_path": self.alias_path(row.get("source_path"))} for row in manifest[name]]
                for name in ("groups", "files")
            }
        for name in {"systems", "default_system_id", "warnings"} & manifest.keys():
            swept[name] = self.sweep(manifest[name])
        for name in ("groups", "files"):
            swept[name] = [{**row, "source_path": self.sweep(row.get("source_path"))} for row in manifest[name]]
        return swept

    def _sweep_file(self, raw: bytes, suffix: str) -> bytes:
        text = raw.decode("utf-8", "surrogateescape")
        # By value: in the text of a file an escape such as \\n can touch the identifier.
        try:
            payload = json.loads(text) if suffix == ".json" else yaml.safe_load(text) if suffix == ".yaml" else None
        except (ValueError, yaml.YAMLError):
            payload = None  # A file that only has the name, in a copied directory.
        if payload is None:
            return self.sweep_text(text).encode("utf-8", "surrogateescape")
        swept = self.sweep(payload)
        if swept == payload:
            return raw
        if suffix == ".json":
            return json.dumps(swept, indent=2, sort_keys=True).encode("utf-8")
        return yaml.safe_dump(swept, sort_keys=False, default_flow_style=False, allow_unicode=False).encode("utf-8")

    # --- History databases ---

    def learn_history(self, paths: Iterable[Path]) -> None:
        """Read every identifier of the databases before the first alias is written."""
        if not self.scrub_disk_identifiers:
            return
        for path in paths:
            with closing(sqlite3.connect(path)) as connection:
                tables = {table: self._read_values(connection, table) for table in _tables(connection)}
                self._history_values[path] = tables
                for columns in tables.values():
                    for column, values in columns.items():
                        kind = IDENTIFIER_FIELDS.get(column)
                        for value in values:
                            if kind is not None:
                                self._learn(kind, value)
                            elif str(value).startswith(_FAILED_DISK):
                                self._learn_json_text(value[len(_FAILED_DISK):])
                            else:
                                self._learn_name(column, value)
                for table in tables:
                    for _, column, *_ in connection.execute(f"PRAGMA table_info({_quoted(table)})").fetchall():
                        if column.endswith("_json"):
                            for (text,) in connection.execute(f"SELECT {_quoted(column)} FROM {_quoted(table)}"):
                                self._learn_json_text(text)
                if "slot_events" in tables:
                    for event_type, old, new in connection.execute(
                        "SELECT DISTINCT event_type, previous_value, current_value FROM slot_events"
                    ):
                        for value in (old, new):
                            self._event_value(event_type, value, self._learn)

    @staticmethod
    def _read_values(connection: sqlite3.Connection, table: str) -> dict[str, set[Any]]:
        """The different values of each column that holds text. JSON and event values are read by row."""
        source = _quoted(table)
        texts: list[str] = []
        odd: dict[str, str] = {}
        for _, column, declared, *_ in connection.execute(f"PRAGMA table_info({source})"):
            if column.endswith("_json") or (table == "slot_events" and column in {"previous_value", "current_value"}):
                continue
            if "TEXT" not in declared.upper():
                odd[column] = f"typeof({_quoted(column)}) IN ('text', 'blob')"
            elif column.endswith(("_at", "_start")):
                odd[column] = f"{_quoted(column)} GLOB '*[^-0-9T:.+Z ]*'"
            else:
                texts.append(column)
        values: dict[str, set[Any]] = {column: set() for column in texts}
        if texts:
            for row in connection.execute(f"SELECT DISTINCT {', '.join(map(_quoted, texts))} FROM {source}"):
                for column, value in zip(texts, row, strict=True):
                    values[column].add(value)
        # Numbers and times are far too many to list. Read only what is neither.
        if odd and connection.execute(
            f"SELECT EXISTS (SELECT 1 FROM {source} WHERE {' OR '.join(odd.values())})"
        ).fetchone()[0]:
            for column, check in odd.items():
                values[column] = {
                    value for (value,) in connection.execute(
                        f"SELECT DISTINCT {_quoted(column)} FROM {source} WHERE {check}"
                    )
                }
        return values

    def _event_value(self, event_type: Any, value: Any, change: Callable[[str, Any], Any]) -> Any:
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
        # The event doesn't say which of its fields this is. A wrapped value is no serial number.
        key = self._key("identifier", value)
        kind = self._known[key][2] if key in self._known else "device" if _KERNEL_NAME.fullmatch(key) else "serial"
        return change("gptid" if kind == "serial" and key != _lower(value.strip()) else kind, value)

    def _history_value(self, column: str, value: Any) -> Any:
        if value in {None, ""}:
            return value
        if isinstance(value, bytes):
            return self.sweep(value)
        if (kind := IDENTIFIER_FIELDS.get(column)) is not None:
            return self.alias_identifier(kind, value)
        if column == "persistent_id_label":
            return self._hashed("persistent_id", str(value).strip())
        if str(value).startswith(_FAILED_DISK):
            return _FAILED_DISK + self.scrub_json_text(value[len(_FAILED_DISK):], "failed_disk")
        return self.sweep(value)

    def _scrub_event(self, event_type: Any, value: Any) -> Any:
        return self.sweep(self._event_value(event_type, value, self.alias_identifier))

    def scrub_history_file(self, source: Path, target: Path) -> Path:
        if source not in self._history_values:
            self.learn_history([source])
        tables = self._history_values.pop(source, {})
        shutil.copyfile(source, target)
        with closing(sqlite3.connect(target)) as connection:
            connection.execute("PRAGMA secure_delete=ON")
            # A trigger clears a bay's SMART notes when its disk changes. Here no disk changes.
            connection.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
            connection.create_function("scrub_event", 2, self._scrub_event)
            for table in _tables(connection):
                self._scrub_table(connection, table, tables.get(table, {}))
            connection.commit()
            connection.execute("VACUUM")
        return target

    def _scrub_table(self, connection: sqlite3.Connection, table: str, columns: dict[str, set[Any]]) -> None:
        changes = []
        info = connection.execute(f"PRAGMA table_info({_quoted(table)})").fetchall()
        for index, column, _, _, _, primary_key in info:
            name, function = _quoted(column), f"scrub_{index}"
            if column.endswith("_json") and (self.scrub_disk_identifiers or column == "details_json"):
                connection.create_function(function, 1, partial(self._scrub_json_cell, column))
            elif self.scrub_disk_identifiers and table == "slot_events" and column in {"previous_value", "current_value"}:
                changes.append(f"{name} = scrub_event(event_type, {name})")
                continue
            elif changed := self._changed_values(column, columns.get(column, ()), unique=bool(primary_key)):
                connection.create_function(function, 1, partial(_changed_value, changed))
            else:
                continue
            changes.append(f"{name} = {function}({name})")
        if changes:
            connection.execute(f"UPDATE {_quoted(table)} SET {', '.join(changes)}")

    def _changed_values(self, column: str, values: Iterable[Any], *, unique: bool) -> dict[Any, Any]:
        changed: dict[Any, Any] = {}
        taken: dict[Any, Any] = {}
        for value in sorted(values, key=repr):
            new = self._history_value(column, value)
            while unique and taken.setdefault(new, value) != value:
                new = f"{new}-2"  # Two spellings of one value: keep both rows.
            if new != value:
                changed[value] = new
        return changed

    def _scrub_json_cell(self, column: str, value: Any) -> Any:
        return self.scrub_json_text(value, column) if value and isinstance(value, (str, bytes)) else value


def _changed_value(changed: dict[Any, Any], value: Any) -> Any:
    return changed.get(value, value)


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(connection: sqlite3.Connection) -> list[str]:
    return [name for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name"
    )]
