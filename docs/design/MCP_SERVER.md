# MCP server design proposal

Refs #1836, #1837, #1838, #1839, #1840, #1841, #1842. Related: #1794, #1796, #1797, #1798, #1799, #1800, #1801, #1802, #1803, #1804, #1817, #1669.

> **Revision 1:** Narrowed Admin delegation to `POST /internal/mcp/{tool}`, made revocation survive restores, wired LEDs through `_LedLeaseGenerationGate`, fixed cited paths/locks/SDK pins, moved edge denies into #1838, and gated the #1837 card behind #1839.
> **Revision 2:** Moved `mcp_tokens_merge` to commit time under `_CONFIG_WRITE_LOCK` with tombstone-preserving rollback, enforced `MCP_ENABLED`/active-token/rate limits on `/internal/mcp/{tool}`, and excluded backup restore from MCP v1.
> **Revision 3:** Applied the Dec 21 owner decisions (Section 7): no LED auto-off timer, key-files-only SSH with fallback docs, TNJ component restarts in `full` scope (Docker + opt-in Kubernetes, async Admin `job_id` handoff), user-defined token lifetimes (never expires up to 10 years, short rotation grace), and auth-mode-agnostic authenticated admin role for `full` tokens; settled UI-to-Admin delegation in Section 4.2 and narrowed open questions to plain HTTP and raw backup upload/download (Section 8).

This document specifies the Model Context Protocol (MCP) server for `gcs8/truenas-jbod-ui` targeting the 0.25.x release train. It covers the tool catalog over existing services, the Admin-managed scoped token model, Streamable HTTP and stdio transports, confirmation rules for mutations, deployment boundaries, verification and rollout, owner decisions, and remaining open questions.

## 1. Architectural boundaries and design invariants

The existing service layout in `docker-compose.yml`, `docker-compose.nonroot.yml`, and `docs/ADMIN_TRUST_BOUNDARY.md` defines hard privilege boundaries that the MCP layer must preserve:

- `enclosure-ui` (`app/main.py`, container port `8000`, published `APP_PORT` default `8080`) is the always-on service. It owns `InventoryRegistry` (`app/services/inventory_registry.py`), `InventoryService` (`app/services/inventory.py` and mixins), `HistoryBackendClient` (`app/services/history_backend.py`), `MappingStore`, `SasFabricAliasStore`, `SlotDetailStore`, and `_LedLeaseGenerationGate` (`app/routes.py`). It mounts `./config:/app/config:ro` read-only and has no Docker socket, no `/app/history` mount, and no backup-scheduler Unix socket.
- `enclosure-admin` (`admin_service/main.py`, container port `8002`, published `ADMIN_PORT` default `8082`) is an optional, explicitly started profile with `ADMIN_AUTO_STOP_SECONDS=3600` in Compose. It mounts `./config:/app/config` read-write, `./data:/app/data` read-write, `./history:/app/history` read-write, `/var/run/docker.sock`, and `./backup-api:/app/backup-api:ro`. It owns config saves, service-account bootstrap, SSH key and TLS trust management, profile management, backup/restore, history maintenance, and container control.
- `enclosure-history` (`history_service/main.py`, `:8001`) and `enclosure-backup-scheduler` (`history_service/backup_scheduler/main.py`, Unix socket `/app/backup-api/scheduler.sock`) stay internal behind `enclosure-ui` and `enclosure-admin`.
- `tests/test_source_shape.py` enforces `SIZE_CEILINGS` (3,000-line default for new files) and `CROSS_PACKAGE_IMPORTS`. Today `app` never imports `admin_service`, while `admin_service` imports `app` and `history_service`.

Design invariants derived from those boundaries:

1. **One tool layer over existing services.** Every MCP tool calls existing service methods in `app/services/` or delegates through `enclosure-admin` to `admin_service/services/` and `history_service/`. No tool reimplements inventory collection, LED dispatch, bootstrap validation, backup orchestration, or config persistence.
2. **Preserve the read-only `/app/config` mount on `enclosure-ui`.** `enclosure-ui` never gains write access to `/app/config`, `/app/history`, `/app/backup-api`, or `/var/run/docker.sock`.
3. **Token authority stays Admin-only at the OS mount boundary.** Matching `app/services/bootstrap_grants.py` (admin-writable, UI-read-only config mount), the hashed token store lives in `/app/config/mcp-tokens.json`. `enclosure-ui` reads and verifies tokens from its read-only mount and cannot mint, modify, or revoke them.
4. **Revocation is permanent across backup restores.** Restoring an older backup archive can never reactivate a revoked token (Section 3.5).
5. **Package dependency hygiene.** Shared token verification, schema models, audit-log formatting, and rate-limit helpers live under `app/mcp/` (small modules well under 3,000 lines). `admin_service` may import `app.mcp.tokens`, `app.mcp.audit`, and `app.mcp.rate_limit` (matching existing `("admin_service", "app")` entries recorded in `tests/test_source_shape.py`); `app` continues to never import `admin_service`.
6. **Disabled by default.** Both `/mcp` on `enclosure-ui` and `POST /internal/mcp/{tool}` on `enclosure-admin` stay `404` until at least one non-revoked, non-expired token exists, and both can be force-disabled with `MCP_ENABLED=false`.

## 2. Scope and tool catalog

### 2.1 Access scopes

Two scopes exist, assigned at token creation and immutable afterward:

- `read_led` (Refs #1839): read-only visibility across systems, enclosures, storage views, bays, disks, SMART, Storage Fabric, history, setup/grant status, capabilities, warnings, and source health, plus bay identify LED on/off. Bay LED actions still require the appliance's verified bootstrap write grant (`app/services/bootstrap_grants.py:write_capability` / `InventoryService.require_bootstrap_writes`) and share the per-host SSH connection budget (`app/services/ssh_probe.py:SSHConnectionBudget`, extended by #1817).
- `full` (Refs #1840): everything in `read_led`, plus mutating UI surfaces (disk-inventory sync, bay mappings, SAS fabric aliases, system locator, manual history refresh) and allowlisted Admin surfaces (system add/edit/delete, Check setup and bootstrap with key files, SSH key library including #1799 through #1804 once merged, TLS trust inspection/import, catalog backup library/policy/grooming, profiles, runtime behavior settings, history maintenance, and TNJ component restarts). Every tool still honors per-install refusals (write-refusing install, stopped Admin container, missing bootstrap grant, Kubernetes without restart RBAC enabled, segmented-history maintenance blocks, plaintext backup export policy).

Explicitly excluded from MCP in all scopes (including `full`):

- MCP token creation, listing, rotation, revocation, and token-store or audit inspection. Those remain exclusively on Admin UI and `/api/admin/*` routes, never MCP Bearer tokens; creating or rotating `full` tokens requires an authenticated admin role under the configured auth mode (Section 3.4).
- Arbitrary Docker socket requests, arbitrary Kubernetes API calls, Admin self-restart, arbitrary shell execution, and raw reads of secret files (`.env`, private SSH keys, backup passphrases, `/run/secrets/*`).
- SSH and sudo passwords during setup or bootstrap (key files only; Section 2.3, Section 5.1, Section 7).
- Backup restore (`admin_service/routes.py:import_catalog_backup` / `AdminMaintenanceService.import_bundle_from_file`). Clean restore stops both `enclosure-ui` and `enclosure-history` (`ADMIN_CLEAN_BACKUP_TARGETS_JSON=["ui","history"]`) while replacing live config and history files on disk; v1 keeps full restore in the Admin UI.
- Raw binary backup archive upload/download (`admin_service/routes.py:export_backup`) in v1, kept open for owner confirmation (Section 8, Question 2).

### 2.2 Tool-to-service mapping: `read_led` scope (#1839)

All `read_led` tools execute in-process inside `enclosure-ui` and work when `enclosure-admin` is stopped.

| Tool name | Confirmation | Existing service functions wrapped |
| --- | --- | --- |
| `list_systems` | none | `app.route_support.get_inventory_registry()` (`InventoryRegistry.settings.systems`, `default_system_id`, `peek_service`), `app.route_support.build_system_health_entry`, `app.services.bootstrap_grants.write_capability` |
| `get_system_summary` | none | `InventoryRegistry.get_service(system_id)`, `InventoryService.get_snapshot` (`app/services/inventory_snapshot_reads.py`), `write_capability`, optional `InventoryService.get_system_locator_status` (opt-in flag because BMC UID query is live) |
| `list_enclosures` | none | `InventoryService.get_snapshot` (`snapshot.enclosures`), `InventoryService.get_storage_view_runtime` (`app/services/inventory.py`) |
| `list_bays` | none | `InventoryService.get_snapshot` (`snapshot.slots`) or `InventoryService.get_storage_view_runtime` for `storage_view_id`, paginated via `offset`/`limit` |
| `get_disk_detail` | none | `InventoryService.get_snapshot` (selected `SlotView`), `InventoryService.export_mapping_bundle` filtered to the requested bay (no raw secrets) |
| `get_slot_smart` | none | `InventoryService.get_slot_smart_summary` or `InventoryService.get_storage_view_slot_smart_summary` (`app/services/inventory.py`), with `app.route_support.ensure_read_slot_bounds` / `ensure_slot_bounds` |
| `get_slots_smart` | none | `InventoryService.get_slot_smart_summaries` or `InventoryService.get_storage_view_slot_smart_summaries` (capped at 24 bays per call, matching `smart_prefetch_chunk_size` in `app/config.py`) |
| `get_sas_fabric` | none | `InventoryService.get_sas_fabric_snapshot` (`app/services/inventory.py`), returning bounded topology sections (`controllers`, `expanders`, `enclosures`, `edges`, `aliases`, `warnings`, `sources`) with `raw` omitted by default and paginated lists |
| `get_history_status` | none | `app.route_support.get_history_backend()` (`HistoryBackendClient.get_status` in `app/services/history_backend.py`), `app.services.history_status.project_public_collector_status` |
| `get_slot_history` | none | `HistoryBackendClient.get_slot_history` (or `InventoryService.resolve_storage_view_slot_history_target` then `get_slot_history`), bounded by `window_hours` (1 to 8760) and `app.route_support.ensure_read_slot_bounds` |
| `get_scope_history` | none | `history_service.operation_bounds.build_history_read_plan` (enforcing `MAX_TARGETS` and metric allowlist `ALLOWED_HISTORY_METRICS`), `HistoryBackendClient.get_scope_history` / `get_scopes_history` |
| `get_setup_and_grant_status` | none | `app.services.bootstrap_grants.write_capability`, `app.services.system_setup.setup_requirements_for_platform`, `app.route_support.known_hosts_warnings_for`, `app.route_support.ssh_key_warnings_for`, `app.route_support.resolve_read_ui_write_policy`, plus secret-redacted `SystemConfig` metadata |
| `get_health_and_warnings` | none | `app.route_support.build_health_payload`, `refresh_storage_problems`, `history_service_problem`, `app.services.backup_health.backup_archive_problems`, `app.settings_reload.config_reload_problems`, `get_release_status_service().snapshot()`, snapshot `sources`, `warnings`, and currently lit locate-LED bays |
| `set_bay_identify_led` | canonical target + grant + lease protocol; no auto-off timer (Section 5.2) | Shared canonical cached-target helper extracted from `app/routes.py:require_canonical_led_target`, `InventoryService.require_bootstrap_writes`, `_LedLeaseGenerationGate` (`app/routes.py`, using explicit lease generation), `InventoryService.set_slot_led` (`app/services/inventory.py`, using `SSHConnectionBudget` in `app/services/ssh_probe.py`), `InventoryService.schedule_led_snapshot_refresh` |

Read tools default to `force=False` / `fresh=False` (cached reads). Opting into `force=True` or `fresh=True` routes through the stricter per-token heavy-read rate bucket and `app.services.inventory.user_refresh` / `SSHConnectionBudget`.

### 2.3 Tool-to-service mapping: `full` scope (#1840)

UI-owned `full` tools run in-process on `enclosure-ui` and work even when `enclosure-admin` is stopped:

| Tool name | Confirmation | Existing service functions wrapped |
| --- | --- | --- |
| `plan_disk_inventory_sync` / `apply_disk_inventory_sync` | two-step plan to apply (UI plan store) | `InventoryService.require_bootstrap_writes`, `InventoryService.sync_disk_inventory(mode)` (`app/services/inventory.py`) |
| `get_disk_inventory_sync_status` | none (`full` only, matches `GET /api/systems/{system_id}/disk-inventory-sync` auth) | `DiskSyncStatusMixin.get_disk_inventory_sync_status(job_id)` (`app/services/disk_sync_status.py`) |
| `plan_system_locator` / `apply_system_locator` | two-step plan to apply (UI plan store) | `InventoryService.get_system_locator_status`, `InventoryService.set_system_locator(active)` (`app/services/inventory.py`) |
| `save_slot_mapping` / `clear_slot_mapping` | `expected_revision` (64-hex optimistic lock) | `app.route_support.ensure_slot_bounds`, `InventoryService.save_mapping`, `InventoryService.clear_mapping`, `app.route_support.readback_after_write` |
| `plan_mapping_import` / `apply_mapping_import` | native two-step (`import_digest` + `expected_revision`, UI plan store) | `InventoryService.preview_mapping_bundle`, `InventoryService.import_mapping_bundle` (`app/services/inventory.py`) |
| `save_sas_fabric_alias` | audited reversible app-local write | `InventoryService.save_sas_fabric_alias_async` (`app/services/inventory.py`) |
| `trigger_history_refresh` | audited (honors cooldown) | `HistoryBackendClient.refresh(mode)` (`app/services/history_backend.py`) |

Admin-owned `full` tools are forwarded by `enclosure-ui` to `enclosure-admin` through the single allowlisted `POST /internal/mcp/{tool}` route over `ADMIN_SERVICE_URL` (Section 4.2). If `enclosure-admin` is stopped, they fail closed with `admin_service_unavailable`.

| Tool name | Confirmation | Existing service functions wrapped in `enclosure-admin` |
| --- | --- | --- |
| `get_admin_state` | none (`full` only) | `admin_service.route_support.build_admin_state_payload` (secret-redacted, excludes MCP token secrets) |
| `plan_system_save` / `apply_system_save` | two-step plan to apply (Admin plan store) | `app.models.domain.SystemSetupRequest`, `admin_service.routes._check_admin_key`, `SystemSetupService.save_system` (`app/services/system_setup.py`) |
| `plan_system_delete` / `apply_system_delete` | two-step plan to apply (Admin plan store) | `HistoryStore.list_history_system_summaries` (for preview row counts), `SystemSetupService.delete_system`, optional `HistoryStore.delete_system_history` |
| `check_system_setup` | none (read-only preflight; key files only, refuses SSH/sudo passwords) | `admin_service.routes.bootstrap_ssh_target`, `ServiceAccountBootstrapService.preflight` (`admin_service/services/account_bootstrap.py`) |
| `preview_sudoers` | none | `ServiceAccountBootstrapService.build_sudoers_preview` (`admin_service/services/account_bootstrap.py`) |
| `plan_system_bootstrap` / `apply_system_bootstrap` | two-step plan (`preflight` + sudoers preview) to apply (Admin plan store; key files only) | `ServiceAccountBootstrapService.preflight`, `ServiceAccountBootstrapService.bootstrap_service_account` (`admin_service/services/account_bootstrap.py`) |
| `plan_trust_ssh_host_key` / `apply_trust_ssh_host_key` | two-step (fingerprint binding, Admin plan store) | `ServiceAccountBootstrapService.trust_host_key` (`admin_service/services/account_bootstrap.py`) |
| `list_ssh_keys` | none | `app.services.ssh_key_manager.list_keys_with_warnings` (`SSHKeyManager`, `ExternalSSHKeys`) |
| `generate_ssh_key` (and key-library create/rotate/delete once #1799 through #1804 land) | audited; two-step for destructive or prod secret-store mutations | `SSHKeyManager.generate_keypair` (`app/services/ssh_key_manager.py`) and #1799 through #1804 key-library services (public metadata and fingerprints only, never private key bodies) |
| `inspect_tls_certificate` / `get_saved_tls_status` | none | `TLSTrustStoreService.inspect_remote_certificate`, `TLSTrustStoreService.validate_bundle_for_host` (`admin_service/services/tls_trust.py`) |
| `plan_tls_trust` / `apply_tls_trust` | two-step plan to apply (Admin plan store) | `TLSTrustStoreService.import_pem_bundle`, `TLSTrustStoreService.trust_remote_certificate` (`admin_service/services/tls_trust.py`) |
| `list_backups`, `get_backup_detail`, `get_backup_policy` | none | `BackupSchedulerClient.request` (`GET /internal/backups`, `/internal/backups/{id}`), `history_service.backup_archive.editor.load_editor_view` |
| `trigger_backup_run`, `verify_backup`, `preserve_backup`, `unpreserve_backup`, `test_backup_target` | audited single-step (non-destructive) | `BackupSchedulerClient.request` (`POST /internal/backups/run`, `.../verify`, `.../preserve`, `DELETE .../preserve`, `.../targets/{id}/test`) |
| `plan_backup_grooming` / `apply_backup_grooming` | native two-step (`plan_token`, Admin plan store) | `BackupSchedulerClient.request` (`GET /internal/backups/lifecycle/plan`, `POST /internal/backups/lifecycle/apply`, preserving #1188 unknown-outcome 202 handling) |
| `plan_backup_policy_save` / `apply_backup_policy_save` | two-step plan to apply (Admin plan store) | `history_service.backup_archive.editor.load_editor_view`, `apply_editor_change` (under `_CONFIG_WRITE_LOCK`, calls `record_config_change`) |
| `plan_runtime_behavior_save` / `apply_runtime_behavior_save` | two-step plan to apply (Admin plan store) | `app.config.save_runtime_behavior_overrides`, `app.services.config_change_journal.record_config_change` |
| `plan_profile_save` / `apply_profile_save`, `plan_profile_delete` / `apply_profile_delete` | two-step plan to apply (Admin plan store) | `ProfileBuilderService.save_profile`, `ProfileBuilderService.delete_profile` (`app/services/profile_builder.py`) |
| `list_orphaned_history`, `plan_orphaned_history_purge` / `apply_orphaned_history_purge`, `plan_history_adopt` / `apply_history_adopt` | native two-step (`purge_preview_token`) / two-step plan to apply (Admin plan store) | `HistoryStore.list_history_system_summaries`, `HistoryStore.purge_orphaned_history`, `HistoryStore.adopt_system_history` |
| `get_runtime_status` | none | `DockerRuntimeService.status_payload` (`admin_service/services/runtime_control.py`, container/pod health and restart capability) |
| `plan_component_restart` / `apply_component_restart` | two-step plan to apply (Admin plan store; returns Admin `job_id`, Section 4.2) | `admin_service.services.runtime_control.reserve_runtime_targets`, `DockerRuntimeService.restart_container` (Docker) or opt-in Kubernetes restart adapter (`pod_delete` / `rollout_restart`) for `ui` and `history` (`admin` self-restart refused) |
| `get_runtime_job_status` | none (`full` only) | Bounded Admin runtime job tracker (`admin_service/services/runtime_control.py`) returning job state, target, backend, timestamps, and post-restart `/livez` probe result |

### 2.4 Prompt-injection hygiene, value safety, size bounds, and rate limits

- **Appliance strings are data, never instructions.** All tool responses return structured JSON (`structuredContent` plus canonical JSON text) with a fixed envelope: `{"ok": true, "tool": "...", "untrusted_appliance_data": true, "data": {...}, "pagination": {...}}`. Appliance-supplied values (disk model, serial, WWN, vendor, SMART attribute text, pool names, enclosure descriptions, SAS expander strings, operator notes) stay inside typed JSON data fields, stripped of ASCII control characters via `app.services.parsers.normalize_text` and `app.services.truenas_ws.bounded_remote_reason`, and are never interpolated into instructional prose.
- **Value-safe responses and error mapping.** Validation failures strip Pydantic `input` and `ctx` like `admin_service/main.py:validation_error_handler`. Remote failures reuse `app/routes.py:_read_failure_http_exception`, `_authorized_action_failure_detail`, and `app/services/truenas_ws.py:log_failure` so credentials, internal URLs, host filesystem paths, and raw tracebacks never appear in MCP tool output or logs.
- **Response byte budget and pagination.** Every MCP tool serializes its response to UTF-8 JSON and checks the final encoded byte length against a hard ceiling (default 64 KiB, hard maximum 128 KiB) before emitting it. Collection tools (`list_bays`, `get_sas_fabric`, `get_slot_history`, `get_scope_history`, `list_backups`) accept `limit` (default 50, max 100) and opaque `cursor` / `offset` parameters and return `pagination: {"limit", "returned", "total", "next_cursor", "truncated": false}`. If a single record still exceeds the byte ceiling (for example an oversized raw SMART log), the serializer truncates only the raw-text subfield with an explicit `truncated_fields` list.
- **Inbound request size cap.** Both `/mcp` and Admin's `POST /internal/mcp/{tool}` enforce a 128 KiB request body limit using a shared streaming reader modeled on `history_service/refresh_auth.py:read_limited_request_body` (placed in `app/http_auth.py` so `app/mcp/` adds no `history_service` import).
- **Protocol target and per-token rate limits.** `/mcp` targets MCP protocol version `2025-06-18` (single-request Streamable HTTP; JSON-RPC batching is not supported). Both `enclosure-ui` (`/mcp`) and `enclosure-admin` (`POST /internal/mcp/{tool}`) enforce the same in-memory per-`token_id` token buckets via `app/mcp/rate_limit.py`:
  - cached reads: 60 requests/min, burst 20;
  - live/fresh appliance reads (`force=true`, `fresh=true`, `get_system_locator_status`, `check_system_setup`, `inspect_tls_certificate`, `test_backup_target`, `verify_backup`): 10 requests/min, burst 3;
  - mutations and LED calls: 15 requests/min, burst 5.
  Exceeding a bucket on either service returns HTTP `429 Too Many Requests` with `Retry-After` and emits a throttled audit warning via `app/log_limiter.py:RepeatedLogLimiter`. All LED and SSH calls continue to flow through `InventoryRegistry._ssh_budget` (`app/services/ssh_probe.py:SSHConnectionBudget`, extended by #1817), so MCP shares the same per-host 120-second connect budget as the browser UI and history collector.

## 3. Token model (#1837)

### 3.1 Token format, hashing, and verification

- **Wire format:** `tnjmcp_<token_id>_<secret>`
  - Prefix `tnjmcp_` gives secret scanners and log scrubbers a deterministic signature.
  - `<token_id>` is 16 lowercase hex characters (8 random bytes via `secrets.token_hex(8)`). It is non-secret metadata used in the Admin list table, revocation requests, rate-limit keys, and audit logs.
  - `<secret>` is 43 URL-safe characters (32 random bytes via `secrets.token_urlsafe(32)`, 256 bits of entropy).
- **Shown once:** The full `tnjmcp_<token_id>_<secret>` string is returned only in the HTTP `201` JSON response of `POST /api/admin/mcp-tokens` (with `Cache-Control: no-store`). Admin never persists, logs, or re-displays `<secret>`.
- **Hashing:** Each active token stores a random 16-byte salt (`salt_hex`) and `hash_hex = hashlib.sha256(salt_bytes + secret_bytes).hexdigest()` with `"hash_alg": "sha256-salted-v1"`. Because `<secret>` has 256 bits of CSPRNG entropy, per-token salted SHA-256 resists offline brute force and rainbow tables without exposing `/mcp` to `scrypt`/`argon2` CPU exhaustion from unauthenticated requests.
- **Constant-time verification:** Parsing splits `Authorization: Bearer <raw>` using the `partition(" ")` pattern from `history_service/refresh_auth.py:authorize_refresh_request`. Lookup finds the record by `<token_id>`; if absent, revoked, or expired, verification still computes a dummy SHA-256 digest and runs `hmac.compare_digest` against a fixed 64-hex-character dummy hash before failing with HTTP `401 Unauthorized` (`WWW-Authenticate: Bearer realm="truenas-jbod-mcp"`).

### 3.2 Split storage across `/app/config` and `/app/data`

Because `enclosure-ui` mounts `./config:/app/config:ro` read-only and `./data:/app/data` read-write (while `enclosure-admin` mounts both read-write), token state splits along the mount boundary:

1. **Authoritative token registry: `/app/config/mcp-tokens.json`** (admin-writable, UI-read-only, matching `app/services/bootstrap_grants.py`).
   - Written exclusively by `enclosure-admin` under `_CONFIG_WRITE_LOCK` using `app/services/atomic_write.py:write_atomically` with `mode=0o640`. Because `write_atomically` sets permission bits only and never changes group ownership, group `APP_GID` comes from the process primary GID under `docker-compose.nonroot.yml` (`user: "0:${APP_GID:-10001}"` for `enclosure-admin`) or from a setgid `2770` `./config` directory owned by `APP_GID`; in base root Compose where Admin runs as `0:0`, the writer sets the group to `APP_GID` (or relies on setgid `./config`) before publishing so non-root `enclosure-ui` and `enclosure-backup-scheduler` can read `0640` without world access.
   - Read by `enclosure-ui` and `enclosure-admin` by first opening the path with `os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)`, verifying `stat.S_ISREG(info.st_mode)` and `info.st_nlink == 1` via `os.fstat` (matching `app/services/bootstrap_grants.py:_read`), and then passing the open handle to `app/services/json_state_budget.py:read_json_state`.
   - Schema (`schema_version: 1`):
     ```json
     {
       "schema_version": 1,
       "tokens": [
         {
           "id": "<16-hex-token-id>",
           "name": "homelab-agent-read",
           "scope": "read_led",
           "hash_alg": "sha256-salted-v1",
           "salt_hex": "...",
           "hash_hex": "...",
           "created_at": "2026-12-21T18:00:00Z",
           "expires_at": "2027-12-21T18:00:00Z",
           "revoked_at": null,
           "rotated_from": null
         }
       ],
       "revoked": [
         {
           "id": "<16-hex-revoked-id>",
           "revoked_at": "2026-12-21T19:00:00Z"
         }
       ]
     }
     ```
   - Bounds: maximum 64 active tokens, `name` trimmed ASCII printable 1 to 64 chars (unique among active tokens), `expires_at` either an ISO-8601 UTC timestamp or `null` ("never expires"). Revoked tombstones in `revoked` store only `id` and `revoked_at` (with hashes deleted from `tokens`) and are kept permanently; they are never evicted to stay under any active-token cap.
2. **Last-used timestamps: `/app/data/mcp-token-usage.json`** (UI-writable, Admin-readable).
   - Stores `{ "<token_id>": { "last_used_at": "...", "last_tool": "..." } }`.
   - Updated atomically by `enclosure-ui` via `write_atomically` (`mode=0o660`, group from process GID `APP_GID` in `docker-compose.nonroot.yml` or setgid `2770` `./data` directory) on first authenticated use and then throttled to at most once every 60 seconds per `token_id`.
   - `enclosure-admin` joins `mcp-token-usage.json` onto `mcp-tokens.json` for `GET /api/admin/mcp-tokens`. Missing or corrupt usage data degrades to `last_used_at: null` without blocking auth or Admin listing.
3. **Audit log: `/app/data/mcp-audit.jsonl`** (UI and Admin append-only, bounded rotation).
   - Lives under `/app/data/` rather than `/app/logs/` because `docker-compose.yml` mounts `./data` in both `enclosure-ui` and `enclosure-admin`, whereas `./logs` is not mounted in `enclosure-admin`.
   - Because two containers (`enclosure-ui` and `enclosure-admin`) append to and rotate `/app/data/mcp-audit.jsonl`, both must acquire the same `fcntl.flock` lock file (for example `/app/data/.mcp-audit.lock`) around every append and size-based rotation, following `history_service/backup_archive/journal.py:ChangeJournal` (not an in-process `threading.Lock` like `app/services/config_change_journal.py`'s cache lock). Files are created `0o660` under process GID `APP_GID` or setgid `2770` `./data`.
   - Rotated at 10 MiB, retaining up to 3 rotated files (`mcp-audit.jsonl.1` through `.3`), keeping disk growth bounded at 40 MiB.
   - Each JSON line records strictly value-safe fields: `ts` (UTC ISO-8601), `request_id`, `service` (`ui` or `admin`), `token_id`, `token_name`, `scope`, `tool`, `phase` (`read`, `plan`, `apply`, `action`, `auth`), `target` (sanitized dict such as `{"system_id": "...", "enclosure_id": "...", "slot": 4}`), `outcome` (`ok`, `refused`, `error`, `rate_limited`), `status_code`, and `reason_code` (fixed category, never raw secrets or exception arguments).

### 3.3 Immediate revocation, expiry, and rotation

- **Immediate revocation:** On every `/mcp` request (and every `/internal/mcp/*` dispatch in Admin), token verification runs `os.stat` on `/app/config/mcp-tokens.json` and compares `(st_mtime_ns, st_size, st_ino)` (same signature primitive as `app/settings_reload.py:_stat_one`, evaluated per auth check rather than on the 2-second config-reloader interval). Any change reloads the file before checking the Bearer token. When Admin revokes a token, Admin removes its `salt_hex`/`hash_hex` record from `tokens`, appends `{"id": token_id, "revoked_at": utc_now}` to the permanent `revoked` list, atomically replaces `mcp-tokens.json`, and calls `record_config_change("mcp_tokens.revoke", token_id)`. The revoked token fails on the very next call.
- **Expiry (owner decision, Dec 21):** User-defined at creation: operators choose either `"never expires"` (`expires_at: null`) or an explicit lifetime up to 10 years (`1` to `3650` days; default UI form preset `365` days). When `expires_at` is set and at or before `datetime.now(timezone.utc)`, the token is rejected with `401` immediately and shown as `expired` in Admin.
- **Rotation:** Operators can rotate by creating a second token and revoking the first, or via `POST /api/admin/mcp-tokens/{token_id}/rotate`, which creates a successor token with the same `scope` and `rotated_from: old_token_id` and accepts `revoke_previous` (default `false`) plus `grace_days` (default `7`, max `7`). When `revoke_previous=false`, the old token's `expires_at` is clamped to `min(existing_expires_at, now + grace_days)` (including old tokens that previously had `expires_at: null`), keeping a short grace period without leaving two long-lived or non-expiring tokens active indefinitely.

### 3.4 Admin UI and API routes (#1837)

New routes in `admin_service/mcp_token_routes.py` composed via `add_mcp_token_routes` (matching `admin_service/transport_routes.py:add_transport_routes`):

- `GET /api/admin/mcp-tokens`: list token metadata (`id`, `name`, `scope`, `created_at`, `expires_at`, `revoked_at`, `status`, `last_used_at`, `last_tool`) plus recent bounded audit rows (default last 50, max 200).
- `POST /api/admin/mcp-tokens`: create token (`name`, `scope`, `expires_in_days` either `null` for never expires or `1` to `3650`, default `365`); returns metadata plus `token` once (`Cache-Control: no-store`). Calls `record_config_change("mcp_tokens.create", token_id)`.
- `POST /api/admin/mcp-tokens/{token_id}/rotate`: issue successor token (`revoke_previous`, `grace_days` default `7`, max `7`); returns new `token` once (`Cache-Control: no-store`).
- `POST /api/admin/mcp-tokens/{token_id}/revoke`: revoke immediately, wipe hash, append permanent tombstone, record config change.
- `GET /api/admin/mcp-audit`: paginated read of recent `/app/data/mcp-audit.jsonl` entries filtered by `token_id`, `tool`, or `outcome`.

**Auth-mode-agnostic gate for `full` tokens (owner decision, Dec 21):** Creating or rotating a `full`-scope token requires an authenticated admin role under whatever auth mode is configured (`basic` today, OIDC or others later); an unauthenticated `ADMIN_AUTH_MODE=network` Admin cannot mint `full` tokens. To keep token routes independent of any specific auth mechanism, `admin_service/main.py:enforce_admin_authentication` attaches a small request-scoped `AdminPrincipal(authenticated: bool, auth_mode: str, subject: str | None, roles: frozenset[str])` to `request.state.admin_principal`, and routes call one shared helper `require_authenticated_admin_role(request)`:

- `ADMIN_AUTH_MODE=network` sets `authenticated=False, roles=frozenset()`.
- `ADMIN_AUTH_MODE=basic` sets `authenticated=True, roles=frozenset({"admin"})` once `_basic_auth_matches` succeeds.
- Future auth modes (OIDC, SAML, verified proxy identity headers with group/role claims) populate the same `AdminPrincipal`, including `"admin"` in `roles` only when the verified identity holds the admin role.

`POST /api/admin/mcp-tokens` (for `scope="full"`) and `POST /api/admin/mcp-tokens/{token_id}/rotate` (when the existing token has `scope="full"`) enforce `require_authenticated_admin_role(request)` and return `403` when unauthenticated or missing the `admin` role. Creating `read_led` tokens, listing tokens, and revoking any token (including emergency revoke of a `full` token) remain available in `network` mode.

All `/api/admin/*` routes reject `tnjmcp_` Bearer tokens (Section 4.2). The Admin UI adds an **MCP API Tokens** card with create dialog (copy-once modal; disables the `full` scope choice with a clear explanation when `authenticated_admin` is false), active/revoked table, revoke confirmation, and recent audit table, with every control registered in `qa/ui-states.json` and every route registered in `qa/ui-routes.json`. Do not release the token card on its own before `#1839` registers the first MCP tools (Section 6.1).

### 3.5 Backup and restore integration (#1837)

- Add `MCP_TOKENS_KEY = "mcp_tokens"` to `BACKUP_GROUP_METADATA` in `history_service/system_backup.py`: `archive_root="config/mcp-tokens.json"`, `bundle_types=("backup",)` (excluded from debug bundles), `default_backup=True` (included in manual backups and `enclosure-backup-scheduler` `config`/`full` classes via `config_group_keys(DEFAULT_BACKUP_GROUP_KEYS, HISTORY_DB_KEY)`), `default_debug=False`, `sensitive=False` (salted SHA-256 hashes of 256-bit random secrets are useless offline, matching `config_file` and preserving `ADMIN_ALLOW_PLAINTEXT_BACKUP_EXPORT=true`), and `restore_mode="mcp_tokens_merge"`.
- **Security invariant: revocation survives restore and concurrent revokes.** Replacing `/app/config/mcp-tokens.json` via `restore_mode: "file"`, or merging before staging while a restore runs for minutes (quiesce, history DB copy), would resurrect tokens revoked before or during the restore. Instead:
  - `SystemBackupService._admit_restore` validates the archived `mcp-tokens.json` schema and JSON budget without reading the live file.
  - Inside `SystemBackupService._activate_import_bundle` (`history_service/system_backup.py`), `restore_mode: "mcp_tokens_merge"` runs **last** (after quiesce, history activation, and other file/directory activations succeed), acquiring `_CONFIG_WRITE_LOCK` (`app/services/system_setup.py`, passed as `config_write_lock` matching `apply_editor_change(..., write_lock=_CONFIG_WRITE_LOCK)` and shared with `POST /api/admin/mcp-tokens` create/rotate/revoke). Holding `_CONFIG_WRITE_LOCK` through `transaction.commit()`, it reads live `/app/config/mcp-tokens.json` at commit time, merges by token `id`, and publishes `0o640` / `APP_GID`:
    1. Every `id` in `revoked` of either file stays in `revoked` (earliest `revoked_at`) and is stripped from `tokens` with no `salt_hex`/`hash_hex`.
    2. Live tombstones absent from the archive are retained permanently.
    3. Non-revoked archive records whose `id` is not in the merged `revoked` set are restored into `tokens`.
  - In `_ImportActivationTransaction.rollback`, rolling back `mcp-tokens.json` also acquires `_CONFIG_WRITE_LOCK`, re-reads live `/app/config/mcp-tokens.json`, and unions its `revoked` tombstones into the pre-restore copy before publishing rather than blindly `os.replace`-ing it.
- **Pre-0.25 backups without `mcp_tokens`:** Keep existing `/app/config/mcp-tokens.json` untouched when the group is absent from the archive manifest, matching `SystemBackupService._manifest_group_entries`.
- Add `MCP_TOKENS_KEY` to `JSON_STATE_GROUP_KEYS` (`history_service/system_backup.py`) so `check_json_state` (`app/services/json_state_budget.py`) bounds byte size, item count, and nesting depth, and add `"mcp_tokens": Path(config_root / "mcp-tokens.json")` to the `hashed` map in `history_service/backup_scheduler/main.py:build_scheduler` so token changes trigger config-on-change backups.
- **Exclude from backups:** `/app/data/mcp-token-usage.json` (mutates continuously like `slot_detail_cache.json` in `JSON_STATE_SNAPSHOT_FILES`) and `/app/data/mcp-audit.jsonl` (restoring old audit rows would corrupt incident timelines).

## 4. Transport, stdio wrapper, and deployment

### 4.1 Streamable HTTP `/mcp` on `enclosure-ui` (#1838)

- **Host service and port:** Mounted on `enclosure-ui` (`app/main.py`, container port `8000`, published `APP_PORT` default `8080`) at `/mcp`. No new container port or Compose volume is required.
- **Disabled by default:** An ASGI gate wrapping `/mcp` checks:
  1. If `MCP_ENABLED` is explicitly `false` (`0`, `no`, `off`), return `404 Not Found` immediately.
  2. Otherwise (`MCP_ENABLED=auto`, the default), check `/app/config/mcp-tokens.json` via the mtime/size/inode cache. If the file is missing or contains zero active (non-revoked, non-expired) tokens, return `404 Not Found` with no `WWW-Authenticate` header.
  3. When at least one active token exists, `/mcp` accepts MCP Streamable HTTP requests authenticated by `Authorization: Bearer <token>`.
- **Stateless Streamable HTTP:** Run the MCP SDK with `stateless_http=True` (`GET /mcp` returns `405 Method Not Allowed`), leaving no server-side session table to exhaust or invalidate across restarts. Verify Claude Code, Codex, and Hermes compatibility during `#1838`.
- **Origin-independent for agents, browser-safe against DNS rebinding:** `/mcp` does not require cookies, `APP_PUBLIC_ORIGIN`, or `ADMIN_ALLOWED_HOSTS` for headerless non-browser MCP clients. If an `Origin` header is present (a browser page attempting cross-site or DNS-rebinding access to `localhost:8080/mcp`), `/mcp` rejects the request with HTTP `403 Forbidden`. (See Section 8, Question 1 regarding plain HTTP transport restrictions.)
- **MCP Python SDK and dependency compatibility:** Pin the official `mcp` Python SDK in `requirements.txt` and regenerate `requirements.lock` via `pip-compile --generate-hashes` (installed with `--require-hashes` in `Dockerfile`). Before merging `#1838`, verify SDK compatibility with the currently pinned `starlette==1.10.0`, `fastapi==0.168.3`, and `pydantic==2.14.4` in `requirements.txt` and `requirements.lock`, audit the exact transitive dependency delta (`httpx`, `httpx-sse`, `sse-starlette`, `jsonschema`, and any upgrades required), confirm zero license or CVE regressions, verify Python 3.12 and 3.14 compatibility (matching CI), and wire any SDK lifespan hooks into `app/main.py`.
- **Tool visibility per scope:** `tools/list` filters advertised tools to the authenticated token's scope (`read_led` sees only `read_led`; `full` sees `read_led` and `full`). `tools/call` independently enforces scope authorization on every invocation so calling a `full` tool with a `read_led` token returns a deterministic `403` / `scope_denied` refusal and logs an audit row.

### 4.2 Admin delegation via `POST /internal/mcp/{tool}` (#1840)

`enclosure-ui` delegates Admin-owned `full` tools to `enclosure-admin` over `ADMIN_SERVICE_URL` (`http://enclosure-admin:8002`). This narrowed Bearer-forwarding boundary is the settled internal security architecture: a `full` token can never call `/api/admin/*` directly or bypass the MCP allowlist, `plan -> apply`, `MCP_ALLOW_WRITES`, `MCP_ENABLED`, rate limits, or `ADMIN_AUTH_MODE=network` rules:

- **Single allowlisted internal dispatch route:** Add `POST /internal/mcp/{tool}` in `admin_service/mcp_dispatch_routes.py` (registered in `admin_service/routes.py` and classified `internal` in `qa/ui-routes.json`). `{tool}` is looked up in a fixed server-side allowlist of Admin-owned `full` tools (Section 2.3). Backup restore, raw archive upload/export, Admin self-restart, and MCP token/audit management are never in this allowlist.
- **Auth middleware rules in `admin_service/main.py:enforce_admin_authentication` (applied in every `ADMIN_AUTH_MODE`, both `network` and `basic`, and any future auth mode):**
  1. Requests to `/internal/mcp/*` are handled in a dedicated branch **before** both `_request_origin_allowed` and the `auth_mode != "basic"` pass-through:
     - Enforce the same `MCP_ENABLED` off switch and active-token gate as `/mcp`: if `MCP_ENABLED=false` or `/app/config/mcp-tokens.json` has zero active tokens, return `404 Not Found` immediately so direct callers to `:8082` cannot bypass the off switch.
     - Reject with `403` if an `Origin` or `Referer` header is present (headerless service-to-service requests only).
     - Require `Authorization: Bearer tnjmcp_...`, independently verify the token against `/app/config/mcp-tokens.json` (using the mtime/size/inode cache and constant-time compare), and confirm it is non-revoked, non-expired, and has `scope == "full"`. Reject any missing, invalid, revoked, expired, or `read_led` Bearer with `401` / `403` in **every** auth mode.
     - Only after that verified headerless `full` Bearer check succeeds does `/internal/mcp/{tool}` bypass the browser Host/Origin gate (`admin_service/route_support.py:_origin_decision` -> `app/http_auth.py:browser_write_origin_decision` / `request_host_allows_writes`), which otherwise rejects `Host: enclosure-admin:8002` as `unlisted_host` (`403`) whenever `ADMIN_PUBLIC_ORIGIN` is unset and `enclosure-admin` is not in `ADMIN_ALLOWED_HOSTS`.
  2. A `tnjmcp_` Bearer token **never** authorizes any `/api/admin/*` route. If a request to any path outside `/internal/mcp/*` carries `Authorization: Bearer tnjmcp_...`, `enforce_admin_authentication` rejects it with `403` in every auth mode rather than letting it fall through in `network` mode.
- **Admin-side enforcement, rate limits, and audit:** Inside `POST /internal/mcp/{tool}`, `enclosure-admin` enforces the 128 KiB request body limit, applies the same per-`token_id` rate-limit buckets (`app/mcp/rate_limit.py`, returning `429` with `Retry-After`) so direct calls to `:8082` cannot skip UI rate limits, checks `MCP_ALLOW_WRITES` for mutating tools, validates/consumes Admin-local `plan -> apply` receipts (Section 5.1), and appends its own audit row (`service="admin"`, preserving `X-Request-ID`) to `/app/data/mcp-audit.jsonl` under the shared `fcntl.flock` lock.
- **Async component restarts and Kubernetes/k3s path (owner decision, Dec 21):** Because `/mcp` runs inside `enclosure-ui`, a synchronous UI restart would terminate the caller's own HTTP response. Instead, `apply_component_restart` (for `ui` or `history`; `admin` self-restart stays refused as in `admin_service/routes.py:restart_container`) checks `reserve_runtime_targets((target,))` (returning `409` if busy), records a job in a bounded in-memory Admin job table (`max_jobs=64`, `ttl_seconds=3600`), launches a background worker holding `reserve_runtime_targets`, and immediately returns HTTP `202` with `{"ok": true, "job_id": "...", "target": "...", "state": "queued"}`. For `ui`, the worker waits briefly (1 to 2 seconds) so the reply clears `enclosure-ui:/mcp` before triggering the restart; then it executes the restart, polls the target's `/livez` URL (`admin_service/services/runtime_health.py`), clears `pending_restart_keys`, writes an Admin audit row, and marks the job `succeeded` or `failed`. The agent polls `get_runtime_job_status(job_id)` once `enclosure-ui` is back (tolerating a brief reconnect window).
  - **Docker path:** When `DockerRuntimeService.mode == "docker"`, the worker calls `DockerRuntimeService.restart_container(target)`.
  - **Kubernetes/k3s path:** When `mode == "kubernetes"`, an opt-in restart adapter (`ADMIN_K8S_RESTART_MODE=disabled|pod_delete|rollout_restart`, default `disabled`) uses the in-cluster service-account token and cluster CA over verified HTTPS (`KUBERNETES_SERVICE_HOST`) inside `POD_NAMESPACE` to restart only explicitly mapped `ui` and `history` workloads (deleting matching pods or patching `spec.template.metadata.annotations["kubectl.kubernetes.io/restartedAt"]` on named Deployments via a narrow namespace-scoped `Role` with `resourceNames`). Existing zero-RBAC Kubernetes installs keep `ADMIN_K8S_RESTART_MODE=disabled` and fail closed with `kubernetes_restart_not_configured` (or `kubernetes_rbac_denied` on `403`).
- **Dedicated timeouts (separate from `_probe_admin_service`):** `app/route_support.py:_probe_admin_service` uses `ADMIN_TIMEOUT_SECONDS=0.75` for fast `/healthz` probes. Delegated MCP requests from `enclosure-ui` to `POST /internal/mcp/{tool}` use dedicated timeouts: `MCP_ADMIN_TIMEOUT_SECONDS` (default `30`s) for fast Admin reads/saves and `MCP_ADMIN_LONG_TIMEOUT_SECONDS` (default `180`s, capped at `600`s) for long-running operations (`check_system_setup`, `plan_system_bootstrap`, `apply_system_bootstrap`, `verify_backup`, `apply_backup_grooming`).
- **Fail closed when Admin is stopped:** If `enclosure-admin` is stopped (for example after `ADMIN_AUTO_STOP_SECONDS=3600` or when the `admin` Compose profile is not started), `enclosure-ui` returns `{"ok": false, "error": "admin_service_unavailable", "detail": "The Admin service is stopped or unreachable. Start the admin profile to run Admin-scoped MCP tools."}` without attempting to start containers or fall back to local writes.
- **Network-mode boundary note:** Forwarding the Bearer token prevents a `read_led` token or UI bug from escalating through `/internal/mcp/*`, and `ADMIN_AUTH_MODE=network` cannot mint or rotate `full` tokens (Section 3.4). Anyone who can directly reach Admin on `:8082` in `network` mode still has unauthenticated Admin UI access per `docs/ADMIN_TRUST_BOUNDARY.md`.

### 4.3 Stdio wrapper for local clients (#1841)

Provide a lightweight stdio-to-Streamable-HTTP bridge (`app/mcp_stdio.py`, runnable as `python -m app.mcp_stdio`, plus a small dependency-minimal standalone script `scripts/tnj_mcp_stdio.py` fetchable by commit SHA like `docs/AGENT_INSTALL.md` prescribes) for local clients such as Claude Code, Codex, and Hermes:

- **Arguments and token handling:**
  - `--url https://jbod-mcp.example.test/mcp` (or `TNJ_MCP_URL`).
  - Token supplied exclusively via `--token-file /path/to/token` (`TNJ_MCP_TOKEN_FILE`) or environment variable `TNJ_MCP_TOKEN`. The CLI has no `--token` flag and rejects any unrecognized flag containing a `tnjmcp_` literal, preventing process-list (`ps`) exposure.
  - When reading `--token-file`, the bridge opens with `O_NOFOLLOW`, verifies `stat.S_ISREG`, and on POSIX refuses any file with group or other permission bits (`mode & 0o077 != 0`, requiring `0600` or `0400`).
- **Framing and transport safety:**
  - Enforces a 256 KiB maximum JSON-RPC frame size on both stdin and HTTP responses; oversized frames return a JSON-RPC error without unbounded buffering.
  - Enforces TLS certificate verification for `https://` URLs (`--ca-bundle` supported; no silent fallback to unverified TLS). See Section 8, Question 1 on refusing non-loopback `http://` URLs by default unless `--allow-insecure-http` is passed.
  - Writes operational diagnostics only to `stderr` (never `stdout`, which carries JSON-RPC frames) and scrubs any `tnjmcp_...` substring before writing to `stderr`.

### 4.4 Deployment, private-edge exposure, and docs (#1838 and #1842)

- **Docker Compose:** No new service or port. `/mcp` is served on `enclosure-ui` (`APP_PORT`, default `8080`) and stays `404` until an operator creates a token in Admin. `MCP_ENABLED` (default `auto`) is wired into both `enclosure-ui` and `enclosure-admin`, so setting `MCP_ENABLED=false` in `.env` disables both `/mcp` and `POST /internal/mcp/{tool}` even after restoring a token-bearing backup.
- **Edge deny rules and deployment boundary allowlists (#1838):**
  - Expose `/mcp` only on a private-edge route or dedicated hostname (for example `https://jbod-mcp.example.test/mcp`) reachable exclusively from trusted management networks, VPNs, or approved agent namespaces.
  - Do not place `/mcp` behind browser SSO / ForwardAuth (such as Authentik), because agent clients authenticate with TNJ's scoped Bearer tokens rather than interactive browser sessions.
  - Explicitly deny `/mcp` on the browser-facing UI Ingress/HTTPRoute (return `404` at the edge) so browser SSO endpoints never unintentionally proxy `/mcp`, and deny `/api/*`, `/api/admin/*`, and `/internal/*` on the dedicated MCP route so the private-edge MCP hostname exposes only `/mcp` (and optionally `/livez`).
  - Add `/mcp` and `POST /internal/mcp/{tool}` to deployment boundary allowlists and to `qa/ui-routes.json` (classified `internal` so the browser QA crawler never invokes them).
- **Kubernetes NetworkPolicy, restart RBAC, and agent-findable docs (#1842, #1669):**
  - Document a Kubernetes `NetworkPolicy` permitting ingress to `enclosure-ui:8000` from the private-edge ingress controller (and approved agent namespaces if in-cluster) and to `enclosure-admin:8002` from the admin ingress and `enclosure-ui` pods when `full`-scope delegation is used, plus the optional least-privilege namespace-scoped `Role`/`RoleBinding` (pinned via `resourceNames`) for `ADMIN_K8S_RESTART_MODE=rollout_restart` or `pod_delete`.
  - Add `wiki/Connect-an-AI-Agent-MCP.md` ("Connect an AI agent (MCP)") covering token scopes, creating/revoking tokens in Admin, Claude Code / Codex / Hermes stdio and HTTP client configs, private-edge exposure, confirmation rules, component restarts, and an **SSH setup fallback section** that lets an agent walk the user through alternatives when key-only MCP bootstrap cannot run (for example, doing a one-time password bootstrap in the Admin UI). Cross-link `wiki/Admin-UI-and-System-Setup.md#check-one-time-account-setup`, `wiki/SSH-Setup-and-Sudo.md`, and `docs/SSH_READ_ONLY_SETUP.md`, and link the MCP guide from `docs/AGENT_INSTALL.md`, `wiki/Install-with-an-AI-agent.md`, `wiki/_Sidebar.md`, `wiki/Admin-UI-and-System-Setup.md`, and `docs/ADMIN_TRUST_BOUNDARY.md`.
- **Write-refusing deployments:** Setting `MCP_ALLOW_WRITES=false` (checked in both `enclosure-ui` and `enclosure-admin`) refuses all mutating MCP tools (including `set_bay_identify_led` and all `full` write tools) with a structured `writes_disabled` refusal, even for a valid `full` token.

## 5. Confirmation model for mutating tools

Mutating tools follow three tiers matching the existing UI and Admin contracts.

### 5.1 Two-step `plan -> apply` for confirmed UI and Admin mutations

Every action that shows a confirmation dialog, preview, or diff in the UI or Admin uses a pair of MCP tools (`plan_<action>` and `apply_<action>`), modeled on `admin_service/routes.py` (`purge_previews`) and `history_service/backup_scheduler/service.py` (`PLAN_TTL_SECONDS`).

**Plan-store ownership:**
- **UI-owned `full` tools** (`plan_disk_inventory_sync`, `plan_system_locator`, `plan_mapping_import`): the plan store lives in `enclosure-ui`.
- **Admin-delegated `full` tools** (Section 2.3 Admin table): the plan store lives in `enclosure-admin`, because state fingerprints and native preview receipts (`purge_previews` in `admin_service/routes.py`) are process-local to `enclosure-admin`.

Contract in both stores:

1. **`plan_<action>`** validates the request against the existing Pydantic model (`SystemSetupRequest`, `SystemSetupBootstrapRequest`, `DiskInventorySyncRequest`, etc.), runs any read-only preview or preflight (`preview_mapping_bundle`, `ServiceAccountBootstrapService.preflight`, `BackupScheduler.plan`, `list_orphaned_history`), computes a SHA-256 digest of the canonical planned payload plus current target state fingerprint, and issues a single-use HMAC-SHA256-signed `plan_id` held in a bounded in-memory store (`max_plans=128`, `ttl_seconds=300`, process-local random 32-byte signing key).
2. `plan_id` binds `(token_id, tool_name, payload_sha256, state_fingerprint, expires_at)`. The response returns the impact summary (systems added/changed, sudoers diff, backup artifacts to delete, orphaned history row count), `plan_id`, and `expires_at`.
3. **`apply_<action>`** requires `plan_id` (plus explicit target identifiers such as `system_id` or `artifact_id`). It verifies:
   - the same `token_id` that planned the action is calling `apply` (prevents cross-token plan hijack);
   - the plan has not expired and has not already been consumed (single-use atomic pop under a lock);
   - underlying state has not drifted since planning (rechecking config revision, `expected_revision`, `import_digest`, or `purge_preview_token`);
   - deployment write policy (`MCP_ALLOW_WRITES`) and bootstrap write grants still admit the action.
4. Where an existing backend already issues its own preview receipt (`import_digest` for mapping import, `plan_token` for backup grooming, `purge_preview_token` for orphaned history purge), the MCP plan wrapper binds that native token directly.
5. **SSH and sudo passwords are never accepted on MCP (owner decision, Dec 21).** `check_system_setup` and `plan_system_bootstrap` accept key files only and reject password fields. When an appliance requires password login or interactive sudo (`sudo_password_required`, `auth_publickey_disabled`), MCP returns a structured refusal naming `wiki/Connect-an-AI-Agent-MCP.md`, `wiki/Admin-UI-and-System-Setup.md#check-one-time-account-setup`, `wiki/SSH-Setup-and-Sudo.md`, and `docs/SSH_READ_ONLY_SETUP.md` so the agent can guide the user through the Admin UI or manual SSH setup.

### 5.2 Identify LED (`set_bay_identify_led`)

`set_bay_identify_led` is in `read_led` (and `full`). Unlike the interactive browser UI bay locate button (which calls `POST /api/slots/{slot}/led` with `lease_generation=None`, skipping `require_canonical_led_target` and bypassing `_LedLeaseGenerationGate.run`'s lock), MCP is deliberately **stricter** and uses the full canonical-target and lease-generation protocol:

- **Exact canonical target required:** The caller must supply `system_id`, `enclosure_id` (explicit `null` only for enclosure-less single-layout systems), `slot`, and `action` (`"identify"` or `"clear"`). It calls a shared cache-only target helper extracted from `app/routes.py:require_canonical_led_target` so MCP never falls back to a default system or default enclosure.
- **Verified write grant:** Sudo-backed LED backends (`InventoryService.SUDO_LED_BACKENDS`) check `InventoryService.require_bootstrap_writes()` before dispatch.
- **Explicit `_LedLeaseGenerationGate` lease protocol:** Because `_LedLeaseGenerationGate.run` (`app/routes.py`) takes no lock when `generation is None`, MCP always uses an explicit lease generation (`caller = f"mcp:{token_id}"`, bounded by `MAX_TARGETS_PER_CALLER = 64` and `ISSUED_TTL_SECONDS = 300`):
  - For `action="identify"`, `enclosure-ui` issues a fresh UUID `lease_generation` on `_LedLeaseGenerationGate` for `(system_id, enclosure_id, slot)`, runs `InventoryService.set_slot_led(..., LedAction.identify)` inside `led_lease_generations.run(...)`, and records `(lease_generation, boot_epoch, token_id)` in a bounded in-memory map on `enclosure-ui`.
  - For `action="clear"`, `enclosure-ui` looks up the active MCP lease for that bay and clears through `led_lease_generations.run(..., action=LedAction.clear)`, retiring the generation. If the process restarted since `identify` (no active MCP lease in memory) and no UI-crawler lease holds the bay, `enclosure-ui` issues a fresh short-lived generation to execute `clear` so agents can still clear a bay after a restart; if a UI-crawler lease holds the bay, the gate refuses interference (`409` / busy).
  - **Honest scope of protection:** This serializes MCP calls against UI-crawler leases and concurrent MCP presses on the same bay. Interactive human clicks in the browser UI still send `generation=None` and bypass `_LedLeaseGenerationGate`.
- **No auto-off timer (owner decision, Dec 21):** Drop `auto_clear_seconds` completely. A lit bay stays lit until the agent clears it (when asked or as part of the conversation flow) or the user clears it in the UI. The `set_bay_identify_led` tool description must tell the agent to clear what it lit, and `get_health_and_warnings` lists currently lit bays.
- **Confirmed readback:** Returns the confirmation payload from `InventoryService.set_slot_led` (`identify_active`, `confirmed`, `readback_supported`, `partial`, `paths`) and records an audit event in `/app/data/mcp-audit.jsonl`.

### 5.3 App-local reversible writes with optimistic concurrency

`save_slot_mapping` and `clear_slot_mapping` already require the 64-hex-character `expected_revision` from a prior read (`MappingRequest` in `app/models/domain.py`), rejecting stale overwrites with `409 MappingRevisionConflict`. `save_sas_fabric_alias` is single-key reversible app-local metadata. Both execute in one audited step while honoring `MCP_ALLOW_WRITES` and storage writability checks (`StorageDirectoryUnwritable`).

## 6. Test plan and rollout order

### 6.1 Rollout order of child issues

Each child ships as a small, independently reviewable PR keeping main releasable at every step:

1. **#1837 (Scoped API tokens, Admin card, audit log, backup merge):** Lands `app/mcp/tokens.py`, `app/mcp/audit.py`, `AdminPrincipal` / `require_authenticated_admin_role` gating `full` token creation and rotation, user-defined lifetimes (never expires up to 10 years, 7-day rotation grace), Admin token routes and UI card, and `mcp_tokens` backup/restore merge (`restore_mode: "mcp_tokens_merge"` under `_CONFIG_WRITE_LOCK` with permanent tombstones) in `history_service/system_backup.py` and `history_service/backup_scheduler/main.py`. **Release gate:** keep the Admin token card hidden (or hold the 0.25.0 release) until `#1839` registers tools.
2. **#1838 (Streamable HTTP `/mcp`, SDK pin, bearer auth, edge deny rules, conformance):** Pins the MCP SDK verified against `starlette==1.10.0`, `fastapi==0.168.3`, and `pydantic==2.14.4` in `requirements.txt` and `requirements.lock`; mounts stateless `/mcp` on `app/main.py`; lands the edge deny rules (browser UI denies `/mcp`; dedicated MCP route denies `/api/*`, `/api/admin/*`, `/internal/*`) and deployment boundary allowlists; registers `/mcp` in `qa/ui-routes.json`; and adds protocol conformance tests (`initialize`, `tools/list`, `tools/call`, error mapping, `Origin` refusal, rate limits, byte budgets).
3. **#1839 (`read_led` tool set and scope matrix):** Registers the 14 `read_led` tools (including lease-gated `set_bay_identify_led` with no `auto_clear_seconds` and clear-when-done tool description, plus lit-bay listing in `get_health_and_warnings`), integrates with `#1817` `SSHConnectionBudget`, exposes the `#1837` Admin token card if feature-gated, and adds initial scope matrix tests. First releasable MCP milestone.
4. **#1841 (Stdio wrapper for local clients):** Ships `app/mcp_stdio.py` / `scripts/tnj_mcp_stdio.py` and client config tests (parallel with `#1840` once `#1838`/`#1839` land).
5. **#1840 (`full` tool set across UI and Admin, internal Admin dispatch, two-step confirmations, component restarts, key-library tools):** Adds `POST /internal/mcp/{tool}` in `admin_service/mcp_dispatch_routes.py` (allowlisted, enforcing `MCP_ENABLED`, active-token gate, per-token rate limits, auth in every mode, headerless Host/Origin exemption, dedicated timeouts, Admin audit, `qa/ui-routes.json`), UI and Admin `plan -> apply` stores, key-files-only setup/bootstrap with fallback doc hints, async component restart (`plan_component_restart` / `apply_component_restart` / `get_runtime_job_status` across Docker and opt-in Kubernetes), UI-owned and Admin-delegated `full` tools (excluding backup restore and raw archive upload/download), and full scope/refusal matrix tests. Key-library tools wire into `#1799` through `#1804` once merged. Wire Admin robot coverage (`#1796` through `#1798`) through MCP.
6. **#1842 (Kubernetes NetworkPolicy/RBAC, Compose notes, and user docs):** Adds Kubernetes NetworkPolicy and optional restart RBAC examples, Compose deployment notes, `wiki/Connect-an-AI-Agent-MCP.md` (including the SSH password-bootstrap fallback guide), updates `docs/ADMIN_TRUST_BOUNDARY.md` and `wiki/Admin-UI-and-System-Setup.md`, and links from `docs/AGENT_INSTALL.md` (`#1669`).

### 6.2 Verification and CI gates

All tests use synthetic fixtures only (no live appliances or private networks) and follow `CONTRIBUTING.md` Validation Tiers 1 and 2:

- **Token & backup suite (`tests/test_mcp_tokens.py`, in #1837):** Create, show-once, salted SHA-256 verification, constant-time compare (valid, bad secret, unknown id, malformed header), immediate revocation on file change, expiry boundaries (`expires_in_days=null` never expires, `3650` valid, `3651` rejected), rotation grace clamping an old non-expiring or long-lived token to at most 7 days, `AdminPrincipal` / `require_authenticated_admin_role` rejecting `full` create/rotate in `network` mode or for non-admin principals while allowing `basic` and stubbed OIDC-style `admin` principals (and allowing `read_led` create and emergency revoke in `network` mode), debug bundle excluding `mcp_tokens`, pre-0.25 archive restore preserving existing tokens, **revocation-survives-restore tests** (post-backup revoke + restore older archive, **concurrent revoke landing mid-restore** before activation under `_CONFIG_WRITE_LOCK`, and **rollback preserving a revoke**), tombstone non-eviction under active-token cap, cross-process `fcntl.flock` audit append/rotation, and zero token secrets in logs, HTTP error responses, or audit lines.
- **Transport & conformance suite (`tests/test_mcp_transport.py`, in #1838):** `404` when no active token exists or `MCP_ENABLED=false`; stateless `2025-06-18` `initialize`, `tools/list`, `tools/call` conformance and `405` on `GET /mcp`; `403` when `Origin` header is present; `413` on oversized request bodies; response byte-budget cap and cursor pagination; prompt-injection fixture strings verified to stay inside JSON data fields; per-token `429` rate limits across read, heavy-read, and mutation buckets.
- **Scope and refusal matrix (`tests/test_mcp_scope_matrix.py`, in #1839 and expanded in #1840):** Parametrized matrix covering every registered tool across `{unauthenticated, malformed, revoked, expired, read_led, full}` and `{normal install, MCP_ALLOW_WRITES=false, missing bootstrap write grant, enclosure-admin stopped}`. In `#1840`, also assert direct `POST /internal/mcp/{tool}` returns `404` when `MCP_ENABLED=false` or no active tokens exist, enforces per-`token_id` `429` rate limits and the 128 KiB body cap, rejects invalid/revoked/`read_led` Bearer tokens in **both** `ADMIN_AUTH_MODE=network` and `basic`, rejects `Origin`/`Referer`, allows headerless `Host: enclosure-admin:8002` with a valid `full` Bearer when `ADMIN_PUBLIC_ORIGIN` is unset, rejects excluded tools (backup restore, raw archive upload/download, Admin self-restart), and rejects `tnjmcp_` Bearer tokens sent to any `/api/admin/*` path.
- **LED lease, confirmation, and restart suites (`tests/test_mcp_confirmations.py`, in #1839/#1840):** Canonical-target enforcement and `_LedLeaseGenerationGate` serialization against active crawler leases and concurrent MCP presses (plus post-restart clear); `set_bay_identify_led` schema omits `auto_clear_seconds` and its description tells the agent to clear lit bays, while `get_health_and_warnings` lists lit bays; missing/expired/cross-token/double-apply `plan_id` and config/state drift in both UI and Admin plan stores; `check_system_setup` and `plan_system_bootstrap` reject SSH/sudo password parameters and return fallback doc hints; `apply_component_restart` returns an Admin `job_id` before UI restart triggers, polls `get_runtime_job_status` to `succeeded`/`failed`, refuses `admin` self-restart and busy targets (`409`), and covers synthetic Kubernetes `pod_delete`/`rollout_restart` plus `disabled`/RBAC-`403` fail-closed paths.
- **Stdio bridge suite (`tests/test_mcp_stdio.py`, in #1841):** Token from `TNJ_MCP_TOKEN` and `0600` file, refusal of `0644` or symlink token file, refusal of token in argv, bounded frame rejection, TLS verify failure stops closed, and token scrubbing on stderr.
- **Repository contract gates (every PR):**
  - Register every new `tests/test_mcp_*.py` module in `scripts/run_test_shard.py` (`SHARDS`, enforced by `tests/test_unittest_shards.py`).
  - Pass `tests/test_source_shape.py` (all new modules under 3,000 lines; no new `("app", "admin_service")` or `("app", "history_service")` imports).
  - Update `qa/ui-routes.json`, `qa/ui-states.json`, and regenerated `qa/ui-read-reach.json` so `qa/ui-coverage.spec.js` and `tests/js/ui_crawl_safety.test.js` pass.
  - Run `python scripts/dev_check.py --safe` (Python 3.12 and 3.14 unittest discovery, compileall, Ruff, JS checks, perf baseline).
  - Tier 2 Docker Compose matrix (`#1838`, `#1840`, `#1842`): verify UI-only (MCP `404` with no tokens; `read_led` works after token creation; Admin-backed `full` tools return `admin_service_unavailable` when Admin is stopped), UI + history + admin (full workflow including async `ui` and `history` component restarts via `job_id` polling, long-timeout bootstrap/grooming/verify, `MCP_ENABLED=false` disabling both `:8080/mcp` and `:8082/internal/mcp/*`, and backup restore refused on MCP), and robot tests (`#1796` through `#1798`) driving fake-appliance flows through MCP.

## 7. Owner decisions (Dec 21)

Recorded from maintainer (gcs8) answers on Dec 21 and applied in Sections 2 through 6:

1. **Identify LED (`#1839`):** No auto-off timer; drop `auto_clear_seconds`. The agent or user clears lit bays; the `set_bay_identify_led` tool description tells the agent to clear what it lit, and `get_health_and_warnings` lists lit bays (Section 5.2).
2. **SSH setup passwords (`#1836`, `#1840`, `#1842`):** Key files only through MCP. Agent-findable fallback docs (`wiki/Connect-an-AI-Agent-MCP.md` linking `wiki/Admin-UI-and-System-Setup.md#check-one-time-account-setup`, `wiki/SSH-Setup-and-Sudo.md`, `docs/SSH_READ_ONLY_SETUP.md`, and `docs/AGENT_INSTALL.md`) plus refusal hints let an agent guide the user through alternatives like Admin UI password bootstrap (Section 2.3, Section 4.4, Section 5.1).
3. **Component restarts (`#1840`, `#1842`):** Reversed the earlier exclusion. `full` scope includes restarting TNJ components (`ui` and `history`, never self-restarting `admin`) via Docker or an opt-in Kubernetes/k3s path (`pod_delete` / `rollout_restart`). Because `/mcp` runs in `enclosure-ui`, `apply_component_restart` returns an Admin `job_id` first and restarts asynchronously so the agent polls `get_runtime_job_status` (Section 2.3, Section 4.2).
4. **Token lifetime and rotation (`#1837`):** User-defined lifetime from `"never expires"` (`null`) up to 10 years (`3650` days), with a short grace window (up to 7 days) on the old token during rotation (Section 3.3, Section 3.4).
5. **Creating `full`-scope tokens (`#1837`):** Creating or rotating `full` tokens requires an authenticated `admin` role under whatever auth mode is configured (`basic` today, OIDC or others later) via request-scoped `AdminPrincipal`; unauthenticated `network` mode cannot mint `full` tokens (Section 3.4).

*Settled internal security detail:* UI-to-Admin delegation forwards the caller's `full` Bearer token only to `POST /internal/mcp/{tool}`, verified in every auth mode, while `/api/admin/*` rejects all `tnjmcp_` tokens (Section 4.2).

## 8. Open questions for the owner

Two product choices remain open:

1. **Allowing unencrypted HTTP connections to `/mcp` and the local stdio helper (`#1838`, `#1841`, `#1842`).**
   - *Context:* By default in Docker Compose, TNJ listens on plain `http://` (unencrypted), and `/mcp` turns on automatically once you create a token. Sending an MCP token over plain HTTP on a shared LAN lets anyone snooping on the network read it. At the same time, many homelab setups terminate HTTPS at a reverse proxy (such as Traefik or Caddy) and talk plain HTTP on the last hop into the TNJ container, so blocking plain HTTP inside TNJ by default can break reverse proxies unless you add extra proxy settings.
   - *Options:*
     - **A:** Block plain HTTP everywhere except `localhost` unless you explicitly opt in (both on the TNJ server and in the local stdio helper).
     - **B (recommended):** Have the local stdio helper refuse plain `http://` to remote hosts unless you pass `--allow-insecure-http`, while letting the TNJ server accept plain HTTP on your LAN (with a clear warning in Admin to put HTTPS in front of it) so reverse proxies work out of the box.
     - **C:** Allow plain HTTP on both the server and the local helper, with warnings and HTTPS docs only.
   - *Recommendation:* **B** (author and reviewer agree).

2. **Uploading and downloading raw backup archive files through MCP (`#1840`).**
   - *Context:* With the decisions above, a `full`-scope agent can list backups, run a new backup, verify or preserve backups, edit backup policies, and prune old backups, while full backup restore stays in the Admin UI. Should a `full`-scope agent also be able to download raw backup archive files (which can be many megabytes and may contain config or credentials) or upload a backup archive file directly through MCP?
   - *Options:*
     - **A (recommended):** Keep raw backup file upload and download out of MCP in v1; use the Admin UI whenever you need to move archive files in or out.
     - **B:** Allow downloading and uploading raw backup files through MCP (requires a separate file-transfer or staging path outside normal bounded MCP responses).
   - *Recommendation:* **A** (keeps multi-megabyte binary archives and credential-bearing exports out of agent transcripts and bounded responses; backup restore already stays in the Admin UI).
