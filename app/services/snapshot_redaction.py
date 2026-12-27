from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Iterable
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

from app.models.domain import InventorySnapshot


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
SERIAL_PATH_KEYS = {"serial", "serial_hint"}
PARTIAL_ID_PATH_KEYS = {
    "gptid",
    "logical_unit_id",
    "lunid",
    "sas_address",
    "attached_sas_address",
    "sas_address_hint",
    "transport_address",
    "wwn",
    "namespace_eui64",
    "namespace_nguid",
    "uuid",
    "partuuid",
    "enclosure_identifier",
}


class SnapshotRedactor:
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
        self.serial_values: list[str] = []
        self.partial_identifier_values: list[str] = []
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
        for payload in payloads:
            self._collect_identifier_reservations(payload)
        self.system_aliases = self._build_system_aliases(
            alias_snapshots,
            self.raw_identifier_reservations,
        )
        self.enclosure_aliases = self._build_enclosure_aliases(
            alias_snapshots,
            self.raw_identifier_reservations,
        )
        self._add_configured_hostname_aliases(snapshot)
        for payload in payloads:
            self._collect_known_values(payload)
        distinct_serials = {re.sub(r"\s+", "", value.strip()).upper() for value in self.serial_values}
        self.serial_suffix_counts = Counter(self._serial_suffix(value) for value in distinct_serials if self._serial_suffix(value))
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
        return self.redact_object(history_cache)

    def redact_smart_summary_cache(self, smart_summary_cache: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return self.redact_object(smart_summary_cache)

    def redact_object(self, value: Any, path: tuple[Any, ...] = ()) -> Any:
        if isinstance(value, dict):
            return {key: self.redact_object(item, path + (key,)) for key, item in value.items()}
        if isinstance(value, list):
            return [self.redact_object(item, path + (index,)) for index, item in enumerate(value)]
        if isinstance(value, str):
            if path and path[-1] == "details_json":
                return self._redact_details_json(value, path)
            return self._redact_string(value, path)
        return value

    def _redact_details_json(self, value: str, path: tuple[Any, ...]) -> str:
        # SlotEvent producers JSON-encode changes; the browser decodes them.
        # Mask decoded text so JSON escapes cannot change address boundaries.
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return self._redact_string(value, path)

        def redact_text(item: Any) -> Any:
            # This field previously received general text replacement, including
            # keys, not path-based serial masking or identifier alias minting.
            # Keep that policy and do not parse arbitrary nested string values.
            if isinstance(item, dict):
                return {self._redact_string(key, ()): redact_text(child) for key, child in item.items()}
            if isinstance(item, list):
                return [redact_text(child) for child in item]
            if isinstance(item, str):
                return self._redact_string(item, ())
            return item

        redacted = redact_text(parsed)
        return value if redacted == parsed else json.dumps(redacted)

    def _collect_known_values(self, value: Any, path: tuple[Any, ...] = ()) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                next_path = path + (key,)
                if key == "details_json" and isinstance(item, str):
                    try:
                        parsed = json.loads(item)
                    except json.JSONDecodeError:
                        parsed = None
                    if parsed is not None:
                        self._collect_known_values(parsed, next_path + ("parsed",))
                self._collect_known_values(item, next_path)
            return
        if isinstance(value, list):
            for index, item in enumerate(value):
                self._collect_known_values(item, path + (index,))
            return
        if not isinstance(value, str):
            return

        bucket = self._classify_path(path)
        normalized = value.strip()
        if not normalized:
            return
        if self._is_zero_identifier_sentinel(normalized):
            return
        if bucket == "system":
            self._alias_for_identifier(normalized, self.system_aliases, "host", value)
        elif bucket == "enclosure":
            self._alias_for_identifier(normalized, self.enclosure_aliases, "enc", value)
        elif len(normalized) < 5:
            return
        elif bucket == "serial":
            self.serial_values.append(normalized)
        elif bucket == "partial_id":
            self.partial_identifier_values.append(normalized)

    def _collect_identifier_reservations(self, value: Any, path: tuple[Any, ...] = ()) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                next_path = path + (key,)
                if key == "details_json" and isinstance(item, str):
                    try:
                        parsed = json.loads(item)
                    except json.JSONDecodeError:
                        parsed = None
                    if parsed is not None:
                        self._collect_identifier_reservations(parsed, next_path + ("parsed",))
                self._collect_identifier_reservations(item, next_path)
            return
        if isinstance(value, list):
            for index, item in enumerate(value):
                self._collect_identifier_reservations(item, path + (index,))
            return
        if not isinstance(value, str):
            return
        normalized = value.strip()
        if not normalized or self._is_zero_identifier_sentinel(normalized):
            return
        bucket = self._classify_path(path)
        if bucket in {"system", "enclosure"}:
            self.raw_identifier_reservations.add(normalized.casefold())

    def _classify_path(self, path: tuple[Any, ...]) -> str | None:
        if not path:
            return None
        leaf = str(path[-1]).lower()
        parent = str(path[-2]).lower() if len(path) >= 2 else ""
        grandparent = str(path[-3]).lower() if len(path) >= 3 else ""

        if leaf in SERIAL_PATH_KEYS or parent == "serials":
            return "serial"
        if leaf in PARTIAL_ID_PATH_KEYS:
            return "partial_id"
        if leaf in {
            "selected_system_id",
            "selected_system_label",
            "system_id",
            "system_label",
            "target_system_id",
            "target_system_label",
        }:
            return "system"
        if (
            leaf
            in {
                "selected_enclosure_id",
                "selected_enclosure_label",
                "selected_enclosure_name",
                "enclosure_id",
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
        for value, alias in self.system_aliases.items():
            replacements[value] = alias
        for value, alias in self.enclosure_aliases.items():
            replacements[value] = alias
        for value in self.serial_values:
            replacements[value] = self._mask_serial(value)
        for value in self.partial_identifier_values:
            replacements[value] = self._mask_partial_identifier(value)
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

        bucket = self._classify_path(path)
        if bucket == "system":
            return self._alias_for_identifier(normalized, self.system_aliases, "host", value)
        if bucket == "enclosure":
            return self._alias_for_identifier(normalized, self.enclosure_aliases, "enc", value)
        if bucket == "serial":
            return value if self._is_zero_identifier_sentinel(normalized) else self._mask_serial(normalized)
        if bucket == "partial_id":
            return value if self._is_zero_identifier_sentinel(normalized) else self._mask_partial_identifier(normalized)

        redacted = value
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

    @staticmethod
    def _serial_suffix(value: str) -> str:
        cleaned = re.sub(r"\s+", "", value.strip())
        return cleaned[-4:].upper() if cleaned else ""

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
