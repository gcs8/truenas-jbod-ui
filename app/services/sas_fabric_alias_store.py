from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.models.domain import SasFabricAlias
from app.services.atomic_write import write_atomically
from app.services.config_change_journal import record_config_change
from app.services.file_lock import shared_path_lock, writer_lock
from app.services.json_state_budget import BudgetedJsonSource, JsonStateFileRefused
from app.services.storage_writability import (
    StorageDirectoryCapacityExhausted,
    StorageDirectoryUnwritable,
    describe_capacity_failure,
    is_unwritable_error,
)

logger = logging.getLogger(__name__)


class SasFabricAliasStorageUnwritable(StorageDirectoryUnwritable):
    """The alias file could not be written because its directory is read-only."""

    error_code = "data_directory_unwritable"


class SasFabricAliasWriterLockUnavailable(StorageDirectoryUnwritable):
    """A friendly name change was refused because its writer lock could not be held."""

    error_code = "sas_fabric_alias_writer_lock_unavailable"
    PUBLIC_DETAILS = {
        "busy": (
            "Could not save: another friendly name save is in progress. "
            "The friendly names were not changed. Try again."
        ),
        "not_regular": (
            "Could not save: the friendly name lock file could not be opened as a regular file. "
            "The friendly names were not changed. See Troubleshooting: saving bay mappings."
        ),
        "unwritable": (
            "Could not save: the friendly name lock file cannot be opened for writing. "
            "The friendly names were not changed. See Troubleshooting: saving bay mappings."
        ),
    }

    def __init__(self, lock_path: Path, reason: str) -> None:
        self.directory = lock_path.parent
        self.reason = reason
        self.public_detail = self.PUBLIC_DETAILS[reason]
        self.operator_message = (
            f"Friendly name change refused: could not hold the writer lock {lock_path} "
            f"({reason}). The friendly names file was not changed."
        )
        RuntimeError.__init__(self, self.operator_message)


class SasFabricAliasStore:
    """Persist operator-friendly names for SAS Fabric graph objects."""

    writer_lock_timeout_seconds = 2.0
    _WRITER_LOCK_POLL_SECONDS = 0.02

    def __init__(self, file_path: str | Path) -> None:
        self.file_path = Path(file_path)
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = shared_path_lock(self.file_path)
        self._version = 0

    @property
    def writer_lock_path(self) -> Path:
        return self.file_path.with_name(self.file_path.name + ".lock")

    @contextmanager
    def _writer_transaction(self) -> Iterator[None]:
        with writer_lock(
            self.writer_lock_path,
            self._lock,
            timeout=self.writer_lock_timeout_seconds,
            poll_seconds=self._WRITER_LOCK_POLL_SECONDS,
            allow_unsupported=True,
            lock_error=SasFabricAliasWriterLockUnavailable,
            unwritable_error=SasFabricAliasStorageUnwritable,
        ):
            yield

    @property
    def version(self) -> int:
        return self._version

    def _key(self, system_id: str | None, enclosure_id: str | None, object_id: str) -> str:
        return f"{system_id or 'default_system'}:{enclosure_id or 'system'}:{object_id}"

    def _load_authoritative(self) -> dict[str, SasFabricAlias]:
        try:
            # Binary, so the budget counts encoded bytes; decoded as UTF-8.
            handle = self.file_path.open("rb")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise ValueError("Cannot read the authoritative SAS Fabric alias store; no changes were saved.") from exc
        try:
            with handle:
                payload = json.load(BudgetedJsonSource(handle, self.file_path.name))
        except JsonStateFileRefused as exc:
            logger.warning("SAS Fabric alias store %s not loaded: %s", self.file_path, exc)
            raise ValueError(f"{exc} No changes were saved.") from exc
        except (OSError, ValueError) as exc:
            raise ValueError("Cannot read the authoritative SAS Fabric alias store; no changes were saved.") from exc
        try:
            if not isinstance(payload, dict) or not isinstance(payload.get("sas_fabric_aliases"), dict):
                raise ValueError("Invalid alias store shape")
            return {
                key: SasFabricAlias.model_validate(value)
                for key, value in payload["sas_fabric_aliases"].items()
            }
        except ValueError as exc:
            raise ValueError("Invalid authoritative SAS Fabric alias store; no changes were saved.") from exc

    def load_all_with_status(self) -> tuple[dict[str, SasFabricAlias], bool]:
        """Tolerant display read that distinguishes a valid empty store from a read error."""
        try:
            return self._load_authoritative(), True
        except ValueError:
            return {}, False

    def load_all(self) -> dict[str, SasFabricAlias]:
        """Tolerant display read. Mutations must use the strict reader under lock."""
        aliases, _read_ok = self.load_all_with_status()
        return aliases

    def list_aliases_with_status(
        self, system_id: str | None = None, enclosure_id: str | None = None,
    ) -> tuple[list[SasFabricAlias], bool]:
        aliases, read_ok = self.load_all_with_status()
        if not read_ok:
            return [], False
        selected: dict[str, SasFabricAlias] = {}
        sorted_aliases = sorted(aliases.items(), key=lambda item: item[1].enclosure_id is not None)
        for key, alias in sorted_aliases:
            alias_system_id = alias.system_id or key.split(":", 1)[0]
            if system_id and alias_system_id != system_id:
                continue
            if alias.enclosure_id not in {None, enclosure_id}:
                continue
            # System-scoped aliases are loaded first and enclosure-scoped aliases
            # override them for the same object in the selected physical view.
            selected[alias.object_id] = alias
        return sorted(selected.values(), key=lambda item: (item.object_kind or "", item.object_id)), True

    def list_aliases(self, system_id: str | None = None, enclosure_id: str | None = None) -> list[SasFabricAlias]:
        aliases, _read_ok = self.list_aliases_with_status(system_id, enclosure_id)
        return aliases

    def _mutation_keys(
        self,
        current: dict[str, SasFabricAlias],
        system_id: str | None,
        enclosure_id: str | None,
        object_id: str,
        compatible_object_ids: Iterable[str],
        legacy_owners: dict[str, set[str]] | None,
    ) -> list[str]:
        compatible = set(compatible_object_ids)
        keys = []
        for candidate_id in sorted({object_id, *compatible}):
            key = self._key(system_id, enclosure_id, candidate_id)
            existing = current.get(key)
            if existing is None:
                continue
            if existing.source == "operator-canonical-v1":
                if candidate_id == object_id:
                    keys.append(key)
                continue
            # Even an exact key may be a legacy token shared by distinct
            # canonical objects. No provenance means no destructive guess.
            if candidate_id in compatible or (legacy_owners is not None and candidate_id in legacy_owners):
                if existing.source != "operator" or (legacy_owners or {}).get(candidate_id) != {object_id}:
                    raise ValueError("SAS Fabric alias ownership is ambiguous or unavailable; no changes were saved.")
            keys.append(key)
        return keys

    def save_alias(
        self,
        alias: SasFabricAlias,
        compatible_object_ids: Iterable[str] = (),
        *,
        legacy_owners: dict[str, set[str]] | None = None,
    ) -> SasFabricAlias:
        with self._writer_transaction():
            current = self._load_authoritative()
            keys = self._mutation_keys(
                current, alias.system_id, alias.enclosure_id, alias.object_id,
                compatible_object_ids, legacy_owners,
            )
            saved = alias.model_copy(update={"updated_at": datetime.now(timezone.utc)})
            for key in keys:
                current.pop(key)
            current[self._key(saved.system_id, saved.enclosure_id, saved.object_id)] = saved
            self._write(current)
            self._version += 1
        record_config_change("sas_alias.save", f"{saved.system_id or ''}:{saved.object_id}")
        return saved

    def clear_alias(
        self,
        system_id: str | None,
        enclosure_id: str | None,
        object_id: str,
        compatible_object_ids: Iterable[str] = (),
        *,
        legacy_owners: dict[str, set[str]] | None = None,
    ) -> bool:
        with self._writer_transaction():
            current = self._load_authoritative()
            compatible_object_ids = tuple(compatible_object_ids)
            keys = self._mutation_keys(
                current, system_id, enclosure_id, object_id, compatible_object_ids, legacy_owners,
            )
            if not keys and enclosure_id is not None:
                keys = self._mutation_keys(
                    current, system_id, None, object_id, compatible_object_ids, legacy_owners,
                )
            if not keys:
                return False
            for key in keys:
                current.pop(key)
            self._write(current)
            self._version += 1
        record_config_change("sas_alias.clear", f"{system_id or ''}:{object_id}")
        return True

    def _write(self, aliases: dict[str, SasFabricAlias]) -> None:
        payload = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "sas_fabric_aliases": {key: value.model_dump(mode="json") for key, value in aliases.items()},
        }
        try:
            write_atomically(
                self.file_path,
                lambda handle: json.dump(payload, handle, indent=2, sort_keys=True),
            )
        except OSError as exc:
            capacity_reason = describe_capacity_failure(exc, self.file_path.parent)
            if capacity_reason is not None:
                raise StorageDirectoryCapacityExhausted(self.file_path.parent, capacity_reason) from exc
            if is_unwritable_error(exc):
                raise SasFabricAliasStorageUnwritable(self.file_path.parent) from exc
            raise
