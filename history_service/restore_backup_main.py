"""Restore a full backup while the app is stopped, for installs where Admin can't stop it (#1676).

Runs with the environment and volumes of the one-shot backup job. In a Kubernetes
pod, stopping the main UI and History stops Admin too, so Admin can't do this there.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path

from history_service import restore_marker
from history_service.backup_archive.errors import describe_error
from history_service.config import get_history_settings, load_scheduled_backup_settings
from history_service.scheduled_backup import ScheduledBackupRunner, ScheduledBackupSettings
from history_service.store import HistoryStore
from history_service.store_backup import HISTORY_UNUSABLE, HistoryBackupError
from history_service.system_backup import HISTORY_DB_KEY, SystemBackupService, default_backup_included_paths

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


def _keep_current_state(service: SystemBackupService, settings: ScheduledBackupSettings) -> Path | None:
    """Back up what the restore replaces. Keys and certificates that exist are never replaced."""
    groups = default_backup_included_paths()
    if not any(path and path.exists() for path in (service.store.file_path, service.store.segment_catalog_path)):
        groups.remove(HISTORY_DB_KEY)
    name = f"before-restore-{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}"
    while True:
        runner = ScheduledBackupRunner(
            service, destination_dir=str(settings.destination_dir), status_file=str(settings.status_file),
            passphrase_file=str(settings.passphrase_file), included_groups=groups, retention_count=1,
            app_gid=int(settings.app_gid or 0), archive_format=settings.archive_format, apply_retention=False,
        )
        try:
            return runner.save_copy(name)
        except HistoryBackupError as exc:
            if str(exc) != HISTORY_UNUSABLE or HISTORY_DB_KEY not in groups:
                raise
            print("History here is empty or damaged, so it can't be backed up. The restore keeps its files beside the new ones.")
            groups.remove(HISTORY_DB_KEY)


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
    restore_marker.remove_abandoned_work_folders(*folders)
    service = SystemBackupService(history, HistoryStore(
        history.sqlite_path, recover_unreadable_database=False, initialize=False,
        segment_catalog_path=history.segment_catalog_path,
    ))
    passphrase = ScheduledBackupRunner.read_passphrase(Path(str(settings.passphrase_file)))
    if not apply:
        found = service.inspect_bundle_file(archive, passphrase=passphrase)
        print(f"This backup can be restored: {archive}")
        print(f"Made {found['exported_at']} by v{found['app_version']}. Contains: {', '.join(found['present_groups'])}.")
        print(f"Nothing was changed.\n\n{HOW_TO_STOP}")
        return
    digest = service.preflight_import_bundle_file(archive, passphrase=passphrase)
    if restore_marker.has_marker(*folders):
        print("An earlier restore was interrupted, so the files here can be a mix and are not backed up again.")
    elif saved := _keep_current_state(service, settings):
        print(f"The state before this restore is kept in {saved}", flush=True)
    else:
        print("There is no earlier state to keep.")
    result = service.import_bundle_from_file(archive, passphrase=passphrase, preflighted_archive_sha256=digest)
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
    except Exception as exc:  # noqa: BLE001 - a job needs one plain line and a failed exit code
        print(f"The backup was not restored. {describe_error(exc, limit=2000)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
