from __future__ import annotations

import logging
import os
from pathlib import Path

from app.config_errors import ConfigurationError
from app.env_values import env_log_level
from app.logging_config import configure_service_logging
from history_service.backup_archive.errors import describe_error
from history_service.config import HistorySettings, get_history_settings, load_scheduled_backup_settings
from history_service.lost_history import describe, known_loss
from history_service.restore_marker import config_folder, remove_abandoned_work_folders
from history_service.work_folders import remove_abandoned_backups
from history_service.scheduled_backup import (
    ScheduledBackupRunner,
    ScheduledBackupSettings,
)
from history_service.scheduled_rotation import OneShotRotation
from history_service.store import HistoryStore
from history_service.system_backup import SystemBackupService

logger = logging.getLogger(__name__)


def warn_about_lost_history(history_settings: HistorySettings, store: HistoryStore) -> None:
    try:
        loss = known_loss(store, history_settings)
    except Exception as exc:  # noqa: BLE001 - the backup is done, whatever this finds
        logger.warning("Could not check whether an earlier History is missing (%s).", type(exc).__name__)
        return
    if loss is not None:
        logger.warning("%s", describe(loss))


def main() -> int:
    try:
        configure_service_logging(
            log_level=env_log_level(),
            log_format=os.getenv("LOG_FORMAT", "text"),
            service_name="enclosure-backup",
        )
        settings = load_scheduled_backup_settings(ScheduledBackupSettings)
        if not settings.enabled:
            logger.info("Scheduled state backup is disabled.")
            return 0
        assert settings.destination_dir is not None
        assert settings.status_file is not None
        assert settings.passphrase_file is not None
        assert settings.app_gid is not None
        history_settings = get_history_settings()
        remove_abandoned_work_folders(config_folder(), Path(history_settings.sqlite_path).parent)
        remove_abandoned_backups(Path(settings.destination_dir))
        store = HistoryStore(
            history_settings.sqlite_path,
            recover_unreadable_database=False,
            initialize=False,
            segment_catalog_path=history_settings.segment_catalog_path,
        )
        backup_service = SystemBackupService(history_settings, store)
        runner = ScheduledBackupRunner(
            backup_service,
            destination_dir=settings.destination_dir,
            status_file=settings.status_file,
            passphrase_file=settings.passphrase_file,
            included_groups=settings.included_groups,
            retention_count=settings.retention_count,
            app_gid=settings.app_gid,
            archive_format=settings.archive_format,
            rotation=OneShotRotation,
        )
        try:
            result = runner.run_once()
        finally:
            warn_about_lost_history(history_settings, store)
        logger.info(
            "Scheduled state backup completed: size_bytes=%d retention_removed=%d",
            int(result.get("last_size_bytes") or 0),
            int(result.get("last_retention_removed") or 0),
        )
        return 0
    except ConfigurationError as exc:
        for problem in exc.problems:
            logger.error("Configuration error: %s", problem)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI must return a bounded failure status
        logger.error("Scheduled state backup failed: %s", describe_error(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
