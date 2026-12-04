"""Single-statement SQL builders for unsegmented `HistoryStore.list_scope_history`.

Each builder prefers a per-slot `UNION ALL` query so SQLite seeks directly on
the `(system_id, enclosure_key, slot, ...)` composite indexes and stops after
`limit + 1` rows per slot instead of scanning every matching row in a
`ROW_NUMBER() OVER (PARTITION BY ...)` window.

SQLite caps compound `SELECT` statements at `SQLITE_MAX_COMPOUND_SELECT`
(default 500). Scopes above `SCOPE_HISTORY_UNION_MAX_SLOTS` fall back cleanly
to the single-statement windowed `ROW_NUMBER()` query so large requests still
run in one `SELECT` without hitting compound-select limits.
"""

from __future__ import annotations

from typing import Any, Sequence

# Stay 100 terms below SQLite's default SQLITE_MAX_COMPOUND_SELECT (500) while
# covering large modeled enclosures (up to 347 bays) on the UNION ALL fast path.
SCOPE_HISTORY_UNION_MAX_SLOTS = 400


def _indent_sql(sql: str, levels: int) -> str:
    prefix = "    " * levels
    return "\n".join(f"{prefix}{line}" if line else "" for line in sql.splitlines())


def _fallback_scope_where(
    system_id: str,
    enclosure_key: str,
    slot_numbers: Sequence[int],
) -> tuple[list[str], list[Any]]:
    where_clauses = ["system_id = ?", "enclosure_key = ?"]
    parameters: list[Any] = [system_id, enclosure_key]
    if slot_numbers:
        placeholders = ", ".join("?" for _ in slot_numbers)
        where_clauses.append(f"slot IN ({placeholders})")
        parameters.extend(slot_numbers)
    return where_clauses, parameters


def build_scope_events_query(
    system_id: str,
    enclosure_key: str,
    *,
    slot_numbers: Sequence[int],
    event_limit: int,
    since: str | None,
    max_union_slots: int | None = None,
) -> tuple[str, dict[str, Any] | list[Any]]:
    """Return `(sql, parameters)` for bounded per-slot `slot_events` reads.

    Each non-empty slot evaluates `COUNT(*) OVER ()` on at most
    `event_limit + 1` rows (the returned rows plus one overflow sentinel) and
    strips the sentinel in SQL via `LIMIT` before rows are hydrated in Python.
    """

    ordered_slots = sorted({int(slot) for slot in slot_numbers})
    union_cap = SCOPE_HISTORY_UNION_MAX_SLOTS if max_union_slots is None else max_union_slots
    if 1 <= len(ordered_slots) <= union_cap:
        since_clause = "\n          AND observed_at >= :since" if since else ""
        arms = [
            f"""SELECT * FROM (
    SELECT *, COUNT(*) OVER () AS bounded_count
    FROM (
        SELECT *
        FROM slot_events
        WHERE system_id = :system_id
          AND enclosure_key = :enclosure_key
          AND slot = :slot_{index}{since_clause}
        ORDER BY observed_at DESC, id DESC
        LIMIT :sentinel_limit
    )
    ORDER BY observed_at DESC, id DESC
    LIMIT :row_limit
)"""
            for index in range(len(ordered_slots))
        ]
        parameters: dict[str, Any] = {
            "system_id": system_id,
            "enclosure_key": enclosure_key,
            "sentinel_limit": event_limit + 1,
            "row_limit": event_limit,
        }
        if since:
            parameters["since"] = since
        for index, slot in enumerate(ordered_slots):
            parameters[f"slot_{index}"] = slot
        return "\nUNION ALL\n".join(arms), parameters

    where_clauses, fallback_parameters = _fallback_scope_where(
        system_id,
        enclosure_key,
        ordered_slots,
    )
    if since:
        where_clauses.append("observed_at >= ?")
        fallback_parameters.append(since)
    sql = f"""
    SELECT *
    FROM (
        SELECT *, COUNT(*) OVER (PARTITION BY slot) AS bounded_count
        FROM (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY slot
                ORDER BY observed_at DESC, id DESC
            ) AS row_number
            FROM slot_events
            WHERE {' AND '.join(where_clauses)}
        )
        WHERE row_number <= ?
    )
    WHERE row_number <= ?
    ORDER BY slot, observed_at DESC, id DESC
    """
    return sql, [*fallback_parameters, event_limit + 1, event_limit]


def build_scope_metric_samples_query(
    system_id: str,
    enclosure_key: str,
    *,
    slot_numbers: Sequence[int],
    metric_name: str,
    limit: int,
    since: str | None,
    max_union_slots: int | None = None,
) -> tuple[str, dict[str, Any] | list[Any]]:
    """Return `(sql, parameters)` for bounded per-slot `metric_samples` reads."""

    ordered_slots = sorted({int(slot) for slot in slot_numbers})
    union_cap = SCOPE_HISTORY_UNION_MAX_SLOTS if max_union_slots is None else max_union_slots
    if 1 <= len(ordered_slots) <= union_cap:
        since_clause = "\n          AND observed_at >= :since" if since else ""
        arms = [
            f"""SELECT * FROM (
    SELECT *, COUNT(*) OVER () AS bounded_count
    FROM (
        SELECT *
        FROM metric_samples
        WHERE system_id = :system_id
          AND enclosure_key = :enclosure_key
          AND slot = :slot_{index}
          AND metric_name = :metric_name{since_clause}
        ORDER BY observed_at DESC, id DESC
        LIMIT :sentinel_limit
    )
    ORDER BY observed_at DESC, id DESC
    LIMIT :row_limit
)"""
            for index in range(len(ordered_slots))
        ]
        parameters: dict[str, Any] = {
            "system_id": system_id,
            "enclosure_key": enclosure_key,
            "metric_name": metric_name,
            "sentinel_limit": limit + 1,
            "row_limit": limit,
        }
        if since:
            parameters["since"] = since
        for index, slot in enumerate(ordered_slots):
            parameters[f"slot_{index}"] = slot
        return "\nUNION ALL\n".join(arms), parameters

    where_clauses, fallback_parameters = _fallback_scope_where(
        system_id,
        enclosure_key,
        ordered_slots,
    )
    where_clauses.append("metric_name = ?")
    fallback_parameters.append(metric_name)
    if since:
        where_clauses.append("observed_at >= ?")
        fallback_parameters.append(since)
    sql = f"""
    SELECT *
    FROM (
        SELECT *, COUNT(*) OVER (PARTITION BY slot, metric_name) AS bounded_count
        FROM (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY slot, metric_name
                ORDER BY observed_at DESC, id DESC
            ) AS row_number
            FROM metric_samples
            WHERE {' AND '.join(where_clauses)}
        )
        WHERE row_number <= ?
    )
    WHERE row_number <= ?
    ORDER BY slot, observed_at DESC, id DESC
    """
    return sql, [*fallback_parameters, limit + 1, limit]


def build_scope_metric_rollups_query(
    system_id: str,
    enclosure_key: str,
    *,
    quotas: Sequence[tuple[int, int, str | None]],
    metric_name: str,
    bucket_seconds: int,
    since: str | None,
    projection_sql: str,
    counter_metrics: Sequence[str],
    where_clauses: Sequence[str],
    parameters: Sequence[Any],
    max_union_slots: int | None = None,
) -> tuple[str, dict[str, Any] | list[Any]]:
    """Return `(sql, parameters)` for bounded per-slot `metric_rollups` reads."""

    union_cap = SCOPE_HISTORY_UNION_MAX_SLOTS if max_union_slots is None else max_union_slots
    if 1 <= len(quotas) <= union_cap:
        boundary_column = "last_observed_at" if metric_name in counter_metrics else "bucket_start"
        union_parameters: dict[str, Any] = {
            "system_id": system_id,
            "enclosure_key": enclosure_key,
            "metric_name": metric_name,
            "bucket_seconds": bucket_seconds,
        }
        if since is not None:
            union_parameters["since"] = since
        arms: list[str] = []
        for index, (slot, remaining, boundary) in enumerate(quotas):
            arm_clauses = [
                "system_id = :system_id",
                "enclosure_key = :enclosure_key",
                f"slot = :slot_{index}",
                "metric_name = :metric_name",
                "bucket_seconds = :bucket_seconds",
            ]
            union_parameters[f"slot_{index}"] = slot
            union_parameters[f"limit_{index}"] = remaining
            if since is not None:
                arm_clauses.append("bucket_start >= :since")
            if boundary is not None:
                arm_clauses.append(f"{boundary_column} < :boundary_{index}")
                union_parameters[f"boundary_{index}"] = boundary
            arms.append(
                f"""SELECT * FROM (
    SELECT
{_indent_sql(projection_sql, 1)}
    FROM metric_rollups
    WHERE {' AND '.join(arm_clauses)}
    ORDER BY bucket_start DESC
    LIMIT :limit_{index}
)"""
            )
        union_sql = "\nUNION ALL\n".join(arms)
        sql = f"""SELECT *
FROM (
{union_sql}
)
ORDER BY slot, observed_at DESC"""
        return sql, union_parameters

    counter_metrics_sql = ", ".join(f"'{name}'" for name in counter_metrics)
    quota_values = ", ".join("(?, ?, ?)" for _ in quotas)
    quota_parameters = [value for quota in quotas for value in quota]
    rollup_where = [
        *where_clauses,
        "metric_name = ?",
        "bucket_seconds = ?",
        "(quotas.boundary IS NULL OR CASE"
        f" WHEN metric_name IN ({counter_metrics_sql})"
        " THEN last_observed_at ELSE bucket_start END < quotas.boundary)",
    ]
    rollup_parameters = [*quota_parameters, *parameters, metric_name, bucket_seconds]
    if since is not None:
        rollup_where.append("bucket_start >= ?")
        rollup_parameters.append(since)
    sql = f"""
    WITH quotas(slot_number, remaining, boundary) AS (
        VALUES {quota_values}
    )
    SELECT *
    FROM (
        SELECT
{_indent_sql(projection_sql, 2)},
            quotas.remaining AS remaining,
            ROW_NUMBER() OVER (
                PARTITION BY slot, metric_name
                ORDER BY bucket_start DESC
            ) AS row_number
        FROM metric_rollups
        JOIN quotas ON quotas.slot_number = metric_rollups.slot
        WHERE {' AND '.join(rollup_where)}
    )
    WHERE row_number <= remaining
    ORDER BY slot, observed_at DESC
    """
    return sql, rollup_parameters
