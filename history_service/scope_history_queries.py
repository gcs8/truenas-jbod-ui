"""Single-statement SQL builders for unsegmented `HistoryStore.list_scope_history`.

Each builder selects between two single-statement execution plans:

1. **Per-slot `UNION ALL` fast path** (for dense tables within compound-SELECT
   and bind-variable caps): seeks directly on the composite
   `(system_id, enclosure_key, slot, ...)` indexes with `LIMIT limit + 1` per
   arm (no per-arm `COUNT(*) OVER ()` window or outer sort temp B-tree).
   Callers strip the optional `(limit + 1)`-th overflow sentinel in Python to
   record `"truncated"` vs `"complete"` coverage.
   Note on tie-breaking: `idx_slot_events_scope` and `idx_metric_samples_scope`
   end with `observed_at DESC` (implicit `rowid ASC`), while exact parity
   requires `ORDER BY observed_at DESC, id DESC`. SQLite therefore keeps one
   bounded `USE TEMP B-TREE FOR LAST TERM OF ORDER BY` per event/sample arm:
   distinct timestamps stop after `limit + 1` index entries, while an
   identical-timestamp tie group scans the tie group to select the highest IDs.
   `metric_rollups` arms order by `bucket_start DESC` (matching
   `idx_metric_rollups_scope` directly) with zero temp B-trees; counter-metric
   batches are ordered by `observed_at DESC` in Python per slot.

2. **Windowed `ROW_NUMBER()` path** (for sparse tables, scopes above
   `SCOPE_HISTORY_UNION_MAX_SLOTS`, or queries that would exceed
   `SCOPE_HISTORY_MAX_SQL_VARIABLES`): uses `json_each(?)` so slot lists and
   rollup quota tables bind as single JSON parameters regardless of scope size
   (up to `MAX_TARGETS = 16,384` slots without approaching SQLite's 999-variable
   default). Avoiding hundreds of `UNION ALL` arms on sparse tables avoids
   SQLite's `O(N_arms)` query-compilation overhead on fresh connections.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

# Stay 100 terms below SQLite's default SQLITE_MAX_COMPOUND_SELECT (500) while
# covering dense 347-bay modeled enclosures on the UNION ALL fast path.
SCOPE_HISTORY_UNION_MAX_SLOTS = 400

# Stay well below SQLite's conservative default SQLITE_MAX_VARIABLE_NUMBER (999)
# across every generated query (both UNION ALL and ROW_NUMBER paths).
SCOPE_HISTORY_MAX_SQL_VARIABLES = 900

# Only compile per-slot UNION ALL arms when the table is dense enough for
# index-bounded per-slot seeks to beat SQLite's O(N_arms) compile cost.
SCOPE_HISTORY_UNION_MIN_TABLE_ROWS = 2000
SCOPE_HISTORY_UNION_MIN_ROWS_PER_SLOT = 64


def _indent_sql(sql: str, levels: int) -> str:
    prefix = "    " * levels
    return "\n".join(f"{prefix}{line}" if line else "" for line in sql.splitlines())


def _compact_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


_SCOPE_COUNT_TABLES = frozenset({"slot_events", "metric_samples", "metric_rollups"})


def min_rows_for_union_all(arm_count: int, row_limit: int) -> int:
    """Minimum scope-local rows required for per-slot `UNION ALL` to beat `ROW_NUMBER()`."""

    return max(
        SCOPE_HISTORY_UNION_MIN_TABLE_ROWS,
        arm_count * max(row_limit + 1, SCOPE_HISTORY_UNION_MIN_ROWS_PER_SLOT),
    )


def scope_density_probe_limits(
    slot_count: int,
    *,
    event_limit: int,
    metric_limits: Mapping[str, int],
) -> dict[str, int] | None:
    """Row counts at which each table of a scope is dense, or None above the slot cap."""

    if not 1 <= slot_count <= SCOPE_HISTORY_UNION_MAX_SLOTS:
        return None
    limits: dict[str, int] = {}
    if event_limit > 0:
        limits["slot_events"] = min_rows_for_union_all(slot_count, event_limit)
    for metric_name, limit in metric_limits.items():
        threshold = min_rows_for_union_all(slot_count, limit)
        limits[f"metric_samples:{metric_name}"] = threshold
        limits[f"metric_rollups:{metric_name}"] = threshold
    return limits


def should_use_union_all(
    arm_count: int,
    row_limit: int,
    *,
    table_row_count: int | None = None,
    max_union_slots: int | None = None,
) -> bool:
    """Return True when the per-slot `UNION ALL` plan is bounded and worthwhile."""

    union_cap = SCOPE_HISTORY_UNION_MAX_SLOTS if max_union_slots is None else max_union_slots
    if not (1 <= arm_count <= union_cap):
        return False
    if table_row_count is None:
        return True
    return table_row_count >= min_rows_for_union_all(arm_count, row_limit)


def _fallback_scope_where(
    system_id: str,
    enclosure_key: str,
    slot_numbers: Sequence[int],
) -> tuple[list[str], list[Any]]:
    where_clauses = ["system_id = ?", "enclosure_key = ?"]
    parameters: list[Any] = [system_id, enclosure_key]
    if slot_numbers:
        where_clauses.append("slot IN (SELECT value FROM json_each(?))")
        parameters.append(_compact_json(list(slot_numbers)))
    return where_clauses, parameters


def build_scope_coverage_query(
    system_id: str,
    enclosure_key: str,
    *,
    slot_numbers: Sequence[int],
    metric_names: Sequence[str],
    since: str | None,
    include_observations: bool,
    scope_count_limits: dict[str, int] | None = None,
) -> tuple[str, list[Any]]:
    """Return `(sql, parameters)` for bounded rollup-presence, observations, and scope-local density probes."""

    where_clauses, parameters = _fallback_scope_where(system_id, enclosure_key, slot_numbers)
    rollup_where = [*where_clauses]
    rollup_parameters = [*parameters]
    if since:
        rollup_where.append("bucket_start >= ?")
        rollup_parameters.append(since)
    rollup_where.append(f"metric_name IN ({', '.join('?' for _ in metric_names)})")
    rollup_parameters.extend(metric_names)
    sql = (
        f"SELECT slot, metric_name, NULL AS markers FROM metric_rollups WHERE {' AND '.join(rollup_where)} "
        "GROUP BY slot, metric_name"
    )
    if include_observations:
        sql += (
            " UNION ALL SELECT slot, NULL, metric_observations_json FROM slot_state_current "
            f"WHERE {' AND '.join(where_clauses)} AND metric_observations_json != '{{}}'"
        )
        rollup_parameters.extend(parameters)
    if scope_count_limits and slot_numbers:
        slots_json = _compact_json(list(slot_numbers))
        for probe_key, probe_limit in scope_count_limits.items():
            if probe_limit <= 0:
                continue
            table_name, sep, metric_name = probe_key.partition(":")
            if table_name not in _SCOPE_COUNT_TABLES:
                continue
            probe_where = [
                "t.system_id = ?",
                "t.enclosure_key = ?",
                "t.slot = slots.value",
            ]
            probe_params: list[Any] = [
                f"{probe_key}=dense",
                slots_json,
                system_id,
                enclosure_key,
            ]
            if sep:
                if table_name == "slot_events":
                    continue
                probe_where.append("t.metric_name = ?")
                probe_params.append(metric_name)
            if since:
                time_column = "t.bucket_start" if table_name == "metric_rollups" else "t.observed_at"
                probe_where.append(f"{time_column} >= ?")
                probe_params.append(since)
            probe_params.append(int(probe_limit) - 1)
            sql += (
                f" UNION ALL SELECT -1, NULL, ? WHERE EXISTS ("
                f"SELECT 1 FROM json_each(?) AS slots CROSS JOIN main.{table_name} AS t "
                f"WHERE {' AND '.join(probe_where)} LIMIT 1 OFFSET ?)"
            )
            rollup_parameters.extend(probe_params)
    return sql, rollup_parameters


def build_scope_events_query(
    system_id: str,
    enclosure_key: str,
    *,
    slot_numbers: Sequence[int],
    event_limit: int,
    since: str | None,
    table_row_count: int | None = None,
    max_union_slots: int | None = None,
) -> tuple[str, dict[str, Any] | list[Any]]:
    """Return `(sql, parameters)` for bounded per-slot `slot_events` reads.

    On the dense `UNION ALL` fast path, each slot arm fetches at most
    `event_limit + 1` rows without a `COUNT(*) OVER ()` window; callers inspect
    the optional overflow sentinel in Python and retain at most `event_limit`
    rows. On the `ROW_NUMBER()` path, `COUNT(*) OVER (PARTITION BY slot)` runs
    on at most `event_limit + 1` rows per slot and strips the sentinel in SQL.
    """

    ordered_slots = sorted({int(slot) for slot in slot_numbers})
    if should_use_union_all(
        len(ordered_slots),
        event_limit,
        table_row_count=table_row_count,
        max_union_slots=max_union_slots,
    ):
        parameters: dict[str, Any] = {
            "system_id": system_id,
            "enclosure_key": enclosure_key,
            "sentinel_limit": event_limit + 1,
        }
        if since:
            parameters["since"] = since
        for index, slot in enumerate(ordered_slots):
            parameters[f"slot_{index}"] = slot
        if len(parameters) <= SCOPE_HISTORY_MAX_SQL_VARIABLES:
            since_clause = "\n      AND observed_at >= :since" if since else ""
            arms = [
                f"""SELECT * FROM (
    SELECT *
    FROM slot_events
    WHERE system_id = :system_id
      AND enclosure_key = :enclosure_key
      AND slot = :slot_{index}{since_clause}
    ORDER BY observed_at DESC, id DESC
    LIMIT :sentinel_limit
)"""
                for index in range(len(ordered_slots))
            ]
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
    table_row_count: int | None = None,
    max_union_slots: int | None = None,
) -> tuple[str, dict[str, Any] | list[Any]]:
    """Return `(sql, parameters)` for bounded per-slot `metric_samples` reads."""

    ordered_slots = sorted({int(slot) for slot in slot_numbers})
    if should_use_union_all(
        len(ordered_slots),
        limit,
        table_row_count=table_row_count,
        max_union_slots=max_union_slots,
    ):
        parameters: dict[str, Any] = {
            "system_id": system_id,
            "enclosure_key": enclosure_key,
            "metric_name": metric_name,
            "sentinel_limit": limit + 1,
        }
        if since:
            parameters["since"] = since
        for index, slot in enumerate(ordered_slots):
            parameters[f"slot_{index}"] = slot
        if len(parameters) <= SCOPE_HISTORY_MAX_SQL_VARIABLES:
            since_clause = "\n      AND observed_at >= :since" if since else ""
            arms = [
                f"""SELECT * FROM (
    SELECT *
    FROM metric_samples
    WHERE system_id = :system_id
      AND enclosure_key = :enclosure_key
      AND slot = :slot_{index}
      AND metric_name = :metric_name{since_clause}
    ORDER BY observed_at DESC, id DESC
    LIMIT :sentinel_limit
)"""
                for index in range(len(ordered_slots))
            ]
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
    table_row_count: int | None = None,
    max_union_slots: int | None = None,
) -> tuple[str, dict[str, Any] | list[Any]]:
    """Return `(sql, parameters)` for bounded per-slot `metric_rollups` reads.

    On the dense `UNION ALL` fast path, distinct `LIMIT` and `boundary` values
    are deduplicated across arms and capped at `SCOPE_HISTORY_MAX_SQL_VARIABLES`.
    Each arm reads directly from `idx_metric_rollups_scope` in `bucket_start
    DESC` order with zero temp B-trees (no outer `ORDER BY`); callers sort
    counter-metric rollup batches per slot by `observed_at DESC` in Python.
    On the `ROW_NUMBER()` fallback path, both the slot filter and quota table
    bind via `json_each(?)` so arbitrarily large scopes stay under 10 SQL
    variables.
    """

    normalized_quotas = sorted(
        ((int(slot), int(remaining), boundary) for slot, remaining, boundary in quotas),
        key=lambda item: item[0],
    )
    max_remaining = max((remaining for _, remaining, _ in normalized_quotas), default=0)
    if should_use_union_all(
        len(normalized_quotas),
        max_remaining,
        table_row_count=table_row_count,
        max_union_slots=max_union_slots,
    ):
        boundary_column = "last_observed_at" if metric_name in counter_metrics else "bucket_start"
        union_parameters: dict[str, Any] = {
            "system_id": system_id,
            "enclosure_key": enclosure_key,
            "metric_name": metric_name,
            "bucket_seconds": bucket_seconds,
        }
        if since is not None:
            union_parameters["since"] = since
        limit_param_names: dict[int, str] = {}
        boundary_param_names: dict[str, str] = {}
        arms: list[str] = []
        within_var_budget = True
        for index, (slot, remaining, boundary) in enumerate(normalized_quotas):
            slot_param = f"slot_{index}"
            union_parameters[slot_param] = slot
            limit_param = limit_param_names.get(remaining)
            if limit_param is None:
                limit_param = f"limit_{len(limit_param_names)}"
                limit_param_names[remaining] = limit_param
                union_parameters[limit_param] = remaining
            arm_clauses = [
                "system_id = :system_id",
                "enclosure_key = :enclosure_key",
                f"slot = :{slot_param}",
                "metric_name = :metric_name",
                "bucket_seconds = :bucket_seconds",
            ]
            if since is not None:
                arm_clauses.append("bucket_start >= :since")
            if boundary is not None:
                boundary_param = boundary_param_names.get(boundary)
                if boundary_param is None:
                    boundary_param = f"boundary_{len(boundary_param_names)}"
                    boundary_param_names[boundary] = boundary_param
                    union_parameters[boundary_param] = boundary
                arm_clauses.append(f"{boundary_column} < :{boundary_param}")
            if len(union_parameters) > SCOPE_HISTORY_MAX_SQL_VARIABLES:
                within_var_budget = False
                break
            arms.append(
                f"""SELECT * FROM (
    SELECT
{_indent_sql(projection_sql, 1)}
    FROM metric_rollups
    WHERE {' AND '.join(arm_clauses)}
    ORDER BY bucket_start DESC
    LIMIT :{limit_param}
)"""
            )
        if within_var_budget:
            return "\nUNION ALL\n".join(arms), union_parameters

    counter_metrics_sql = ", ".join(f"'{name}'" for name in counter_metrics)
    quotas_json = _compact_json([[slot, remaining, boundary] for slot, remaining, boundary in normalized_quotas])
    rollup_where = [
        "metric_rollups.system_id = ?",
        "metric_rollups.enclosure_key = ?",
        "metric_rollups.slot = quotas.slot_number",
        "metric_rollups.metric_name = ?",
        "metric_rollups.bucket_seconds = ?",
        "(quotas.boundary IS NULL OR CASE"
        f" WHEN metric_rollups.metric_name IN ({counter_metrics_sql})"
        " THEN metric_rollups.last_observed_at ELSE metric_rollups.bucket_start END < quotas.boundary)",
    ]
    rollup_parameters: list[Any] = [
        quotas_json,
        system_id,
        enclosure_key,
        metric_name,
        bucket_seconds,
    ]
    if since is not None:
        rollup_where.append("metric_rollups.bucket_start >= ?")
        rollup_parameters.append(since)
    sql = f"""
    WITH quotas AS (
        SELECT
            CAST(json_extract(value, '$[0]') AS INTEGER) AS slot_number,
            CAST(json_extract(value, '$[1]') AS INTEGER) AS remaining,
            json_extract(value, '$[2]') AS boundary
        FROM json_each(?)
    )
    SELECT *
    FROM (
        SELECT
{_indent_sql(projection_sql, 2)},
            quotas.remaining AS remaining,
            ROW_NUMBER() OVER (
                PARTITION BY metric_rollups.slot, metric_rollups.metric_name
                ORDER BY metric_rollups.bucket_start DESC
            ) AS row_number
        FROM quotas
        CROSS JOIN metric_rollups
        WHERE {' AND '.join(rollup_where)}
    )
    WHERE row_number <= remaining
    ORDER BY slot, observed_at DESC
    """
    return sql, rollup_parameters
