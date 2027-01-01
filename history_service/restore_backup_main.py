"""Restore a full backup while the app is stopped, for installs where Admin can't stop it (#1676).

Runs with the environment and volumes of the one-shot backup job. In a Kubernetes
pod, stopping the main UI and History stops Admin too, so Admin can't do this there.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from history_service import restore_marker
from history_service.backup_archive.errors import describe_error
from history_service.backup_capacity import require_space
from history_service.config import get_history_settings, load_scheduled_backup_settings
from history_service.migration_lock import HistoryWriteLockBusy, history_write_lock
from history_service.restore_damaged_history import _present
from history_service.scheduled_backup import ScheduledBackupRunner, ScheduledBackupSettings
from history_service.store import HistoryStore
from history_service.system_backup import (
    HISTORY_DB_KEY,
    SystemBackupService,
    UnexpectedEncryptionError,
    default_backup_included_paths,
)

KEPT = "history-before-restore-"
IN_USE = "History is still in use. Stop everything that uses it, then try again. Nothing was changed."
HOW_TO_STOP = """\
Before you restore, stop everything that uses these folders: the main UI, History,
Admin, the backup scheduler and scheduled backup jobs. On Kubernetes:
  1. Pause GitOps for this app, or it starts the pod again.
  2. kubectl patch cronjob BACKUP-JOB -p '{"spec":{"suspend":true}}'
  3. kubectl scale statefulset APP --replicas=0
  4. kubectl wait --for=delete pod -l app=APP --timeout=5m
A failed health check does not prove that they stopped. This command can't check it either.
Then run it again with --apply."""
START_AGAIN = "Start the app again (--replicas=1), then turn the backup job and GitOps on again."


def _would_be_lost(store: HistoryStore, folder: Path, archive: Path) -> str | None:
    """Why this restore could delete what it has to keep. It replaces the segments folder with everything in it."""
    if store.segment_catalog_path is None:
        return None
    segments = Path(store.segment_catalog_path).parent
    replaced = segments.resolve()
    if folder.resolve().is_relative_to(replaced) or replaced.is_relative_to(folder.resolve()):
        what = f"The backup folder {folder} and {segments} are not separate, and the restore replaces everything in the second one"
        fix = "Move the backups to a folder of their own and set SCHEDULED_BACKUP_DIR to it"
    elif archive.resolve().is_relative_to(replaced):
        what = f"The backup {archive} lies in {segments}, which the restore replaces"
        fix = "Move it to the folder set in SCHEDULED_BACKUP_DIR"
    elif store.file_path.parent.resolve().is_relative_to(replaced):
        what = f"The History database in {store.file_path.parent} lies in {segments}, which the restore replaces"
        fix = "Set HISTORY_SQLITE_PATH to a place outside of it"
    else:
        return None
    return f"{what}. {fix}, then try again. Nothing was changed."


def _history_files(store: HistoryStore) -> dict[Path, tuple[int, int, int]]:
    segments = Path(store.segment_catalog_path).parent.rglob("*") if store.segment_catalog_path else ()
    return {path: (info.st_ino, info.st_size, info.st_mtime_ns)
            for path in (*_present(store.file_path), *segments) for info in [path.lstat()]}


def _require_unused(history: Path) -> None:
    """Another program can use the database without the app's lock."""
    log = Path(f"{history}-wal")
    try:
        with closing(sqlite3.connect(f"{history.absolute().as_uri()}?mode=rw", uri=True, timeout=0)) as connection:
            if log.exists() and log.stat().st_size:  # Closing must not fold it into a damaged database.
                connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            connection.execute("BEGIN EXCLUSIVE")
    except sqlite3.Error as exc:  # Damaged or missing is fine here.
        if exc.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY:
            raise HistoryWriteLockBusy from exc


def _copy_history_files(store: HistoryStore, seen: dict[Path, tuple[int, int, int]]) -> Path:
    """Copy a History that can't be backed up. The restore sets its files aside only if it finds them damaged."""
    history, catalog = store.file_path, Path(store.segment_catalog_path or store.file_path)
    kept = history.parent / f"{KEPT}{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}"
    unfinished = kept.with_name(f".{kept.name}.tmp")
    try:
        with history_write_lock(history, blocking=False):
            _require_unused(history)
            before = _history_files(store)
            # A failed backup can fold the log into the database, but it never replaces a file.
            replaced = any(seen.get(path, (0,))[0] != before.get(path, (0,))[0] for path in (history, catalog))
            require_space(history.parent, sum(size for _, size, _ in before.values()), "The copy of the History files")
            unfinished.mkdir(mode=0o700)
            for path in _present(history):
                if path.is_symlink():
                    raise ValueError(f"{path} is a link")
                shutil.copy2(path, unfinished)
            if catalog != history and catalog.parent.is_dir():
                shutil.copytree(catalog.parent, unfinished / catalog.parent.name, symlinks=True)
            os.sync()
            if replaced or _history_files(store) != before:
                raise HistoryWriteLockBusy
        return unfinished.rename(kept)
    except HistoryWriteLockBusy as exc:
        raise ValueError(IN_USE) from exc
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"History here can't be backed up, and its files could not be copied ({describe_error(exc)}). Nothing was changed. "
            f"Copy {history}*{'' if catalog == history else f' and {catalog.parent}'} to a safe place, move them away from here, then restore again."
        ) from exc
    finally:
        shutil.rmtree(unfinished, ignore_errors=True)


def _keep_current_state(service: SystemBackupService, settings: ScheduledBackupSettings, interrupted: bool) -> None:
    """Keep what the restore replaces. Keys and certificates that exist are never replaced."""
    store, folder = service.store, Path(str(settings.destination_dir))
    for unfinished in folder.glob(".before-restore-*.tmp"):  # Of a killed restore. No other one runs now.
        unfinished.unlink(missing_ok=True)
    for unfinished in store.file_path.parent.glob(f".{KEPT}*.tmp"):
        shutil.rmtree(unfinished, ignore_errors=True)
    if interrupted:
        print("An earlier restore was interrupted, so the files here can be a mix. This run does not back them up.")
        return
    name = f"before-restore-{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}"

    def save(groups: list[str]) -> Path | None:
        return ScheduledBackupRunner(
            service, destination_dir=str(folder), status_file=str(settings.status_file),
            passphrase_file=str(settings.passphrase_file), included_groups=groups, retention_count=1,
            app_gid=int(settings.app_gid or 0), archive_format=settings.archive_format, apply_retention=False,
        ).save_copy(name)

    groups = default_backup_included_paths()
    only_settings = [group for group in groups if group != HISTORY_DB_KEY]
    what, seen = "state", _history_files(store)
    if not seen:
        saved = save(only_settings)
        if not saved:
            print("There are no earlier settings or History to back up.")
    else:
        try:
            saved = save(groups)
        except HistoryWriteLockBusy as exc:
            raise ValueError(IN_USE) from exc
        except Exception:  # noqa: BLE001 - whatever the reason is, nothing may be lost
            kept = _copy_history_files(store, seen)
            try:
                saved, what = save(only_settings), "settings"
            except BaseException:
                shutil.rmtree(kept)
                raise
            print(f"History here can't be backed up. Its files are kept in {kept}", flush=True)
    if saved:
        print(f"The {what} before this restore {'are' if what == 'settings' else 'is'} kept in {saved}", flush=True)


def restore(backup: str | None, *, apply: bool) -> None:
    settings = load_scheduled_backup_settings(ScheduledBackupSettings)
    if not settings.enabled:
        raise ValueError("Run this with the same environment and volumes as the backup job (SCHEDULED_BACKUP_...).")
    folder = Path(str(settings.destination_dir))
    if backup is None:
        names = sorted(path.name for path in folder.glob("*") if path.name.endswith((".7z", ".zst", ".enc", ".gz", ".zip")))
        print(f"Backups in {folder}:", *names or ["none"], "Run this again with one of these names, or with a path.", sep="\n  ")
        return
    archive = folder / backup
    history = get_history_settings()
    folders = (restore_marker.config_folder(), Path(history.sqlite_path).parent)
    service = SystemBackupService(history, HistoryStore(
        history.sqlite_path, recover_unreadable_database=False, initialize=False,
        segment_catalog_path=history.segment_catalog_path,
    ))
    blocked = _would_be_lost(service.store, folder, archive)
    if blocked and apply:
        raise ValueError(blocked)
    passphrase = ScheduledBackupRunner.read_passphrase(Path(str(settings.passphrase_file)))
    if not apply:
        found = service.inspect_bundle_file(archive, passphrase=passphrase, expected_encrypted=True)
        print(f"This backup {'is good, but cannot be restored yet' if blocked else 'can be restored'}: {archive}")
        print(f"Made {found['exported_at']} by v{found['app_version']}. Contains: {', '.join(found['present_groups'])}.")
        print(blocked or f"Nothing was changed.\n\n{HOW_TO_STOP}")
        return

    def keep_earlier_state(interrupted: bool) -> None:
        restore_marker.remove_unneeded_work_folders(*folders)
        _keep_current_state(service, settings, interrupted)

    restore_marker.require_none_running(*folders)
    digest = service.preflight_import_bundle_file(archive, passphrase=passphrase, expected_encrypted=True)
    result = service.import_bundle_from_file(
        archive, passphrase=passphrase, expected_encrypted=True, preflighted_archive_sha256=digest,
        keep_earlier_state=keep_earlier_state,
    )
    print(f"Restored {archive}")
    for label, lines in (("Kept damaged files: ", result["set_aside_history_files"]), ("", [result["key_notice"]])):
        for line in filter(None, lines):
            print(f"{label}{line}")
    print(START_AGAIN)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m history_service.restore_backup_main", description="Restore a full backup while the app is stopped.",
    )
    parser.add_argument("backup", nargs="?", help="Name in the backup folder, or a path. Leave it out to list the backups.")
    parser.add_argument("--apply", action="store_true", help="Restore. Only after everything else is stopped.")
    args = parser.parse_args()
    try:
        restore(args.backup, apply=args.apply)
    except UnexpectedEncryptionError:  # Anyone who can write to the folder can make one without the passphrase.
        print("The backup was not restored, because it is not encrypted: if you know where it comes from, restore it in Admin.")
        return 1
    except Exception as exc:  # noqa: BLE001 - a job needs one plain line and a failed exit code
        print(f"The backup was not restored. {describe_error(exc, limit=2000)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
