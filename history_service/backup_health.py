"""Shared backup health rule for /healthz, Admin, Backups page and scheduler (#1968, #1908, #2075, #2108)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from history_service.backup_archive.cron import CronError, CronSchedule

KEY_LABELS = {"ssh_keys": "SSH keys", "tls_trust": "TLS trust", "known_hosts": "known hosts"}
_FUTURE_SLACK = timedelta(minutes=5)
MISSING_ARCHIVE_REPORT = "Backup archive report is missing or unreadable. If this is a new setup, the first backup may still be due; otherwise check the backup scheduler."
MISSING_SCHEDULED_REPORT = "Scheduled full backup report is missing or unreadable. If this is a new setup, the first backup may still be due; otherwise check the backup job."
NO_USABLE_HISTORY_MESSAGE = "No usable backup with History: the last full backup known to contain History failed its last check. Run Verify on an older copy, or make a new full backup with History."


@dataclass(frozen=True, slots=True)
class BackupFinding:
    code: str
    tone: str  # "warning" (yellow) or "error" (red)
    message: str


def short_detail(text: object) -> str:
    value = " ".join(str(text or "no details recorded").split())
    return re.sub(r"[\ud800-\udfff]", "\ufffd", value[:159] + "…" if len(value) > 160 else value)


def parse_utc(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return None if parsed is None or parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def archive_status_valid(archive: Any) -> bool:
    if not isinstance(archive, dict):
        return False
    classes, targets, grooming = archive.get("classes"), archive.get("targets", {}), archive.get("grooming")
    if not isinstance(classes, dict) or not isinstance(targets, dict):
        return False
    if any(not isinstance(r, dict) or not isinstance(r.get("ok"), bool) for g in (classes, targets) for r in g.values()):
        return False
    return grooming is None or (isinstance(grooming, dict) and isinstance(grooming.get("ok"), bool))


def late_full_backup(schedule_info: Any, now: datetime) -> tuple[bool, datetime | None, bool]:
    """Return ``(is_late, since, had_success)`` from the cron plan (1 missed run + plan margin)."""
    if not isinstance(schedule_info, Mapping) or schedule_info.get("enabled") is not True:
        return False, None, False
    try:
        cron = CronSchedule.parse(str(schedule_info.get("schedule") or ""))
    except CronError:
        return False, None, False
    try:
        tz: Any = ZoneInfo(str(schedule_info.get("tz") or "").strip() or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc
    cutoff = now + _FUTURE_SLACK
    last_ok, started = parse_utc(schedule_info.get("last_ok_at")), parse_utc(schedule_info.get("started_at"))
    since, had_success = (last_ok, True) if last_ok and last_ok <= cutoff else (started, False) if started and started <= cutoff else (None, False)
    if since is None:
        return False, None, False
    try:
        run1 = cron.next_after_utc(since, tz)
        run2 = cron.next_after_utc(run1, tz)
        margin = min(timedelta(hours=6), max(timedelta(minutes=5), (run2 - run1) / 6))
        # A run due shortly after a good backup, for example one started by hand, was not missed.
        run2 = cron.next_after_utc(cron.next_after_utc(since + margin, tz), tz)
    except CronError:
        return False, None, False
    return now > run2 + margin, since, had_success


def one_shot_age_notice(scheduled: Mapping[str, Any] | None, archive: Mapping[str, Any] | None = None, *, now: datetime | None = None) -> str | None:
    full_schedule = archive.get("full_schedule") if isinstance(archive, Mapping) else None
    last_ok = parse_utc(scheduled.get("last_success_at")) if isinstance(scheduled, Mapping) else None
    if last_ok is None or (isinstance(full_schedule, Mapping) and full_schedule.get("enabled") is True):
        return None
    seconds = max(0, int(((now or datetime.now(timezone.utc)).astimezone(timezone.utc) - last_ok).total_seconds()))
    age = (
        f"{seconds // 86400} {'day' if seconds // 86400 == 1 else 'days'} ago" if seconds >= 86400
        else f"{seconds // 3600} {'hour' if seconds // 3600 == 1 else 'hours'} ago" if seconds >= 3600
        else "less than an hour ago"
    )
    return f"Last one-shot full backup succeeded {age} ({last_ok:%Y-%m-%d %H:%M} UTC); its schedule is managed outside this app."


def evaluate_backup_health(
    *, archive: dict[str, Any] | None, scheduled: dict[str, Any] | None,
    archive_expected: bool, scheduled_expected: bool,
    now: datetime | None = None, restore_paused: bool = False, cleanup_problem: str | None = None,
) -> list[BackupFinding]:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    findings: list[BackupFinding] = []
    if archive_expected and not archive_status_valid(archive):
        findings.append(BackupFinding("missing_archive_status", "warning", MISSING_ARCHIVE_REPORT))
    if scheduled_expected and scheduled is None:
        findings.append(BackupFinding("missing_scheduled_status", "warning", MISSING_SCHEDULED_REPORT))

    own_run_at = None
    if isinstance(archive, dict):
        classes = archive.get("classes") if isinstance(archive.get("classes"), dict) else {}
        full_schedule = archive.get("full_schedule")
        full_disabled = isinstance(full_schedule, dict) and full_schedule.get("enabled") is False
        full_run = classes.get("full")
        own_run_at = parse_utc(full_run.get("at")) if isinstance(full_run, dict) and full_run.get("ok") is False else None
        disabled = {"full": full_disabled, "config": archive.get("config_enabled") is False}
        for backup_class in ("config", "full"):
            run = classes.get(backup_class)
            if not disabled[backup_class] and isinstance(run, dict) and run.get("ok") is False:
                findings.append(BackupFinding("class_failed", "error", f"{backup_class.capitalize()} backup failed: {short_detail(run.get('detail'))}"))
        if not full_disabled and isinstance(full_run, dict) and full_run.get("ok") is True:
            unreadable = full_run.get("unreadable")
            omitted = [label for k, label in KEY_LABELS.items() if isinstance(unreadable, list) and k in unreadable]
            if omitted:
                findings.append(BackupFinding("keys_unreadable", "warning", f"Not backed up: {', '.join(omitted)}. Check file access."))
        if not restore_paused:
            is_late, since, had_success = late_full_backup(full_schedule, current)
            if is_late and since is not None:
                lead = f"last successful full backup was {since:%Y-%m-%d %H:%M} UTC" if had_success else f"no successful full backup since {since:%Y-%m-%d %H:%M} UTC"
                findings.append(BackupFinding("class_late", "warning", f"Full backup is late: {lead}. Check that the backup scheduler is running, or start a full backup in Admin."))
        targets = archive.get("targets") if isinstance(archive.get("targets"), dict) else {}
        for target_id in sorted(targets):
            run = targets[target_id]
            if isinstance(run, dict) and run.get("ok") is False:
                findings.append(BackupFinding("target_degraded", "error", f"Backup target {short_detail(run.get('label') or target_id)} degraded: {short_detail(run.get('detail'))}"))
        grooming = archive.get("grooming")
        if isinstance(grooming, dict) and grooming.get("ok") is False:
            findings.append(BackupFinding("grooming_stopped", "error", f"Backup grooming stopped: {short_detail(grooming.get('detail'))}"))
        lost = archive.get("lost_history") if not restore_paused else None
        if isinstance(lost, dict):
            from history_service.lost_history import describe

            findings.append(BackupFinding("lost_history", "error", describe(lost)))
        elif not restore_paused and archive.get("no_usable_history") is True:
            findings.append(BackupFinding("no_usable_history", "error", NO_USABLE_HISTORY_MESSAGE))
        elif not restore_paused and isinstance(dates := archive.get("damaged_recent_full"), list) and any(
            (made := parse_utc(date)) and timedelta(0) <= current - made <= timedelta(days=1) for date in dates
        ):
            findings.append(BackupFinding("damaged_recent_full", "warning", "A recent full backup failed its check."))

    error_code = scheduled.get("last_error_code") if isinstance(scheduled, dict) else None
    # The scheduler's full class and the one-shot job write the same file, each run with its
    # start time. The scheduler's own failure is reported above, or ended by switching it off.
    failed_at = parse_utc(scheduled.get("last_failure_at")) if isinstance(scheduled, dict) else None
    own = own_run_at is not None and failed_at is not None and abs(failed_at - own_run_at) <= timedelta(minutes=2)
    if error_code == "BackupDiskNotMounted":
        from history_service.backup_archive.target_disk import BackupDiskNotMounted
        error_code = BackupDiskNotMounted.job_message
    if isinstance(error_code, str) and error_code and not own:
        findings.append(BackupFinding("scheduled_failed", "error", f"Scheduled full backup failed: {short_detail(error_code)}"))
    if cleanup_problem:
        findings.append(BackupFinding("scheduled_cleanup_failed", "warning", f"Older scheduled full backups could not be cleaned up: {short_detail(cleanup_problem)}"))
    return findings


def status_file_summary(
    *, archive_path: str | Path | None, scheduled_path: str | Path | None,
    scheduler_full: Mapping[str, Any] | None, restore_paused: bool,
) -> tuple[list[str], list[str], str | None]:
    from history_service.backup_scheduler.service import read_archive_status
    from history_service.scheduled_backup import read_scheduled_backup_status
    from history_service.scheduled_rotation import cleanup_problem

    archive = read_archive_status(archive_path) if archive_path else None
    if archive is None and scheduler_full:
        # A scheduler that answers says itself what its last run was; the shared file may hold the same one.
        run = scheduler_full.get("last_run")
        archive = {"classes": {"full": run} if isinstance(run, dict) else {}, "full_schedule": {"enabled": bool(scheduler_full.get("enabled"))}}
    scheduled = read_scheduled_backup_status(scheduled_path) if scheduled_path else None
    findings = evaluate_backup_health(
        archive=archive, scheduled=scheduled, archive_expected=False, scheduled_expected=bool(scheduled_path), restore_paused=restore_paused,
        cleanup_problem=cleanup_problem(scheduled_path, scheduled) if scheduled_path else None,
    )
    warnings = [f.message for f in findings if f.code != "lost_history" and f.tone == "warning"]
    problems = [f.message for f in findings if f.code != "lost_history" and f.tone != "warning"]
    age_note = one_shot_age_notice(scheduled, archive)
    return warnings, problems, age_note
