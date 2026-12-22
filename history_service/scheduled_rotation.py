"""What the one-shot backup job may delete, and what it remembers about its archives (#2065).

The rule is ``deletion_plan``, the same one the backup scheduler uses: an archive
may go only when enough newer ones contain everything in it. The job has no
catalogue, so it keeps a small file beside its status file. An archive whose
contents are not known is never deleted and never counts as a replacement.
"""

from __future__ import annotations

import errno
import logging
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from history_service.backup_archive.catalog import LOCAL_LOCATION, ArtifactCatalog, ArtifactRecord
from history_service.backup_archive.contents import GROUP_LABELS, HISTORY_GROUP
from history_service.backup_archive.lifecycle import (
    LifecycleManager,
    LocalBackupDirectory,
    RetentionRule,
    local_payload_digest,
)
from history_service.backup_capacity import NoSpaceError

# Older archives read per run, and when a run stops starting another one.
READS_PER_RUN = 3
READ_SECONDS = 15 * 60
# A read that was cut short is tried once more in a later run.
MAX_TRIES = 2
# Entries kept for archives that are out of sight, as on a drive that is not mounted.
ABSENT_ENTRIES = 200
ADVICE = (
    "If new backups should contain more, find out what is missing and why. "
    "If you no longer need the older files, move or delete them yourself."
)
NO_ADVICE = "Nothing. This settles itself in the next runs."
logger = logging.getLogger(__name__)


def _created_at(name: str) -> datetime:
    return datetime.strptime(name.split("-")[3], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def _valid(entry: object) -> bool:
    if not isinstance(entry, dict) or type(entry.get("size")) is not int or entry["size"] < 0:
        return False
    if "contents" not in entry:
        return type(entry.get("tries")) is int
    contents, digest = entry["contents"], entry.get("sha256")
    return (
        isinstance(contents, list)
        and all(isinstance(group, str) for group in contents)
        and isinstance(digest, str)
        and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
    )


def _entry(size: int, checked: object) -> dict[str, Any]:
    """What one checked archive contains. A History without a single reading is nothing to lose."""
    found = checked if isinstance(checked, dict) else {}
    contents = found.get("contents")
    if isinstance(contents, list) and found.get("history_empty"):
        contents = [group for group in contents if group != HISTORY_GROUP]
    entry = {"size": size, "sha256": found.get("sha256"), "contents": contents}
    return entry if _valid(entry) else {"size": size, "tries": 0}


def _out_of_space(exc: BaseException | None) -> bool:
    while exc is not None:
        if isinstance(exc, NoSpaceError) or getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


class _Folder(LocalBackupDirectory):
    """Keeps the error of a failed deletion, so that the job fails with it as before."""

    error: OSError | None = None

    def delete(self, name: str) -> None:
        try:
            super().delete(name)
        except FileNotFoundError:
            raise
        except OSError as exc:
            self.error = exc
            raise


@dataclass
class OneShotRotation:
    service: Any
    folder: Path
    keep: int
    owned: Callable[[Path], bool]
    load: Callable[[], dict[str, Any] | None]
    save: Callable[[dict[str, Any]], None]
    archives: dict[str, dict[str, Any]] = field(init=False)
    kept: dict[str, Any] | None = field(init=False)
    unconfirmed: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        payload = self.load() or {}
        archives, kept = payload.get("archives"), payload.get("kept")
        self.archives = {k: v for k, v in archives.items() if _valid(v)} if isinstance(archives, dict) else {}
        self.kept = kept if isinstance(kept, dict) and isinstance(kept.get("since"), str) else None

    def remember(self, name: str, size: int, checked: object) -> None:
        """Save what a new archive contains, before its final name exists."""
        self.archives[name] = _entry(size, checked)
        self._save()

    def run(self, passphrase: str, published: str, size: int, digest: str, now: datetime) -> int:
        """Read a few older archives, delete what the rule allows and say what stays. Returns the number deleted."""
        self._learn(passphrase)
        removed = self._rotate(published, (size, digest), now)
        self._report(now)
        return removed

    def _files(self) -> list[Path]:
        """This job's archives, newest first. Links and other files are left out."""
        return sorted((p for p in self.folder.iterdir() if self.owned(p)), key=lambda p: p.name, reverse=True)

    def _state(self, path: Path) -> dict[str, Any]:
        entry, size = self.archives.get(path.name), path.lstat().st_size
        return entry if entry is not None and entry["size"] == size else {"size": size, "tries": 0}

    def _learn(self, passphrase: str) -> None:
        stop = time.monotonic() + READ_SECONDS
        unread = [path for path in self._files() if self._state(path).get("tries", MAX_TRIES) < MAX_TRIES]
        for path in [path for path in unread if path.suffix == ".7z"]:
            unread.remove(path)
            self.archives[path.name] = self._state(path) | {"tries": MAX_TRIES}
        for path in unread[:READS_PER_RUN]:
            if time.monotonic() >= stop:
                break
            before = self._state(path)
            # Saved first: a run that is killed while reading must not try the same archive for ever.
            self.archives[path.name] = before | {"tries": before["tries"] + 1}
            self._save()
            try:
                checked = self.service.preflight_scheduled_bundle_file(
                    path, passphrase=passphrase, expected_groups=None, archived_at=_created_at(path.name)
                )
            except Exception as exc:  # noqa: BLE001 - an archive that cannot be read stays
                if _out_of_space(exc):
                    self.archives[path.name] = before
                    logger.warning("Older backups were not checked: too little free disk space.")
                    break
                if not isinstance(exc, (OSError, MemoryError)):
                    self.archives[path.name]["tries"] = MAX_TRIES
                logger.warning("Older backup %s could not be read (%s).", path.name, type(exc).__name__)
            else:
                self.archives[path.name] = _entry(before["size"], checked)

    def _rotate(self, published: str, fresh: tuple[int, str], now: datetime) -> int:
        """Let the scheduler's own code decide, read back and delete, over a catalogue made for this run."""
        files = [path for path in self._files() if "contents" in self._state(path)]
        if len(files) <= self.keep:
            return 0
        folder = _Folder(self.folder)
        with tempfile.TemporaryDirectory(prefix="scheduled-backup-rotation-") as scratch:
            with ArtifactCatalog(Path(scratch) / "catalog.sqlite3") as catalog:
                for path in files:
                    entry = self._state(path)
                    catalog.add(ArtifactRecord(
                        artifact_id=path.name, backup_class="full", location=LOCAL_LOCATION, name=path.name,
                        created_at=_created_at(path.name), size=entry["size"], sha256=entry["sha256"],
                        verified=True, contents=frozenset(entry["contents"]),
                    ))
                manager = LifecycleManager(
                    catalog, (RetentionRule("full", LOCAL_LOCATION, self.keep),),
                    # The new archive was read back when it was published.
                    payload_digest=lambda r, target: fresh if r.name == published else local_payload_digest(r, target),
                )
                result = manager.apply(manager.plan(now), lambda _location: folder, actor="one-shot", now=lambda: now)
        for record in result.downgraded:
            self.archives[record.name] = {"size": record.size, "tries": MAX_TRIES}
        if folder.error is not None:
            raise folder.error
        if result.error:
            self.unconfirmed = True
            logger.warning("Older backups were not deleted: %s", result.error)
        return len(result.deleted)

    def _report(self, now: datetime) -> None:
        files = self._files()
        extra = files[self.keep :]
        previous, self.kept = self.kept, None
        if extra:
            states = [self._state(path) for path in extra]
            waiting = sum(state.get("tries", MAX_TRIES) < MAX_TRIES for state in states)
            unknown = sum("contents" not in state for state in states) - waiting
            held = [set(state["contents"]) for state in states if "contents" in state]
            missing = set().union(*held) - set(self._state(files[0]).get("contents", ()))
            reasons = []
            if held:
                parts = ", ".join(GROUP_LABELS.get(group, group) for group in sorted(missing))
                reasons.append(
                    f"{len(held)}: the newest backup does not contain {parts}." if parts
                    else f"{len(held)}: fewer than {self.keep} newer backups are known to contain everything in them."
                )
            if unknown:
                reasons.append(f"{unknown}: could not be read (7z format, hard link, another passphrase or damage).")
            if waiting:
                reasons.append(f"{waiting}: not read yet. Each run reads up to {READS_PER_RUN}.")
            if self.unconfirmed:
                reasons.append("A newer backup could not be read back. Check the drive.")
            # Without one of these, enough new backups or the next reads let the older ones go.
            stuck = bool(missing or unknown or self.unconfirmed)
            self.kept = {
                "count": len(extra),
                "since": previous["since"] if previous else now.isoformat(),
                "reasons": reasons,
                "what_to_do": ADVICE if stuck else NO_ADVICE,
                "files": [path.name for path in extra],
            }
            logger.log(
                logging.WARNING if stuck else logging.INFO,
                "Older backups kept beyond the limit of %d: %d, since %s. %s %s",
                self.keep, len(extra), self.kept["since"], " ".join(reasons), self.kept["what_to_do"],
            )
        self._save()

    def _save(self) -> None:
        there = {path.name for path in self._files()}
        for name in sorted(self.archives.keys() - there)[:-ABSENT_ENTRIES]:
            del self.archives[name]
        self.save({"schema_version": 1, "kept": self.kept, "archives": self.archives})
