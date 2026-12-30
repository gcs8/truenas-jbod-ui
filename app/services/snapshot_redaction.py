from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from functools import lru_cache
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

from app.models.domain import InventorySnapshot, SlotView
import app.services.profile_registry as profile_registry
from app.services.identifier_search import _KERNEL_NAME, _PLACEHOLDERS, IdentifierSearch, _lower


# Locate whole address candidates; ip_address validates them before masking.
# IPv6 comes first so an embedded IPv4 tail is not masked independently.
IPV4_ADDRESS_BODY = r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}"
IP_ADDRESS_PATTERN = re.compile(
    r"(?<![\w.:%-])"
    r"(?P<ip>(?:[A-Za-z_][A-Za-z_-]*:)?"
    r"(?:[0-9A-Fa-f]*:[0-9A-Fa-f:.]+(?!:)(?:%[A-Za-z0-9_.~-]+)?"
    rf"|{IPV4_ADDRESS_BODY}\.*))"
    r"(?![\w.%-])"
)
IPV4_RANGE_PATTERN = re.compile(
    rf"(?<![\w.:%-])(?P<start>{IPV4_ADDRESS_BODY})-(?P<end>{IPV4_ADDRESS_BODY})(?P<suffix>\.*)(?![\w.%-])"
)
ZERO_HEX_SENTINEL_PATTERN = re.compile(r"(?:0[xX])?0+")
ZERO_DELIMITED_SENTINEL_PATTERN = re.compile(r"0+(?P<separator>[:-])0+(?:(?P=separator)0+)*")
ADDRESS_PREFIX_LABEL_PATTERN = re.compile(r"[A-Za-z_][A-Za-z_-]*")
ADDRESS_NON_HEX_PATTERN = re.compile(r"[^a-fA-F]")
ADDRESS_IPV4_REMAINDER_PATTERN = re.compile(rf"{IPV4_ADDRESS_BODY}\.*")
ADDRESS_TRAILING_COLON_FOLLOW_PATTERN = re.compile(r"\s+[A-Za-z0-9]")
# Trailing DNS labels appended to a hostname token, so a redacted host swallows
# its own domain suffix instead of leaving it behind.
FQDN_CONTINUATION_PATTERN = r"(?:\.[A-Za-z0-9-]+)*"
_ModelDumpCache = dict[int, tuple[Any, dict[str, Any]]]
_CompiledTokenRule = tuple[str, str, bool, bool, bool, Callable[[re.Match[str]], str]]
# Which field holds what, by the end of its name. Raw rows say serialNumber, bmc_serial or "Serial Number".
FIELD_KINDS = (
    ("serial", re.compile(r"serial(?:s|hint|num|number|no)?$")),
    ("partial_id", re.compile(
        r"(?:gptid|logicalunitid|(?<!serial)lunid|sasaddress|transportaddress|wwn|wwid|eui64|guid|uuid|scsiid|naa|vpd83id"
        r"|(?:enclosure|target)identifier)(?:hint)?$")),
    ("host", re.compile(r"(?:hosts?|hostname|hostaddress|hostsbysystemid)$")),
    ("system", re.compile(
        r"(?:systemids?|systemlabel|clusterid|clusternodeids|clusternodelabels|peerlabels|selectedviewid|selectedviewlabel"
        r"|masterlabel|presentedbylabel|poolownerlabel|fenceownerlabel|pooldevicenodelabel|visibleonlabels)$")),
)
# These decide how the page is drawn. A name in them is that of a layout, never of a system or disk.
LAYOUT_FIELDS = {
    "template_id", "face_style", "face_variant", "latch_edge", "bay_size", "platform",
    "selected_system_platform",
}
# The profile of an unknown shelf is named after the shelf and shows its system, so only these IDs stay.
BUILT_IN_PROFILES = {value for name, value in vars(profile_registry).items() if name.endswith("_PROFILE_ID")}
# In a device name every known serial number counts, also a short one or a word.
DEVICE_NAME = re.compile(
    r"(?:diskid/disk-|(?:ata|scsi|nvme|usb)-|t10\.|mpath-|(?:multipath|mapper)/|\{\$?serial(?:_lunid)?\}\$?)[^\s,;()'\"|]+", re.IGNORECASE)
DEVICE_NAME_FIELDS = {"serial_lunid", "Inquiry Data"}
SHORTEST_SERIAL = 5
SEARCHED_FIELDS = (
    "slot_label", "device_name", "serial", "model", "gptid", "logical_unit_id", "pool_name", "vdev_name", "vdev_class",
    "sas_address", "enclosure_name", "enclosure_label", "notes",
)
_DISK_EVENTS = {"slot_identity_changed", "slot_multipath_changed"}


def _item_path(owner: dict[Any, Any], key: Any, path: tuple[Any, ...]) -> tuple[Any, ...]:
    """The path of an entry. A row of {"label": "Serial Number", "value": ...} counts as a field of that name."""
    label = owner.get("label") if key == "value" else None
    return path + (label if isinstance(label, str) else key,)


def warning_without_names(slot: SlotView) -> str:
    """The assignment warning for a redacted copy: which kind it is, and no value of any disk."""
    said = ("This bay is shown as empty, but has a saved assignment." if slot.non_identify_state == "empty" else
            "This bay reads another disk than the one assigned." if slot.raw_status.get("assignment_readings") else
            "The saved assignment doesn't match what this page shows, or couldn't be checked.")
    return f"Bay {slot.slot_label}: {said}"


class SnapshotRedactor(IdentifierSearch):
    def __init__(
        self,
        snapshot: InventorySnapshot,
        history_cache: dict[str, dict[str, Any]],
        smart_summary_cache: dict[str, dict[str, Any]],
        extra_payloads: list[Any] | None = None,
        extra_snapshots: list[InventorySnapshot] | None = None,
        configured_hostnames: list[str] | None = None,
        _precomputed_snapshot_dumps: _ModelDumpCache | None = None,
    ) -> None:
        super().__init__()
        self._serials_by_start: dict[str, dict[int, set[str]]] | None = None
        self._precomputed_snapshot_dumps: _ModelDumpCache = _precomputed_snapshot_dumps or {}
        self._token_replacements: list[tuple[str, str]] = []
        self._token_pattern_cache: dict[tuple[str, bool, bool], re.Pattern[str]] = {}
        self._compiled_token_prefilter: re.Pattern[str] | None = None
        self._compiled_token_rules: list[_CompiledTokenRule] = []
        self._compiled_has_configured = False
        self._compiled_token_ready = False
        self._compiled_token_count = -1
        self._non_system_dotted_tokens: set[str] = set()
        alias_snapshots = [snapshot, *(extra_snapshots or [])]
        self._assignment_warnings = {
            text: warning_without_names(slot) for source in alias_snapshots for slot in source.slots
            if (text := slot.raw_status.get("assignment_warning"))}
        self.configured_hostname_values = list(dict.fromkeys(configured_hostnames or []))
        self.configured_hostname_keys = {hostname.casefold() for hostname in self.configured_hostname_values}
        self.raw_identifier_reservations = {
            value.casefold()
            for value in (
                *self.configured_hostname_values,
                *self._configured_hostname_short_forms(self.configured_hostname_values),
            )
        }
        snapshot_payloads = [self._dump_snapshot(candidate) for candidate in alias_snapshots]
        payloads = [
            *snapshot_payloads,
            history_cache,
            smart_summary_cache,
            *(extra_payloads or []),
        ]
        names = [found for payload in payloads for found in self._learn_payload(payload)]
        self.raw_identifier_reservations.update(text.casefold() for _, text, _ in names)
        self.system_aliases = self._build_system_aliases(
            alias_snapshots,
            self.raw_identifier_reservations,
        )
        self.enclosure_aliases = self._build_enclosure_aliases(
            alias_snapshots,
            self.raw_identifier_reservations,
        )
        self._add_configured_hostname_aliases(snapshot)
        for bucket, text, value in names:
            aliases, prefix = (self.system_aliases, "host") if bucket == "system" else (self.enclosure_aliases, "enc")
            self._alias_for_identifier(text, aliases, prefix, value)
        distinct_serials = {re.sub(r"\s+", "", text).upper() for _, text, kind in self._known.values() if kind == "serial"}
        self.serial_suffix_counts = Counter(value[-4:] for value in distinct_serials)
        self.token_replacements = self._build_token_replacements()

    def _dump_snapshot(self, snapshot: InventorySnapshot) -> dict[str, Any]:
        entry = self._precomputed_snapshot_dumps.get(id(snapshot))
        if entry is not None and entry[0] is snapshot:
            return entry[1]
        return snapshot.model_dump(mode="json")

    @property
    def token_replacements(self) -> list[tuple[str, str]]:
        return self._token_replacements

    @token_replacements.setter
    def token_replacements(self, value: list[tuple[str, str]]) -> None:
        self._token_replacements = list(value)
        self._invalidate_compiled_token_matcher()

    def _invalidate_compiled_token_matcher(self) -> None:
        self._compiled_token_prefilter = None
        self._compiled_token_rules = []
        self._compiled_has_configured = False
        self._compiled_token_ready = False
        self._compiled_token_count = -1
        self._non_system_dotted_tokens = set()

    def redact_snapshot(self, snapshot: InventorySnapshot) -> InventorySnapshot:
        redacted = self.redact_object(self._dump_snapshot(snapshot))
        return InventorySnapshot.model_validate(redacted)

    def redact_history_cache(self, history_cache: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        # The exporter builds the outer keys again from the masked entries.
        return {key: self.redact_object(entry, (key,)) for key, entry in history_cache.items()}

    def redact_smart_summary_cache(self, smart_summary_cache: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return self.redact_object(smart_summary_cache)

    def redact_object(self, value: Any, path: tuple[Any, ...] = ()) -> Any:
        if isinstance(value, dict):
            if (event_type := value.get("event_type")) in _DISK_EVENTS:
                value = value | {
                    name: self._event_value(event_type, value.get(name), self._mask_event_part)
                    for name in ("previous_value", "current_value") if name in value
                }
            redacted: dict[Any, Any] = {}
            for key, item in value.items():
                new_key = key
                if isinstance(key, str):
                    new_key = self._redact_string(key, ("system_id",)) if self._is_system_map(path) else self.sweep_text(key)
                while new_key in redacted:  # Two identifiers with one mask: keep both entries.
                    new_key = f"{new_key}-2"
                redacted[new_key] = item if self._draws_the_page(key, item, path) else self.redact_object(item, _item_path(value, key, path))
            if redacted.get("search_text"):
                redacted["search_text"] = self._search_text(redacted)
            return redacted
        if isinstance(value, list):
            return [self.redact_object(item, path + (index,)) for index, item in enumerate(value)]
        if isinstance(value, str):
            if path and path[-1] == "details_json":
                return self._redact_details_json(value, path)
            return self._redact_string(value, path)
        return value

    @staticmethod
    def _draws_the_page(key: Any, item: Any, path: tuple[Any, ...]) -> bool:
        return key in LAYOUT_FIELDS or (
            isinstance(item, str) and item in BUILT_IN_PROFILES
            and (key == "profile_id" or (key == "id" and path[-1:] == ("selected_profile",))))

    def _sweep_device_names(self, text: str, field: Any) -> str:
        if self._serials_by_start is None:
            self._serials_by_start = {}
            for plain, (_, _, kind) in self._known.items():
                if kind == "serial" and len(plain) >= SHORTEST_SERIAL and plain not in _PLACEHOLDERS and plain not in self._models:
                    self._serials_by_start.setdefault(plain[:SHORTEST_SERIAL], {}).setdefault(len(plain), set()).add(plain)

        def sweep(match: re.Match[str]) -> str:
            name, lowered, parts, end, position = match[0], _lower(match[0]), [], 0, 0
            while position <= len(name) - SHORTEST_SERIAL:
                by_length = self._serials_by_start.get(lowered[position:position + SHORTEST_SERIAL], {})
                found = [lowered[position:position + length] for length, serials in by_length.items()
                         if lowered[position:position + length] in serials]
                if found:
                    plain = max(found, key=len)
                    parts += name[end:position], self._alias(plain)
                    end = position = position + len(plain)
                else:
                    position += 1
            return "".join((*parts, name[end:]))

        return re.sub(r"(?s).+", sweep, text) if field in DEVICE_NAME_FIELDS else DEVICE_NAME.sub(sweep, text)

    def _how_to_find(self, plain: str) -> bool | None:
        # A serial number of letters only may be a word, such as DEGRADED. Then only disk fields hide it.
        return None if plain.isalpha() else super()._how_to_find(plain)

    def _alias(self, key: str) -> str:
        if key not in self._aliases:
            _, text, kind = self._known[key]
            start = text.lower().find(key)
            bare = text[start:start + len(key)] if start >= 0 else key
            self._aliases[key] = self._mask_serial(text) if kind == "serial" else self._mask_partial_identifier(bare)
        return self._aliases[key]

    def _mask_field(self, bucket: str, value: str) -> str:
        *_, kind = self._known.get(self._key("gptid", value), (bucket,))
        return self._mask_serial(value) if "serial" in (bucket, kind) else self._mask_partial_identifier(value)

    def _mask_event_part(self, kind: str, value: str) -> str:
        return value if kind == "device" else self._redact_string(value, ("serial" if kind == "serial" else "gptid",))

    @staticmethod
    def _search_text(slot: dict[str, Any]) -> str:
        """What the page searches in, from the masked fields, so that a visible ending still finds the bay."""
        multipath, raw = slot.get("multipath") or {}, slot.get("raw_status") or {}
        texts = [slot.get(name) for name in SEARCHED_FIELDS]
        texts += raw.get("sas_device_type"), raw.get("transport_address"), multipath.get("device_name")
        for member in multipath.get("members") or []:
            texts += member.get("device_name"), member.get("state"), member.get("controller_label")
        return " ".join(text for text in texts if isinstance(text, str) and text).lower()

    def _redact_details_json(self, value: str, path: tuple[Any, ...]) -> str:
        # SlotEvent producers JSON-encode changes; the browser decodes them.
        # Mask decoded text so JSON escapes cannot change address boundaries.
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return self._redact_string(value, path)

        def redact_text(item: Any, around: tuple[str, ...] = ()) -> Any:
            # This field previously received general text replacement, including
            # keys, not path-based serial masking or identifier alias minting.
            # Keep that policy except for the old and new value of a changed
            # field, and do not parse arbitrary nested string values.
            if isinstance(item, dict):
                return {self._redact_string(key, ()): redact_text(child, (*around, key)) for key, child in item.items()}
            if isinstance(item, list):
                return [redact_text(child) for child in item]
            if isinstance(item, str):
                return self._redact_string(item, around if around[-1:] in {("previous",), ("current",)} else ())
            return item

        redacted = redact_text(parsed)
        return value if redacted == parsed else json.dumps(redacted)

    def _strings_in(self, value: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], str]]:
        if isinstance(value, str):
            yield path, value
        elif isinstance(value, list):
            for index, item in enumerate(value):
                yield from self._strings_in(item, path + (index,))
        elif isinstance(value, dict):
            if self._is_system_map(path):
                yield from ((("system_id",), key) for key in value)
            for key, item in value.items():
                if self._draws_the_page(key, item, path):
                    continue
                if key == "details_json" and isinstance(item, str):
                    try:
                        yield from self._strings_in(json.loads(item), path + (key,))
                    except json.JSONDecodeError:
                        pass
                yield from self._strings_in(item, _item_path(value, key, path))
            if value.get("event_type") in _DISK_EVENTS:
                found: list[tuple[str, str]] = []
                for name in ("previous_value", "current_value"):
                    self._event_value(value["event_type"], value.get(name), lambda *part: found.append(part) or part[1], learning=True)
                yield from (((kind,), text) for kind, text in found)

    def _learn_payload(self, payload: Any) -> Iterator[tuple[str, str, str]]:
        """Learn the disks of a payload, and give the names of its systems and shelves."""
        for path, value in self._strings_in(payload):
            text = value.strip()
            if not text or self._is_zero_identifier_sentinel(text):
                continue
            if path == ("event",):
                self._learn("event", text)
                continue
            bucket, field = self._bucket(path, text), path[-1] if path else None
            if bucket in {"system", "enclosure"}:
                yield bucket, text, value
            elif bucket is not None:
                self._learn("serial" if bucket == "serial" else "gptid", text)
            elif field == "disk_identity_key":
                self._learn("disk_identity_key", text)
            else:
                self._learn_name(str(field), text)
                self._learn_from_text(f"{{serial_lunid}}{text}" if field == "serial_lunid" else text)
                if field == "serial_lunid" and "_" in text:  # Also with a short serial number.
                    for kind, part in zip(("serial", "gptid"), text.rsplit("_", 1), strict=True):
                        self._learn(kind, part.strip())

    @staticmethod
    def _is_system_map(path: tuple[Any, ...]) -> bool:
        return bool(path) and str(path[-1]).endswith("_by_system_id")

    def _bucket(self, path: tuple[Any, ...], text: str) -> str | None:
        bucket = self._classify_path(path[-3:])
        if bucket == "host":
            return None if text == "localhost" or IP_ADDRESS_PATTERN.search(text) else "system"
        return bucket

    @staticmethod
    @lru_cache(maxsize=65536)
    def _classify_path(path: tuple[Any, ...]) -> str | None:
        if not path:
            return None
        leaf = str(path[-1]).lower()
        parent = str(path[-2]).lower() if len(path) >= 2 else ""
        grandparent = str(path[-3]).lower() if len(path) >= 3 else ""

        # An entry of a list, a change in an event and a node's own entry are named by what is around them.
        inner = isinstance(path[-1], int) or leaf in {"previous", "current"} or parent.endswith("hosts_by_system_id")
        name = re.sub(r"[^a-z0-9]", "", parent if inner else leaf)
        for bucket, pattern in FIELD_KINDS:
            if pattern.search(name):
                return bucket
        if (
            leaf
            in {
                "selected_enclosure_id",
                "selected_enclosure_label",
                "selected_enclosure_name",
                "enclosure_id",
                "enclosure_key",
                "enclosure_label",
                "enclosure_name",
                "backing_enclosure_id",
                "backing_enclosure_label",
                "snapshot_enclosure_id",
            }
            or parent == "enclosure_ids"
        ):
            return "enclosure"
        if parent == "systems" and leaf in {"id", "label"}:
            return "system"
        if parent == "enclosures" and leaf in {"id", "label", "raw_label", "alias", "name"}:
            return "enclosure"
        if grandparent == "systems" and leaf in {"id", "label"}:
            return "system"
        if grandparent == "enclosures" and leaf in {"id", "label", "raw_label", "alias", "name"}:
            return "enclosure"
        return None

    @classmethod
    def _build_system_aliases(
        cls,
        snapshots: list[InventorySnapshot],
        reserved_alias_values: set[str],
    ) -> dict[str, str]:
        groups: list[list[str]] = []
        for snapshot in snapshots:
            for system in snapshot.systems:
                groups.append([system.id, system.label])
            if snapshot.selected_system_id or snapshot.selected_system_label:
                groups.append([snapshot.selected_system_id or "", snapshot.selected_system_label or ""])
            nodes = [snapshot.platform_context.get(name) for name in ("cluster_node_ids", "cluster_node_labels")]
            if all(isinstance(names, list) for names in nodes):
                groups.extend([str(node_id), str(label)] for node_id, label in zip(*nodes, strict=False))
        return cls._build_group_aliases(groups, "host", reserved_alias_values)

    @classmethod
    def _build_enclosure_aliases(
        cls,
        snapshots: list[InventorySnapshot],
        reserved_alias_values: set[str],
    ) -> dict[str, str]:
        groups: list[list[str]] = []
        for snapshot in snapshots:
            for enclosure in snapshot.enclosures:
                groups.append(
                    [
                        enclosure.id,
                        enclosure.label,
                        enclosure.raw_label or "",
                        enclosure.alias or "",
                        enclosure.name or "",
                    ]
                )
            if snapshot.selected_enclosure_id or snapshot.selected_enclosure_label or snapshot.selected_enclosure_name:
                groups.append(
                    [
                        snapshot.selected_enclosure_id or "",
                        snapshot.selected_enclosure_label or "",
                        snapshot.selected_enclosure_name or "",
                    ]
                )
            for slot in snapshot.slots:
                groups.append([slot.enclosure_id or "", slot.enclosure_label or "", slot.enclosure_name or ""])
        return cls._build_group_aliases(groups, "enc", reserved_alias_values)

    @classmethod
    def _collect_configured_hostnames(cls, source_config: dict[str, Any] | None) -> list[str]:
        if not source_config:
            return []
        truenas = source_config.get("truenas") or {}
        ssh = source_config.get("ssh") or {}
        bmc = source_config.get("bmc") or {}
        raw_values = [
            truenas.get("host"),
            truenas.get("tls_server_name"),
            ssh.get("host"),
            *(ssh.get("extra_hosts") or []),
            *((node or {}).get("host") for node in (ssh.get("ha_nodes") or [])),
            bmc.get("host"),
        ]
        hostnames: list[str] = []
        seen: set[str] = set()
        for raw_value in raw_values:
            hostname = cls._hostname_from_config_value(raw_value)
            if not hostname or cls._is_zero_identifier_sentinel(hostname):
                continue
            try:
                ip_address(hostname)
            except ValueError:
                pass
            else:
                continue
            folded = hostname.casefold()
            if folded in seen:
                continue
            seen.add(folded)
            hostnames.append(hostname)
        return hostnames

    @staticmethod
    def _hostname_from_config_value(value: Any) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        candidate = value.strip()
        try:
            parsed = urlsplit(candidate if "://" in candidate else f"//{candidate}")
            hostname = parsed.hostname
            return hostname.rstrip(".") if hostname else None
        except ValueError:
            return None

    def _add_configured_hostname_aliases(self, snapshot: InventorySnapshot) -> None:
        selected_alias = next(
            (
                self.system_aliases[token]
                for token in (snapshot.selected_system_id, snapshot.selected_system_label)
                if token and token in self.system_aliases
            ),
            None,
        )
        if selected_alias is None:
            selected_alias = next(
                iter(self.system_aliases.values()),
                self._next_identifier_alias(self.system_aliases, "host"),
            )
        for hostname in self.configured_hostname_values:
            self.system_aliases[hostname] = selected_alias
        # A host configured by FQDN is still written as its bare first label in
        # collector warnings and raw fields (and the reverse), so register both
        # forms against the same alias. The matching rule below then folds any
        # domain suffix into whichever form it started from.
        for short_form in self._configured_hostname_short_forms(self.configured_hostname_values):
            self.system_aliases.setdefault(short_form, selected_alias)
            if short_form not in self.configured_hostname_values:
                self.configured_hostname_values.append(short_form)
            self.configured_hostname_keys.add(short_form.casefold())

    @staticmethod
    def _configured_hostname_short_forms(hostnames: list[str]) -> list[str]:
        short_forms: list[str] = []
        seen: set[str] = set()
        for hostname in hostnames:
            short_form = hostname.split(".", 1)[0].strip()
            if not short_form or short_form == hostname:
                continue
            folded = short_form.casefold()
            if folded in seen:
                continue
            seen.add(folded)
            short_forms.append(short_form)
        return short_forms

    @staticmethod
    def _build_group_aliases(
        groups: list[list[str]],
        prefix: str,
        reserved_alias_values: set[str],
    ) -> dict[str, str]:
        aliases: dict[str, str] = {}
        alias_index = 0
        for group in groups:
            tokens = [token.strip() for token in group if token and token.strip()]
            if not tokens:
                continue
            existing_alias = next((aliases[token] for token in tokens if token in aliases), None)
            if existing_alias is None:
                while True:
                    alias_index += 1
                    existing_alias = f"{prefix}-{alias_index:02d}"
                    if existing_alias.casefold() not in reserved_alias_values:
                        break
            for token in tokens:
                aliases[token] = existing_alias
        return aliases

    def _build_token_replacements(self) -> list[tuple[str, str]]:
        replacements: dict[str, str] = {}
        for value, alias in (*self.system_aliases.items(), *self.enclosure_aliases.items()):
            replacements[value] = alias
            if self._key("gptid", value) not in self._known:  # Disks go first, so a name with a serial number in it is masked by now.
                replacements[self.sweep_text(value)] = alias
        return sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True)

    @staticmethod
    def _build_trie_pattern(tokens: Iterable[str]) -> str:
        """Build a prefix-compressed regex alternation iteratively for prefiltering."""
        root: list[Any] = [{}, False]  # [children, is_terminal]
        for token in tokens:
            if not token:
                continue
            node = root
            for ch in token:
                node = node[0].setdefault(ch, [{}, False])
            node[1] = True

        results: dict[int, str] = {}
        stack: list[tuple[list[Any], bool]] = [(root, False)]
        while stack:
            node, visited = stack.pop()
            children: dict[str, list[Any]] = node[0]
            if not visited:
                stack.append((node, True))
                stack.extend((child, False) for child in children.values())
                continue

            branches: list[str] = []
            single_chars: list[str] = []
            for ch, child in children.items():
                child_pat = results.pop(id(child))  # Only the parent needs this suffix.
                escaped = re.escape(ch)
                if not child_pat:
                    single_chars.append(escaped)
                else:
                    branches.append(escaped + child_pat)
            if single_chars:
                branches.append(single_chars[0] if len(single_chars) == 1 else f"[{''.join(single_chars)}]")

            children_pat = "" if not branches else (branches[0] if len(branches) == 1 else f"(?:{'|'.join(branches)})")
            if node[1] and children_pat:
                is_atom = len(branches) == 1 and (
                    (len(single_chars) == 1 and branches[0] == single_chars[0])
                    or (len(single_chars) > 1 and branches[0].startswith("[") and branches[0].endswith("]"))
                )
                pattern = f"{children_pat}?" if is_atom else f"(?:{children_pat})?"
            else:
                pattern = children_pat
            results[id(node)] = pattern
        return results[id(root)]

    def _get_token_pattern(
        self,
        original: str,
        is_configured: bool,
        is_dotted_system: bool,
    ) -> re.Pattern[str]:
        cache_key = (original, is_configured, is_dotted_system)
        pattern = self._token_pattern_cache.get(cache_key)
        if pattern is None:
            if is_configured:
                # Swallow any domain suffix so a short configured host also
                # covers its FQDN. `-`/`_` continuations stay excluded because
                # `nas01-mgmt` is a different host.
                pattern = re.compile(
                    rf"(?<![A-Za-z0-9_.-]){re.escape(original)}{FQDN_CONTINUATION_PATTERN}(?![A-Za-z0-9_-])",
                    re.IGNORECASE,
                )
            else:
                continuation = FQDN_CONTINUATION_PATTERN if is_dotted_system else ""
                pattern = re.compile(
                    rf"(?<![A-Za-z0-9]){re.escape(original)}{continuation}(?![A-Za-z0-9])"
                )
            self._token_pattern_cache[cache_key] = pattern
        return pattern

    def _get_compiled_token_plan(
        self,
    ) -> tuple[re.Pattern[str] | None, list[_CompiledTokenRule], bool]:
        if self._compiled_token_ready and self._compiled_token_count == len(self._token_replacements):
            return (
                self._compiled_token_prefilter,
                self._compiled_token_rules,
                self._compiled_has_configured,
            )

        configured_tokens: list[str] = []
        cs_tokens: list[str] = []
        rules: list[_CompiledTokenRule] = []
        non_system_dotted: set[str] = set()

        for original, replacement in self._token_replacements:
            is_configured = original.casefold() in self.configured_hostname_keys
            if is_configured:
                configured_tokens.append(original)
                rules.append(
                    (original, original.lower(), original.isascii(), True, False, lambda _m, r=replacement: r)
                )
            elif original:
                is_dotted_system = "." in original and original in self.system_aliases
                if "." in original and not is_dotted_system:
                    non_system_dotted.add(original)
                cs_tokens.append(original)
                rules.append(
                    (original, "", True, False, is_dotted_system, lambda _m, r=replacement: r)
                )

        # The prefilter is optional; bound its construction, never the redaction rules.
        within_budget = (
            len(self._token_replacements) <= 2048
            and all(len(token) <= 256 for token, _ in self._token_replacements)
            and sum(len(token) for token, _ in self._token_replacements) <= 32_768
        )
        branches: list[str] = []
        try:
            if within_budget and configured_tokens:
                ascii_hosts = [h.lower() for h in configured_tokens if h and h.isascii()]
                host_parts = [re.escape(h) for h in configured_tokens if not h or not h.isascii()]
                if ascii_hosts:
                    host_parts.append(self._build_trie_pattern(ascii_hosts))
                host_body = host_parts[0] if len(host_parts) == 1 else f"(?:{'|'.join(host_parts)})"
                branches.append(rf"(?<![A-Za-z0-9_.-])(?i:{host_body})(?![A-Za-z0-9_-])")
            if within_budget and cs_tokens:
                branches.append(rf"(?<![A-Za-z0-9])(?:{self._build_trie_pattern(cs_tokens)})(?![A-Za-z0-9])")
            self._compiled_token_prefilter = re.compile("|".join(branches)) if branches else None
        except (RecursionError, re.error):
            self._compiled_token_prefilter = None
        self._compiled_token_rules = rules
        self._compiled_has_configured = bool(configured_tokens)
        self._compiled_token_ready = True
        self._compiled_token_count = len(self._token_replacements)
        self._non_system_dotted_tokens = non_system_dotted
        return (
            self._compiled_token_prefilter,
            self._compiled_token_rules,
            self._compiled_has_configured,
        )

    def _redact_string(self, value: str, path: tuple[Any, ...]) -> str:
        normalized = value.strip()
        if not normalized:
            return value
        if value in self._assignment_warnings:
            return self._redact_string(self._assignment_warnings[value], ())
        if path[-2:] == ("saved_assignment", "device_name") and not _KERNEL_NAME.fullmatch(_lower(normalized).removeprefix("/dev/")):
            return self._mask_field("gptid", normalized)  # Masked here only, never searched for in the rest of the copy.

        bucket = self._bucket(path, normalized)
        if bucket == "system":
            return self._alias_for_identifier(normalized, self.system_aliases, "host", value)
        if bucket == "enclosure":
            return self._alias_for_identifier(normalized, self.enclosure_aliases, "enc", value)
        if bucket is not None:
            return value if self._is_zero_identifier_sentinel(normalized) else self._mask_field(bucket, normalized)
        if path and path[-1] == "disk_identity_key" and normalized.count("|") == 2:
            parts = zip(normalized.split("|"), ("serial", "", "gptid"), strict=True)
            return "|".join(self._redact_string(part, (kind,)) for part, kind in parts).lower()

        # Whole IDs first: a short serial number must not break one of them apart.
        redacted = self._sweep_device_names(self.sweep_text(value), path[-1] if path else None)
        prefilter, token_rules, has_configured = self._get_compiled_token_plan()
        if prefilter is None or prefilter.search(redacted) is not None:
            redacted_lower = redacted.lower() if (has_configured and redacted.isascii()) else ""
            for original, token_lower, is_ascii, is_configured, is_dotted_system, replacer in token_rules:
                if is_configured:
                    if not (is_ascii and redacted.isascii()) or token_lower in redacted_lower:
                        updated = self._get_token_pattern(original, True, False).sub(replacer, redacted)
                        if updated != redacted:
                            redacted = updated
                            if redacted.isascii():
                                redacted_lower = redacted.lower()
                elif original in redacted:
                    updated = self._get_token_pattern(original, False, is_dotted_system).sub(replacer, redacted)
                    if updated != redacted:
                        redacted = updated
                        if has_configured and redacted.isascii():
                            redacted_lower = redacted.lower()
        if "." in redacted and "-" in redacted:
            redacted = IPV4_RANGE_PATTERN.sub(self._redact_ipv4_range_match, redacted)
        if "." in redacted or ":" in redacted:
            redacted = IP_ADDRESS_PATTERN.sub(self._redact_address_match, redacted)
        return redacted

    def _redact_ipv4_range_match(self, match: re.Match[str]) -> str:
        start_text = match.group("start")
        end_text = match.group("end")
        try:
            start = ip_address(start_text)
            end = ip_address(end_text)
        except ValueError:
            return match.group(0)
        if start.version != 4 or end.version != 4 or int(start) == 0 or int(end) == 0:
            return match.group(0)
        return f"{self._mask_ipv4(start_text)}-{self._mask_ipv4(end_text)}{match.group('suffix')}"

    def _redact_address_match(self, match: re.Match[str]) -> str:
        value = match.group("ip")
        # A non-hexadecimal word label is prose, never an IPv6 component.
        # Do not search for a valid suffix inside an invalid address token.
        prefix = ""
        label, separator, remainder = value.partition(":")
        if (
            separator and ADDRESS_PREFIX_LABEL_PATTERN.fullmatch(label)
            and (
                ADDRESS_NON_HEX_PATTERN.search(label)
                or ADDRESS_IPV4_REMAINDER_PATTERN.fullmatch(remainder)
            )
        ):
            prefix = label + separator
            value = remainder
        # A sentence-ending period belongs to the prose, not the address.
        address_text = value.rstrip(".")
        suffix = value[len(address_text):]
        if (
            address_text.endswith(":") and not address_text.endswith("::")
            and (
                ADDRESS_TRAILING_COLON_FOLLOW_PATTERN.match(match.string, match.end())
                or match.string.startswith("/", match.end())
            )
        ):
            address_text = address_text[:-1]
            suffix = ":" + suffix
        # Reject timestamps/MACs without raising inside ip_address(): every valid
        # IPv6 address either uses `::` or has at least 6 colons.
        if ":" in address_text and "::" not in address_text and address_text.count(":") < 6:
            return match.group(0)
        try:
            address = ip_address(address_text)
        except ValueError:
            # Times, MACs and other colon-delimited identifiers are not IPs.
            return match.group(0)
        if int(address) == 0:
            return match.group(0)
        masked = (
            self._mask_ipv4(address_text)
            if address.version == 4
            else self._mask_ipv6(address_text)
        )
        return prefix + masked + suffix

    def _alias_for_identifier(
        self,
        normalized: str,
        aliases: dict[str, str],
        prefix: str,
        value: str,
    ) -> str:
        """Alias an identifier field, minting a new alias when it is unknown.

        A history row can name a system or enclosure the snapshot no longer
        lists. Returning it unchanged would ship the real identifier, so mint a
        fresh alias and keep it for the life of this redactor.
        """
        existing = aliases.get(normalized)
        if existing is not None:
            return existing
        if self._is_zero_identifier_sentinel(normalized):
            return value
        self.raw_identifier_reservations.add(normalized.casefold())
        minted = self._next_identifier_alias(aliases, prefix)
        aliases[normalized] = minted
        if aliases is self.system_aliases and normalized in self._non_system_dotted_tokens:
            self._invalidate_compiled_token_matcher()
        return minted

    def _next_identifier_alias(self, aliases: dict[str, str], prefix: str) -> str:
        used = {alias.casefold() for alias in aliases.values()}
        reserved = self.raw_identifier_reservations
        index = 1
        while True:
            candidate = f"{prefix}-{index:02d}"
            if candidate.casefold() not in used and candidate.casefold() not in reserved:
                return candidate
            index += 1

    @staticmethod
    def _is_zero_identifier_sentinel(value: str) -> bool:
        normalized = value.strip()
        if not normalized or normalized[0] not in ("0", ":"):
            return False
        if ZERO_HEX_SENTINEL_PATTERN.fullmatch(normalized):
            return True
        try:
            return int(ip_address(normalized)) == 0
        except ValueError:
            return bool(ZERO_DELIMITED_SENTINEL_PATTERN.fullmatch(normalized))

    def _mask_serial(self, value: str) -> str:
        cleaned = re.sub(r"\s+", "", value.strip())
        if not cleaned:
            return value
        suffix = cleaned[-4:]
        if len(cleaned) <= 4:
            return f"...{suffix}"
        if self.serial_suffix_counts.get(suffix.upper(), 0) > 1 and len(cleaned) > 6:
            return f"{cleaned[:2]}...{suffix}"
        return f"...{suffix}"

    @staticmethod
    def _mask_partial_identifier(value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return value
        if len(cleaned) <= 8:
            return f"{cleaned[:2]}...{cleaned[-2:]}"
        return f"{cleaned[:4]}...{cleaned[-4:]}"

    @staticmethod
    def _mask_ipv4(value: str) -> str:
        parts = value.split(".")
        if len(parts) != 4:
            return value
        return f"x.x.x.{parts[-1]}"

    @staticmethod
    def _mask_ipv6(value: str) -> str:
        parts = value.split(":")
        if len(parts) < 2:
            return value
        tail = [part for part in parts if part][-2:]
        return f"x:x:{':'.join(tail)}" if tail else "x:x"
