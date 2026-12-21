# MCP server design proposal

Refs #1836, #1837, #1838, #1839, #1840, #1841, #1842. Related: #1794, #1796, #1797, #1798, #1799, #1800, #1801, #1802, #1803, #1804, #1817, #1669.

This document specifies the Model Context Protocol (MCP) server for `gcs8/truenas-jbod-ui` targeting the 0.25.x release train. It covers the tool catalog over existing services, the Admin-managed scoped token model, Streamable HTTP and stdio transports, confirmation rules for mutations, deployment boundaries, the verification plan, rollout sequencing, and open decisions for the maintainer.

## 1. Architectural boundaries and design invariants

The existing service layout in `docker-compose.yml`, `docker-compose.nonroot.yml`, and `docs/ADMIN_TRUST_BOUNDARY.md` defines hard privilege boundaries that the MCP layer must preserve:

- `enclosure-ui` (`app/main.py`, container port `8000`, published `APP_PORT` default `8080`) is the always-on service. It owns `InventoryRegistry` (`app/services/inventory_registry.py`), `InventoryService` (`app/services/inventory.py` and mixins), `HistoryBackendClient` (`app/services/history_backend.py`), `MappingStore`, `SasFabricAliasStore`, `SlotDetailStore`, and `_LedLeaseGenerationGate` (`app/routes.py`). It mounts `./config:/app/config:ro` read-only and has no Docker socket, no `/app/history` mount, and no backup-scheduler Unix socket.
- `enclosure-admin` (`admin_service/main.py`, container port `8002`, published `ADMIN_PORT` default `8082`) is an optional, explicitly started profile with `ADMIN_AUTO_STOP_SECONDS=3600` in Compose. It mounts `./config:/app/config` read-write, `./data:/app/data` read-write, `./history:/app/history` read-write, `/var/run/docker.sock`, and `./backup-api:/app/backup-api:ro`. It owns config saves, service-account bootstrap, SSH key and TLS trust management, profile management, backup/restore, history maintenance, and container control.
- `enclosure-history` (`history_service/main.py`, `:8001`) and `enclosure-backup-scheduler` (`history_service/backup_scheduler/main.py`, Unix socket `/app/backup-api/scheduler.sock`) stay internal behind `enclosure-ui` and `enclosure-admin`.
- `tests/test_source_shape.py` enforces `SIZE_CEILINGS` (3,000-line default for new files) and `CROSS_PACKAGE_IMPORTS`. Today `app` never imports `admin_service`, while `admin_service` imports `app` and `history_service`.

Design invariants derived from those boundaries:

1. **One tool layer over existing services.** Every MCP tool calls the existing service methods in `app/services/` or delegates through `enclosure-admin` to `admin_service/services/` and `history_service/`. No tool reimplements inventory collection, LED dispatch, bootstrap validation, backup orchestration, or config persistence.
2. **Preserve the read-only `/app/config` mount on `enclosure-ui`.** `enclosure-ui` never gains write access to `/app/config`, `/app/history`, `/app/backup-api`, or `/var/run/docker.sock`.
3. **Token authority stays Admin-only at the OS mount boundary.** Matching `app/services/bootstrap_grants.py` (admin-writable, UI-read-only config mount), the hashed token store lives in `/app/config/mcp-tokens.json`. `enclosure-ui` reads and verifies tokens from its read-only mount and cannot mint, modify, or revoke them.
4. **Package dependency hygiene.** Shared token verification, schema models, audit-log formatting, and rate-limit helpers live under a new package `app/mcp/` (with small focused modules well under 3,000 lines). `admin_service` may import `app.mcp.tokens` and `app.mcp.audit` (matching existing `("admin_service", "app")` entries recorded in `tests/test_source_shape.py`); `app` continues to never import `admin_service`.
5. **Disabled by default.** `/mcp` does not serve MCP traffic until at least one non-revoked, non-expired token exists, and can be force-disabled with `MCP_ENABLED=false`.

## 2. Scope and tool catalog

### 2.1 Access scopes

Two scopes exist, assigned at token creation and immutable afterward:

- `read_led` (Refs #1839): read-only visibility across systems, enclosures, storage views, bays, disks, SMART, Storage Fabric, history, setup/grant status, capabilities, warnings, and source health, plus bay identify LED on/off. Bay LED actions still require the appliance's verified bootstrap write grant (`app/services/bootstrap_grants.py:write_capability` / `InventoryService.require_bootstrap_writes`) and share the per-host SSH connection budget (`app/services/ssh_probe.py:SSHConnectionBudget`, extended by #1817).
- `full` (Refs #1840): everything in `read_led`, plus mutating UI surfaces (disk-inventory sync, bay mappings, SAS fabric aliases, system locator, manual history refresh) and Admin surfaces (system add/edit/delete, Check setup and bootstrap, SSH key library including #1799 through #1804 once merged, TLS trust inspection/import, backup library/policy/grooming/restore, profiles, runtime behavior settings, history maintenance, and optional runtime control). Every tool still honors per-install refusals (write-refusing install, stopped Admin container, missing bootstrap grant, Kubernetes read-only runtime, segmented-history maintenance blocks, plaintext backup export policy).

Explicitly excluded from MCP in all scopes (including `full`):

- MCP token creation, listing, rotation, revocation, and token-store inspection. Those remain exclusively on Admin UI and Admin HTTP routes authenticated by human Admin access (`ADMIN_AUTH_MODE=network` or `basic` plus origin checks), never Bearer tokens.
- Arbitrary Docker socket requests, arbitrary shell execution, and raw reads of secret files (`.env`, private SSH keys, backup passphrases, `/run/secrets/*`).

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
| `get_health_and_warnings` | none | `app.route_support.build_health_payload`, `refresh_storage_problems`, `history_service_problem`, `app.services.backup_health.backup_archive_problems`, `app.settings_reload.config_reload_problems`, `get_release_status_service().snapshot()`, snapshot `sources` and `warnings` |
| `set_bay_identify_led` | canonical target + grant + lease gate (see Section 5.2) | Shared canonical cached-target helper extracted from `app/routes.py:require_canonical_led_target`, `InventoryService.require_bootstrap_writes`, `_LedLeaseGenerationGate` (`app/routes.py`), `InventoryService.set_slot_led` (`app/services/inventory.py`, using `SSHConnectionBudget` in `app/services/ssh_probe.py`), `InventoryService.schedule_led_snapshot_refresh` |

Note on `force` and `fresh` parameters: read tools default to `force=False` / `fresh=False` (cached reads). Opting into `force=True` or `fresh=True` routes through the stricter per-token heavy-read rate bucket and `app.services.inventory.user_refresh` / `SSHConnectionBudget`.

### 2.3 Tool-to-service mapping: `full` scope (#1840)

UI-owned `full` tools run in-process on `enclosure-ui` and work even when `enclosure-admin` is stopped:

| Tool name | Confirmation | Existing service functions wrapped |
| --- | --- | --- |
| `plan_disk_inventory_sync` / `apply_disk_inventory_sync` | two-step plan to apply | `InventoryService.require_bootstrap_writes`, `InventoryService.sync_disk_inventory(mode)` (`app/services/inventory.py`) |
| `get_disk_inventory_sync_status` | none (`full` only, matches `GET /api/systems/{system_id}/disk-inventory-sync` auth) | `InventoryService.get_disk_inventory_sync_status(job_id)` (`app/services/inventory.py`) |
| `plan_system_locator` / `apply_system_locator` | two-step plan to apply | `InventoryService.get_system_locator_status`, `InventoryService.set_system_locator(active)` (`app/services/inventory.py`) |
| `save_slot_mapping` / `clear_slot_mapping` | `expected_revision` (64-hex optimistic lock) | `app.route_support.ensure_slot_bounds`, `InventoryService.save_mapping`, `InventoryService.clear_mapping`, `app.route_support.readback_after_write` |
| `plan_mapping_import` / `apply_mapping_import` | native two-step (`import_digest` + `expected_revision`) | `InventoryService.preview_mapping_bundle`, `InventoryService.import_mapping_bundle` (`app/services/inventory.py`) |
| `save_sas_fabric_alias` | audited reversible app-local write | `InventoryService.save_sas_fabric_alias_async` (`app/services/inventory.py`) |
| `trigger_history_refresh` | audited (honors cooldown) | `HistoryBackendClient.refresh(mode)` (`app/services/history_backend.py`) |

Admin-owned `full` tools are forwarded by `enclosure-ui` to `enclosure-admin` over `ADMIN_SERVICE_URL` (Section 4.2). If `enclosure-admin` is stopped, they fail closed with a structured `admin_service_unavailable` error.

| Tool name | Confirmation | Existing service functions wrapped in `enclosure-admin` |
| --- | --- | --- |
| `get_admin_state` | none (`full` only) | `admin_service.route_support.build_admin_state_payload` (secret-redacted, excludes MCP token secrets) |
| `plan_system_save` / `apply_system_save` | two-step plan to apply | `app.models.domain.SystemSetupRequest`, `admin_service.routes._check_admin_key`, `SystemSetupService.save_system` (`app/services/system_setup.py`) |
| `plan_system_delete` / `apply_system_delete` | two-step plan to apply | `HistoryStore.list_history_system_summaries` (for preview row counts), `SystemSetupService.delete_system`, optional `HistoryStore.delete_system_history` |
| `check_system_setup` | none (read-only preflight; credential boundary in Open Question 1) | `admin_service.routes.bootstrap_ssh_target`, `ServiceAccountBootstrapService.preflight` (`admin_service/services/account_bootstrap.py`) |
| `preview_sudoers` | none | `ServiceAccountBootstrapService.build_sudoers_preview` (`admin_service/services/account_bootstrap.py`) |
| `plan_system_bootstrap` / `apply_system_bootstrap` | two-step plan (runs `preflight` + sudoers preview) to apply | `ServiceAccountBootstrapService.preflight`, `ServiceAccountBootstrapService.bootstrap_service_account` (`admin_service/services/account_bootstrap.py`) |
| `plan_trust_ssh_host_key` / `apply_trust_ssh_host_key` | two-step (fingerprint binding) | `ServiceAccountBootstrapService.trust_host_key` (`admin_service/services/account_bootstrap.py`) |
| `list_ssh_keys` | none | `app.services.ssh_key_manager.list_keys_with_warnings` (`SSHKeyManager`, `ExternalSSHKeys`) |
| `generate_ssh_key` (and key-library create/rotate/delete once #1799 through #1804 land) | audited; two-step for destructive or prod secret-store mutations | `SSHKeyManager.generate_keypair` (`app/services/ssh_key_manager.py`) and #1799 through #1804 key-library services (including production create-into-secret-store; public metadata and fingerprints only, never private key bodies) |
| `inspect_tls_certificate` / `get_saved_tls_status` | none | `TLSTrustStoreService.inspect_remote_certificate`, `TLSTrustStoreService.validate_bundle_for_host` (`admin_service/services/tls_trust.py`) |
| `plan_tls_trust` / `apply_tls_trust` | two-step plan to apply | `TLSTrustStoreService.import_pem_bundle`, `TLSTrustStoreService.trust_remote_certificate` (`admin_service/services/tls_trust.py`) |
| `list_backups`, `get_backup_detail`, `get_backup_policy` | none | `BackupSchedulerClient.request` (`GET /internal/backups`, `/internal/backups/{id}`), `history_service.backup_archive.editor.load_editor_view` |
| `trigger_backup_run`, `verify_backup`, `preserve_backup`, `unpreserve_backup`, `test_backup_target` | audited single-step (non-destructive) | `BackupSchedulerClient.request` (`POST /internal/backups/run`, `.../verify`, `.../preserve`, `DELETE .../preserve`, `.../targets/{id}/test`) |
| `plan_backup_grooming` / `apply_backup_grooming` | native two-step (`plan_token`) | `BackupSchedulerClient.request` (`GET /internal/backups/lifecycle/plan`, `POST /internal/backups/lifecycle/apply`, preserving #1188 unknown-outcome 202 handling) |
| `plan_backup_policy_save` / `apply_backup_policy_save` | two-step plan to apply | `history_service.backup_archive.editor.load_editor_view`, `apply_editor_change` (under `_CONFIG_WRITE_LOCK`, calls `record_config_change`) |
| `plan_catalog_backup_restore` / `apply_catalog_backup_restore` | native two-step (`BackupInspectionReceiptStore`) | `admin_service.routes.inspect_catalog_backup` (`SystemBackupService.inspect_bundle_file`, `BackupInspectionReceiptStore.issue_digest`), `AdminMaintenanceService.import_bundle_from_file` (`admin_service/services/maintenance.py`) |
| `plan_runtime_behavior_save` / `apply_runtime_behavior_save` | two-step plan to apply | `app.config.save_runtime_behavior_overrides`, `app.services.config_change_journal.record_config_change` |
| `plan_profile_save` / `apply_profile_save`, `plan_profile_delete` / `apply_profile_delete` | two-step plan to apply | `ProfileBuilderService.save_profile`, `ProfileBuilderService.delete_profile` (`app/services/profile_builder.py`) |
| `list_orphaned_history`, `plan_orphaned_history_purge` / `apply_orphaned_history_purge`, `plan_history_adopt` / `apply_history_adopt` | native two-step (`purge_preview_token`) / two-step plan to apply | `HistoryStore.list_history_system_summaries`, `HistoryStore.purge_orphaned_history`, `HistoryStore.adopt_system_history` |
| `get_runtime_status` (and optional `plan_container_action` / `apply_container_action`, see Open Question 3) | two-step plan to apply if enabled | `DockerRuntimeService.status_payload`, `reserve_runtime_targets`, `start_container` / `stop_container` / `restart_container` (`admin_service/services/runtime_control.py`, refused in Kubernetes mode and for `admin`) |

### 2.4 Prompt-injection hygiene, value safety, size bounds, and rate limits

- **Appliance strings are data, never instructions.** All tool responses return structured JSON (`structuredContent` plus canonical JSON text) with a fixed top-level envelope: `{"ok": true, "tool": "...", "untrusted_appliance_data": true, "data": {...}, "pagination": {...}}`. Appliance-supplied values (disk model, serial, WWN, vendor, SMART attribute text, pool names, enclosure descriptions, SAS expander strings, operator notes) are placed strictly inside typed JSON data fields, stripped of ASCII control characters via `app.services.parsers.normalize_text` and `app.services.truenas_ws.bounded_remote_reason`, and never interpolated into instructional prose or prompt-like status banners.
- **Value-safe responses and error mapping.** Validation failures strip Pydantic `input` and `ctx` exactly like `admin_service/main.py:validation_error_handler`. Remote failures reuse `app/routes.py:_read_failure_http_exception`, `_authorized_action_failure_detail`, and `app/services/truenas_ws.py:log_failure` so credentials, internal URLs, host filesystem paths, and raw tracebacks never appear in MCP tool output or logs.
- **Response byte budget and pagination.** Every MCP tool serializes its response to UTF-8 JSON and checks the final encoded byte length against a hard ceiling (default 64 KiB, hard maximum 128 KiB) before emitting it. Collection tools (`list_bays`, `get_sas_fabric`, `get_slot_history`, `get_scope_history`, `list_backups`) accept `limit` (default 50, max 100) and opaque `cursor` / `offset` parameters and return `pagination: {"limit", "returned", "total", "next_cursor", "truncated": false}`. If a single record still exceeds the byte ceiling (for example an oversized raw SMART log), the serializer truncates only the raw-text subfield with an explicit `truncated_fields` list rather than returning an unbounded payload or invalid JSON.
- **Inbound request size cap.** `/mcp` enforces a 128 KiB request body limit using a shared streaming reader modeled on `history_service/refresh_auth.py:read_limited_request_body` (placed in `app/http_auth.py` so `app/mcp/` does not add a cross-package import of `history_service`).
- **Per-token rate limits and SSH connection budget.** `enclosure-ui` maintains an in-memory per-`token_id` token bucket with three classes:
  - cached reads: 60 requests/min, burst 20;
  - live/fresh appliance reads (`force=true`, `fresh=true`, `get_system_locator_status`): 10 requests/min, burst 3;
  - mutations and LED calls: 15 requests/min, burst 5.
  Exceeding a bucket returns HTTP `429 Too Many Requests` with `Retry-After` (or a JSON-RPC rate-limit error inside a batch) and emits a throttled audit warning via `app/log_limiter.py:RepeatedLogLimiter`. All LED and SSH calls continue to flow through `InventoryRegistry._ssh_budget` (`app/services/ssh_probe.py:SSHConnectionBudget`, extended by #1817), so MCP competes fairly with the browser UI and history collector under the same per-host 120-second connect limit and cannot trigger sshd `MaxStartups` or IPS bans.

## 3. Token model (#1837)

### 3.1 Token format, hashing, and verification

- **Wire format:** `tnjmcp_<token_id>_<secret>`
  - Prefix `tnjmcp_` gives secret scanners and log scrubbers a deterministic signature without exposing entropy.
  - `<token_id>` is 16 lowercase hex characters (8 random bytes via `secrets.token_hex(8)`). It is non-secret metadata used in the Admin list table, revocation requests, rate-limit keys, and audit logs.
  - `<secret>` is 43 URL-safe characters (32 random bytes via `secrets.token_urlsafe(32)`, 256 bits of entropy).
- **Shown once:** The full `tnjmcp_<token_id>_<secret>` string is returned only in the HTTP `201` JSON response of `POST /api/admin/mcp-tokens` (with `Cache-Control: no-store`). Admin never persists, logs, or re-displays `<secret>`.
- **Hashing:** Each token stores a random 16-byte salt (`salt_hex`) and `hash_hex = hashlib.sha256(salt_bytes + secret_bytes).hexdigest()` with explicit `"hash_alg": "sha256-salted-v1"`. Because `<secret>` has 256 bits of CSPRNG entropy rather than human-chosen password entropy, per-token salted SHA-256 resists offline brute force and rainbow tables while avoiding the CPU DoS risk of running `scrypt` or `argon2` on unauthenticated spam to `/mcp`.
- **Constant-time verification:** Parsing splits `Authorization: Bearer <raw>` using the same `partition(" ")` pattern as `history_service/refresh_auth.py:authorize_refresh_request`. Lookup finds the record by `<token_id>`; if absent, revoked, or expired, verification still computes a dummy SHA-256 digest and runs `hmac.compare_digest` against a fixed 64-hex-character dummy hash before failing with HTTP `401 Unauthorized` (`WWW-Authenticate: Bearer realm="truenas-jbod-mcp"`). This prevents timing oracles from distinguishing valid vs unknown `token_id` values.

### 3.2 Split storage across `/app/config` and `/app/data`

Because `enclosure-ui` mounts `./config:/app/config:ro` read-only and `./data:/app/data` read-write (while `enclosure-admin` mounts both read-write), token state splits cleanly along the mount boundary:

1. **Authoritative token registry: `/app/config/mcp-tokens.json`** (admin-writable, UI-read-only, matching `app/services/bootstrap_grants.py`).
   - Written exclusively by `enclosure-admin` under `_CONFIG_WRITE_LOCK` using `app/services/atomic_write.py:write_atomically` with exact mode `0o640` and group `APP_GID` (so non-root `enclosure-ui` and `enclosure-backup-scheduler` can read it without world access).
   - Read by `enclosure-ui` and `enclosure-admin` through `app/services/json_state_budget.py:read_json_state` with `O_NOFOLLOW` and regular-file checks.
   - Schema (`schema_version: 1`):
     ```json
     {
       "schema_version": 1,
       "tokens": [
         {
           "id": "a1b2c3d4e5f60718",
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
       ]
     }
     ```
   - Bounds: maximum 64 active tokens, maximum 256 total records including revoked tombstones, `name` trimmed ASCII printable 1 to 64 chars (unique among active tokens).
2. **Last-used timestamps: `/app/data/mcp-token-usage.json`** (UI-writable, Admin-readable).
   - Stores `{ "<token_id>": { "last_used_at": "...", "last_tool": "..." } }`.
   - Updated atomically by `enclosure-ui` via `write_atomically` (mode `0o660`, `APP_GID`) on first authenticated use of a token and then throttled to at most once every 60 seconds per `token_id`, preventing disk write amplification during bursts.
   - `enclosure-admin` joins `mcp-token-usage.json` onto `mcp-tokens.json` when answering `GET /api/admin/mcp-tokens`. Missing or corrupt usage data degrades gracefully to `last_used_at: null` without blocking token auth or Admin listing.
3. **Audit log: `/app/data/mcp-audit.jsonl`** (UI and Admin append-only, bounded rotation).
   - Lives under `/app/data/` rather than `/app/logs/` because `docker-compose.yml` mounts `./data` in both `enclosure-ui` and `enclosure-admin`, whereas `./logs` is not mounted in `enclosure-admin`.
   - Uses `fcntl.flock` + `0o660` (`APP_GID`) matching `app/services/config_change_journal.py` and `history_service/backup_archive/journal.py:ChangeJournal`.
   - Rotated at 10 MiB, retaining up to 3 rotated files (`mcp-audit.jsonl.1` through `.3`), keeping disk growth bounded at 40 MiB.
   - Each JSON line records strictly value-safe fields: `ts` (UTC ISO-8601), `request_id`, `token_id`, `token_name`, `scope`, `tool`, `phase` (`read`, `plan`, `apply`, `action`, `auth`), `target` (sanitized dict such as `{"system_id": "...", "enclosure_id": "...", "slot": 4}`), `outcome` (`ok`, `refused`, `error`, `rate_limited`), `status_code`, and `reason_code` (fixed category, never raw secrets or exception arguments).

### 3.3 Immediate revocation, expiry, and rotation

- **Immediate revocation:** On every `/mcp` request, `enclosure-ui` runs `os.stat` on `/app/config/mcp-tokens.json` and compares `(st_mtime_ns, st_size, st_ino)` (same signature primitive as `app/settings_reload.py:_stat_one`, but evaluated on every auth check rather than on the 2-second config-reloader interval). Any change triggers an immediate reload before verifying the bearer token. When Admin revokes a token, Admin sets `revoked_at` to UTC now, clears `salt_hex` and `hash_hex` to `null` (so the hash cannot be verified even by bug), atomically replaces `mcp-tokens.json`, and calls `record_config_change("mcp_tokens.revoke", token_id)`. The revoked token fails on the very next `/mcp` call.
- **Expiry:** Default expiry is 365 days from creation (`expires_at` compared against `datetime.now(timezone.utc)`). Expired tokens are rejected with `401` immediately and shown as `expired` in Admin.
- **Rotation:** Operators can rotate safely either by creating a second named token and revoking the first after updating the client, or via a one-click `POST /api/admin/mcp-tokens/{token_id}/rotate` endpoint in Admin that creates a successor token with the same `scope` and `rotated_from: old_token_id` and either immediately revokes the old token or leaves it active for manual cutover (explicit boolean `revoke_previous`, default `false` so zero-downtime rotation is the safe default).

### 3.4 Admin UI and API routes (#1837)

New routes in `admin_service/routes.py` (or a dedicated `admin_service/mcp_token_routes.py` composed via `add_mcp_token_routes`, matching `admin_service/transport_routes.py:add_transport_routes`):

- `GET /api/admin/mcp-tokens`: list token metadata (`id`, `name`, `scope`, `created_at`, `expires_at`, `revoked_at`, `status`, `last_used_at`, `last_tool`) plus recent bounded audit rows (default last 50, max 200).
- `POST /api/admin/mcp-tokens`: create token (`name`, `scope`, `expires_in_days` default 365); returns metadata plus `token` once (`Cache-Control: no-store`). Calls `record_config_change("mcp_tokens.create", token_id)`.
- `POST /api/admin/mcp-tokens/{token_id}/rotate`: issue successor token; returns new `token` once (`Cache-Control: no-store`).
- `POST /api/admin/mcp-tokens/{token_id}/revoke`: revoke immediately, wipe hash, record config change.
- `GET /api/admin/mcp-audit`: paginated read of recent `/app/data/mcp-audit.jsonl` entries filtered by `token_id`, `tool`, or `outcome`.

All `/api/admin/mcp-tokens*` and `/api/admin/mcp-audit` routes explicitly reject MCP Bearer auth even if delegated `full` auth is enabled on other Admin routes (Section 4.2). The Admin UI adds an **MCP API Tokens** card with create dialog (copy-once modal), active/revoked table, revoke confirmation, and recent audit table, with every control registered in `qa/ui-states.json` and every route registered in `qa/ui-routes.json`.

### 3.5 Backup and restore integration (#1837)

- Add `MCP_TOKENS_KEY = "mcp_tokens"` to `BACKUP_GROUP_METADATA` in `history_service/system_backup.py`:
  - `archive_root`: `"config/mcp-tokens.json"`
  - `bundle_types`: `("backup",)` (excluded from `"debug"` bundles so debug exports never include token metadata or hashes)
  - `default_backup`: `True` (included in default manual backups and in `enclosure-backup-scheduler` `config` and `full` classes via `config_group_keys(DEFAULT_BACKUP_GROUP_KEYS, HISTORY_DB_KEY)`)
  - `default_debug`: `False`
  - `restore_mode`: `"file"`
  - `sensitive`: see Open Question 4 (recommended `False` matching `config_file`, since `mcp-tokens.json` stores only salted hashes of 256-bit random secrets and Admin defaults to encrypted backups).
- Add `MCP_TOKENS_KEY` to `JSON_STATE_GROUP_KEYS` in `history_service/system_backup.py` so `check_json_state` (`app/services/json_state_budget.py`) bounds byte size, item count, and nesting depth during backup inspection and restore, and validate the token-file schema before replacing `/app/config/mcp-tokens.json` with mode `0o640` and `APP_GID` ownership.
- Add `"mcp_tokens": Path(config_root / "mcp-tokens.json")` to the `hashed` map in `history_service/backup_scheduler/main.py:build_scheduler` so creating or revoking a token triggers a config-on-change backup.
- **Exclude from backups:** `/app/data/mcp-token-usage.json` and `/app/data/mcp-audit.jsonl`. `last_used_at` mutates continuously (same reason `slot_detail_cache.json` is excluded from `JSON_STATE_SNAPSHOT_FILES` in `history_service/backup_scheduler/main.py`), and restoring old audit entries over live audit history would corrupt incident timelines.

## 4. Transport, stdio wrapper, and deployment

### 4.1 Streamable HTTP `/mcp` on `enclosure-ui` (#1838)

- **Host service and port:** Mounted on `enclosure-ui` (`app/main.py`, container port `8000`, published `APP_PORT` default `8080`) at `/mcp`. No new container port or Compose volume is required.
- **Disabled by default:** An ASGI gate wrapping `/mcp` checks:
  1. If `MCP_ENABLED` is explicitly `false` (`0`, `no`, `off`), return `404 Not Found` immediately.
  2. Otherwise (`MCP_ENABLED=auto`, the default), check `/app/config/mcp-tokens.json` (via the mtime/size/inode cache). If the file is missing or contains zero active (non-revoked, non-expired) tokens, return `404 Not Found` with no `WWW-Authenticate` header.
  3. When at least one active token exists, `/mcp` accepts MCP Streamable HTTP requests authenticated by `Authorization: Bearer <token>`.
- **Origin-independent for agents, browser-safe against DNS rebinding:** `/mcp` does not require `ADMIN_AUTH_MODE=basic`, cookies, `APP_PUBLIC_ORIGIN`, or `ADMIN_ALLOWED_HOSTS` for normal non-browser MCP clients that send no `Origin` header. If an `Origin` header *is* present (a browser page attempting cross-site or DNS-rebinding access to `localhost:8080/mcp`), `/mcp` rejects the request with HTTP `403 Forbidden` (because MCP clients are non-browser agents; browsers use the UI).
- **MCP Python SDK and hashed lock:** Pin the official `mcp` Python SDK in `requirements.txt` and regenerate `requirements.lock` via `pip-compile --generate-hashes` (installed with `--require-hashes` in `Dockerfile`). Before merging `#1838`, audit the exact transitive dependency delta (`httpx`, `httpx-sse`, `sse-starlette`, `jsonschema`, etc.), confirm zero license or CVE regressions, verify Python 3.12 and 3.14 compatibility (matching CI), and wire any SDK session-manager lifecycle into `app/main.py`'s `lifespan` context manager. Recommend stateless Streamable HTTP mode (`stateless_http=True`, see Open Question 7) so container restarts never break client sessions and no server-side session table can be exhausted.
- **Tool visibility per scope:** `tools/list` filters the advertised tool set to the authenticated token's scope (`read_led` tokens see only `read_led` tools; `full` tokens see both `read_led` and `full` tools). `tools/call` independently enforces scope authorization on every invocation so calling a hidden `full` tool with a `read_led` token returns a deterministic `403` / `scope_denied` error and logs an audit entry.

### 4.2 Admin delegation for `full`-scope Admin tools (#1840)

Because `enclosure-ui` mounts `/app/config` read-only and has neither `/app/history` nor `/app/backup-api/scheduler.sock`, `enclosure-ui` delegates Admin-owned `full` tools to `enclosure-admin` over the existing `ADMIN_SERVICE_URL` (`http://enclosure-admin:8002` in `docker-compose.yml`):

- `enclosure-ui` forwards the caller's `Authorization: Bearer <token>` and `X-Request-ID` to internal Admin MCP dispatch routes (or existing `/api/admin/*` routes) on `enclosure-admin`.
- In `admin_service/main.py:enforce_admin_authentication`, Bearer tokens are accepted **only** when:
  1. The path is NOT under `/api/admin/mcp-tokens` or `/api/admin/mcp-audit` (those strictly require human Admin auth and reject Bearer tokens with `403`).
  2. `admin_service` independently verifies the Bearer token against `/app/config/mcp-tokens.json`, confirming it is non-revoked, non-expired, and has `scope == "full"`.
  3. No `Origin` or `Referer` header is present (headerless service-to-service call).
- If `enclosure-admin` is stopped (for example after `ADMIN_AUTO_STOP_SECONDS=3600` or when the `admin` Compose profile is not started), `enclosure-ui` returns a structured refusal `{"ok": false, "error": "admin_service_unavailable", "detail": "The Admin service is stopped or unreachable. Start the admin profile to run Admin-scoped MCP tools."}` without attempting to start containers or fall back to local writes.

### 4.3 Stdio wrapper for local clients (#1841)

Provide a lightweight stdio-to-Streamable-HTTP bridge (`app/mcp_stdio.py`, runnable as `python -m app.mcp_stdio`, plus a small dependency-minimal standalone script `scripts/tnj_mcp_stdio.py` fetchable by commit SHA like `docs/AGENT_INSTALL.md` prescribes) for local clients such as Claude Code, Codex, and Hermes:

- **Arguments and token handling:**
  - `--url https://jbod-mcp.example.test/mcp` (or `TNJ_MCP_URL`).
  - Token supplied exclusively via `--token-file /path/to/token` (`TNJ_MCP_TOKEN_FILE`) or environment variable `TNJ_MCP_TOKEN`. The CLI has no `--token` flag and rejects any unrecognized flag that looks like a `tnjmcp_` literal, preventing process-list (`ps`) exposure.
  - When reading `--token-file`, the bridge opens with `O_NOFOLLOW`, verifies `stat.S_ISREG`, and on POSIX refuses any file with group or other permission bits (`mode & 0o077 != 0`, requiring `0600` or `0400`).
- **Framing and transport safety:**
  - Enforces a 256 KiB maximum JSON-RPC frame size on both stdin and HTTP responses; oversized frames return a JSON-RPC error without buffering unbounded memory.
  - Enforces TLS certificate verification by default (`--ca-bundle` supported; no silent fallback to unverified TLS).
  - Writes operational diagnostics only to `stderr` (never `stdout`, which carries JSON-RPC frames) and scrubs any `tnjmcp_...` substring before writing to `stderr`.

### 4.4 Deployment, private-edge exposure, and docs (#1842)

- **Docker Compose:** No new service or port. `/mcp` is served on `enclosure-ui` (`APP_PORT`, default `8080`) and stays `404` until an operator creates a token in Admin. Operators who want to bind `/mcp` separately or disable it even after restoring a token-bearing backup can set `MCP_ENABLED=false` in `.env`.
- **Kubernetes and production private edge:**
  - Expose `/mcp` **only** on a private-edge route or dedicated internal hostname (for example `https://jbod-mcp.internal.example/mcp`) reachable exclusively from trusted management networks, VPNs, or approved agent namespaces.
  - Do **not** place `/mcp` behind browser SSO / ForwardAuth (such as Authentik), because agent clients authenticate with TNJ's scoped Bearer tokens rather than interactive browser sessions.
  - Explicitly deny `/mcp` on the browser-facing UI Ingress/HTTPRoute (return `404` at the edge) so browser SSO endpoints never unintentionally proxy `/mcp`, and deny `/api/admin/*` and `/api/*` on the dedicated MCP route so the private-edge MCP hostname exposes only `/mcp` (and optionally `/livez`).
  - Document a Kubernetes `NetworkPolicy` permitting ingress to `enclosure-ui:8000` from the private-edge ingress controller (and approved agent namespaces if in-cluster) and permitting ingress to `enclosure-admin:8002` from the admin ingress and `enclosure-ui` pods only when `full`-scope delegation is used.
  - Add `/mcp` to deployment boundary allowlists and to `qa/ui-routes.json` (classified `forbidden` or `internal` so the browser QA crawler never invokes `/mcp`).
- **Write-refusing deployments:** Setting `MCP_ALLOW_WRITES=false` (for read-only mirrors or demo deployments) refuses all mutating MCP tools (including `set_bay_identify_led` and all `full` write tools) with a structured `writes_disabled` refusal, even for a valid `full` token.
- **Documentation (#1842, #1669):** Add `wiki/Connect-an-AI-Agent-MCP.md` ("Connect an AI agent (MCP)") covering token scopes, creating/revoking tokens in Admin, Claude Code / Codex / Hermes stdio and HTTP client configs, private-edge exposure, confirmation rules, and safety limits. Link it from `docs/AGENT_INSTALL.md`, `wiki/Install-with-an-AI-agent.md`, `wiki/_Sidebar.md`, and `docs/ADMIN_TRUST_BOUNDARY.md`.

## 5. Confirmation model for mutating tools

Mutating tools follow three tiers matching the existing UI and Admin contracts.

### 5.1 Two-step `plan -> apply` for confirmed UI and Admin mutations

Every action that shows a confirmation dialog, preview, or diff in the UI or Admin uses a pair of MCP tools (`plan_<action>` and `apply_<action>`), modeled on `admin_service/services/backup_receipts.py:BackupInspectionReceiptStore`, `admin_service/routes.py` (`purge_previews`), and `history_service/backup_scheduler/service.py` (`PLAN_TTL_SECONDS`):

1. **`plan_<action>`** validates the request against the exact existing Pydantic model (`SystemSetupRequest`, `SystemSetupBootstrapRequest`, `DiskInventorySyncRequest`, etc.), runs any read-only preview or preflight (`preview_mapping_bundle`, `ServiceAccountBootstrapService.preflight`, `BackupScheduler.plan`, `inspect_catalog_backup`, `list_orphaned_history`), computes a SHA-256 digest of the canonical planned payload plus current target state fingerprint, and issues a single-use HMAC-SHA256-signed `plan_id` held in a bounded in-memory store (`max_plans=128`, `ttl_seconds=300`, process-local random 32-byte signing key).
2. The `plan_id` binds `(token_id, tool_name, payload_sha256, state_fingerprint, expires_at)`. It returns the impact summary (for example systems added/changed, sudoers diff, backup artifacts to delete, orphaned history row count, whether a UI restart will be required) plus `plan_id` and `expires_at`.
3. **`apply_<action>`** requires `plan_id` (plus explicit target identifiers such as `system_id` or `artifact_id`). It verifies:
   - the same `token_id` that planned the action is calling `apply` (prevents cross-token plan hijack);
   - the plan has not expired and has not already been consumed (single-use atomic pop under a lock);
   - underlying state has not drifted since planning (rechecking config revision, `expected_revision`, `import_digest`, `purge_preview_token`, or `BackupInspectionReceiptStore` admission);
   - deployment write policy and bootstrap write grants still admit the action.
4. Where an existing backend already issues its own preview receipt (`import_digest` for mapping import, `plan_token` for backup grooming, `purge_preview_token` for orphaned history purge, `inspection_receipt` for catalog backup restore), the MCP plan wrapper binds that native token directly rather than inventing a second conflicting token scheme.
5. One-time credentials for `check_system_setup` / `plan_system_bootstrap` (if passwords are permitted per Open Question 1) are **never** stored inside the plan store; if supplied at all, they are held only for the duration of the single call and never echoed, logged, or persisted.

### 5.2 Identify LED (`set_bay_identify_led`)

`set_bay_identify_led` is in `read_led` (and `full`) and matches the UI's direct bay locate button with strict safety guards:

- **Exact canonical target required:** The caller must supply `system_id`, `enclosure_id` (explicit `null` only for enclosure-less single-layout systems), `slot`, and `action` (`"identify"` or `"clear"`). It reuses the cache-only target validation from `app/routes.py:require_canonical_led_target` so MCP never falls back to a default system or default enclosure.
- **Verified write grant:** Sudo-backed LED backends (`InventoryService.SUDO_LED_BACKENDS`) check `InventoryService.require_bootstrap_writes()` before dispatch.
- **Lease gate coordination:** Dispatches through `_LedLeaseGenerationGate` (`app/routes.py`) so an MCP LED press cannot collide with an active UI-crawler lease or another concurrent press on the same bay.
- **Confirmed readback:** Returns the exact confirmation payload from `InventoryService.set_slot_led` (`identify_active`, `confirmed`, `readback_supported`, `partial`, `paths`) and records an audit event in `/app/data/mcp-audit.jsonl`. (See Open Question 6 regarding an optional server-side auto-clear safety timer.)

### 5.3 App-local reversible writes with optimistic concurrency

`save_slot_mapping` and `clear_slot_mapping` already require the 64-hex-character `expected_revision` from a prior read (`MappingRequest` in `app/models/domain.py`), rejecting stale overwrites with `409 MappingRevisionConflict`. `save_sas_fabric_alias` is single-key reversible app-local metadata. Both execute in one audited step while honoring `MCP_ALLOW_WRITES` and storage writability checks (`StorageDirectoryUnwritable`).

## 6. Test plan and rollout order

### 6.1 Rollout order of child issues

Each child ships as a small, independently reviewable PR keeping main releasable at every step:

1. **#1837 (Scoped API tokens, Admin card, audit log, backup integration):** Lands `app/mcp/tokens.py`, `app/mcp/audit.py`, Admin token routes and UI card, and `mcp_tokens` backup/restore support in `history_service/system_backup.py` and `history_service/backup_scheduler/main.py`. `/mcp` is not mounted yet, so token storage, constant-time compare, revocation, and backup/restore are verified with zero new network surface.
2. **#1838 (Streamable HTTP `/mcp`, SDK pin, bearer auth, framing/rate limits, conformance harness):** Pins the MCP SDK in `requirements.txt` and `requirements.lock`, mounts `/mcp` on `app/main.py` (off unless an active token exists), registers `/mcp` in `qa/ui-routes.json`, and ships protocol conformance tests (`initialize`, `tools/list`, `tools/call`, error mapping, `Origin` refusal, rate limits, byte budgets).
3. **#1839 (`read_led` tool set and scope matrix):** Registers the 14 `read_led` tools over `InventoryRegistry`, `InventoryService`, and `HistoryBackendClient`, integrates with the #1817 per-host SSH connection budget, and adds the initial scope matrix tests. This is the first operator-usable MCP milestone.
4. **#1841 (Stdio wrapper for local clients):** Ships `app/mcp_stdio.py` / `scripts/tnj_mcp_stdio.py` and client config tests. Can proceed in parallel with #1840 once #1838 and #1839 land.
5. **#1840 (`full` tool set across UI and Admin, two-step confirmations, key-library tools):** Adds Admin Bearer-token verification (excluding `/api/admin/mcp-tokens*` and `/api/admin/mcp-audit`), the `plan -> apply` confirmation store, UI-owned and Admin-delegated `full` tools, and full scope/refusal matrix tests. Key-library MCP tools wire into #1799 through #1804 once those merge (core `full` tools need not wait if #1799 through #1804 lag; key-library tools can follow in a small add-on PR). Wire Admin robot coverage (#1796 through #1798) to exercise the same fake-appliance flows through MCP.
6. **#1842 (Deployment, private-edge exposure, and docs):** Adds Kubernetes private-edge ingress/NetworkPolicy examples, Compose notes, `wiki/Connect-an-AI-Agent-MCP.md`, updates `docs/ADMIN_TRUST_BOUNDARY.md`, and links from `docs/AGENT_INSTALL.md` (#1669).

### 6.2 Verification and CI gates

All tests use synthetic fixtures only (no live appliances or private networks) and follow `CONTRIBUTING.md` Validation Tiers 1 and 2:

- **Token & backup suite (`tests/test_mcp_tokens.py`, in #1837):** Create, show-once, salted SHA-256 verification, constant-time compare (valid, bad secret, unknown id, malformed header), immediate revocation on file change, expiry boundaries, Admin-only enforcement, backup export/inspect/restore keeping active tokens valid and revoked tokens revoked, debug bundle excluding `mcp_tokens`, and negative assertions confirming zero token secrets in logs, HTTP error responses, or audit lines.
- **Transport & conformance suite (`tests/test_mcp_transport.py`, in #1838):** `404` when no active token exists or `MCP_ENABLED=false`; `initialize`, `tools/list`, `tools/call` conformance; `403` when `Origin` header is present; `413` on oversized request bodies; response byte-budget cap and cursor pagination; prompt-injection fixture strings (control characters, fake tool instructions inside disk serial/model/SMART fields) verified to stay inside JSON data fields; per-token `429` rate limits across read, heavy-read, and mutation buckets.
- **Scope and refusal matrix (`tests/test_mcp_scope_matrix.py`, in #1839 and expanded in #1840):** Parametrized matrix covering **every registered tool × {unauthenticated, malformed, revoked, expired, `read_led`, `full`} × {normal install, `MCP_ALLOW_WRITES=false`, missing bootstrap write grant, `enclosure-admin` stopped}**. Every cell asserts exact HTTP/JSON-RPC refusal status, zero side effects on refusal, and audit record creation.
- **Confirmation and replay suite (`tests/test_mcp_confirmations.py`, in #1840):** Missing `plan_id`, expired `plan_id`, cross-token `plan_id` replay, double-apply replay, config/state drift between `plan` and `apply`, and verification that one-time setup credentials never appear in plan state, audit logs, or error payloads.
- **Stdio bridge suite (`tests/test_mcp_stdio.py`, in #1841):** Token from `TNJ_MCP_TOKEN` and `0600` file, refusal of `0644` or symlink token file, refusal of token in argv, bounded frame rejection, TLS verify failure stops closed, and token scrubbing on stderr.
- **Repository contract gates (every PR):**
  - Register every new `tests/test_mcp_*.py` module in `scripts/run_test_shard.py` (`SHARDS`, enforced by `tests/test_unittest_shards.py`).
  - Pass `tests/test_source_shape.py` (all new modules under 3,000 lines; no new `("app", "admin_service")` or `("app", "history_service")` imports).
  - Update `qa/ui-routes.json`, `qa/ui-states.json`, and regenerated `qa/ui-read-reach.json` so `qa/ui-coverage.spec.js` and `tests/js/ui_crawl_safety.test.js` pass.
  - Run `python scripts/dev_check.py --safe` (Python 3.12 and 3.14 unittest discovery, compileall, Ruff, JS checks, perf baseline).
  - Tier 2 Docker Compose matrix (#1838, #1840, #1842): verify UI-only (MCP `404` with no tokens; `read_led` works after token creation; Admin-backed `full` tools return `admin_service_unavailable` when Admin is stopped), UI + history + admin (full workflow), and robot tests (#1796 through #1798) driving fake-appliance flows through MCP.

## 7. Open questions for the owner

1. **One-time setup passwords in `check_system_setup` and `plan_system_bootstrap` (#1836, #1840).**
   - *Decision needed:* Should full-control MCP bootstrap accept one-time SSH passwords, or allow only key-file logins?
   - *Option A (recommended):* Key-file logins only (`bootstrap_key_path` referencing an operator-mounted key; refuse `bootstrap_password` and `bootstrap_sudo_password` on MCP). Plaintext appliance root/admin passwords passed in MCP tool arguments enter the calling agent's prompt/transcript history and external LLM provider logs, which TNJ cannot scrub.
   - *Option B:* Accept one-time passwords over MCP (`SecretStr`, never logged/echoed/stored in plans, passed only on the single call).
   - *Option C:* Key-file only by default, with an explicit deployment opt-in (`MCP_ALLOW_BOOTSTRAP_PASSWORDS=true`).

2. **Authentication between `enclosure-ui` (`/mcp`) and `enclosure-admin` (`:8002`) for delegated `full`-scope Admin tools (#1840).**
   - *Decision needed:* How should `enclosure-ui` authenticate delegated Admin tool calls to `enclosure-admin`?
   - *Option A (recommended):* Forward the caller's `Authorization: Bearer <token>` to `enclosure-admin`, which independently verifies the hash, expiry, revocation, and `scope == "full"` against `/app/config/mcp-tokens.json` while unconditionally rejecting Bearer tokens on `/api/admin/mcp-tokens*` and `/api/admin/mcp-audit`. Keeps one `/mcp` endpoint on `:8080`, keeps `/app/config` read-only in `enclosure-ui`, and prevents a `read_led` token or UI bug from escalating into Admin.
   - *Option B:* Replay `ADMIN_AUTH_USERNAME`/`ADMIN_AUTH_PASSWORD` Basic auth from `enclosure-ui` to `enclosure-admin`. Weaker defense-in-depth because `enclosure-admin` cannot independently verify the caller's token scope.
   - *Option C:* Host a second `/mcp` endpoint directly on `enclosure-admin` (`:8082`) for Admin tools. Forces clients and private-edge routing to expose and configure two MCP endpoints.

3. **Docker container control (`start`/`stop`/`restart`) and raw archive upload/download in `full` scope (#1840).**
   - *Decision needed:* Should `full` scope expose Docker container `start`/`stop`/`restart` (`DockerRuntimeService`) and binary backup upload/download over MCP in v1?
   - *Option A:* Include container actions (for `ui` and `history`, never `admin`, disabled in Kubernetes) and catalog-backed backup restore in `full` scope behind two-step `plan -> apply`.
   - *Option B (recommended):* Exclude container `stop`/`start`/`restart` and raw binary archive uploads from MCP v1 (or gate container control behind `MCP_ALLOW_CONTAINER_CONTROL=true`). Keep catalog backup listing, run trigger, verify, preserve, grooming, policy edit, and catalog restore (using the server's `BACKUP_ARCHIVE_PASSPHRASE_FILE` rather than passing a passphrase through LLM tool arguments). Stopping `enclosure-ui` from its own `/mcp` endpoint drops the active response stream mid-flight, and multi-MiB binary archives do not fit bounded JSON-RPC tool frames.

4. **Backup group sensitivity flag for `mcp_tokens` in `history_service/system_backup.py` (#1837).**
   - *Decision needed:* Should `MCP_TOKENS_KEY` (`config/mcp-tokens.json`) be marked `sensitive: False` or `sensitive: True` in `BACKUP_GROUP_METADATA`?
   - *Option A (recommended):* `bundle_types=("backup",)`, `default_backup=True`, `sensitive=False`. Matches `config_file` (`config/config.yaml`), excludes token data from debug bundles completely, includes token hashes in default and scheduled encrypted backups, and avoids breaking operators who explicitly set `ADMIN_ALLOW_PLAINTEXT_BACKUP_EXPORT=true` because only salted SHA-256 hashes of 256-bit random secrets are stored.
   - *Option B:* `bundle_types=("backup",)`, `default_backup=True`, `sensitive=True`. Forces `_validate_encrypted_scope` to reject plaintext exports unless the operator unchecks `mcp_tokens`.

5. **Token expiry upper bound and non-expiring tokens (#1837).**
   - *Decision needed:* Should Admin allow non-expiring tokens or cap expiry?
   - *Option A (recommended):* Default 365 days, configurable 1 to 365 days, no non-expiring option, paired with one-click overlap-safe rotation in Admin.
   - *Option B:* Default 365 days, allow up to 730 days or an explicit non-expiring checkbox.

6. **Optional auto-clear safety timer for `set_bay_identify_led` (#1839).**
   - *Decision needed:* Should MCP identify LED calls stay lit indefinitely like the browser UI button, or support a bounded auto-clear timer?
   - *Option A:* Match the UI directly (`identify` stays active until an explicit `clear` call).
   - *Option B (recommended):* Accept `auto_clear_seconds` defaulting to 300 seconds (capped at 900 seconds, with `0` explicitly disabling auto-clear for rack visits), enforced by an in-process timer clearing through `_LedLeaseGenerationGate`. Protects against crashed or compacted agent sessions leaving drive locate LEDs lit indefinitely.

7. **Streamable HTTP session mode in the MCP SDK (#1838).**
   - *Decision needed:* Run Streamable HTTP in stateless mode (`stateless_http=True`) or stateful session mode (`Mcp-Session-Id`)?
   - *Option A (recommended):* Stateless mode (`stateless_http=True`) with `GET /mcp` SSE stream disabled (`405`). Survives container restarts cleanly and eliminates server-side session exhaustion DoS; verify compatibility with Claude Code, Codex, and Hermes during #1838.
   - *Option B:* Stateful sessions with a bounded session table (for example max 32 sessions per token, 15-minute idle TTL) if any target client requires `Mcp-Session-Id`.

8. **Restoring an older backup archive that predates `mcp_tokens` (#1837).**
   - *Decision needed:* When restoring a pre-0.25 backup archive that has no `mcp_tokens` member onto an install that has active tokens, should existing `/app/config/mcp-tokens.json` be preserved or removed?
   - *Option A (recommended):* Preserve `/app/config/mcp-tokens.json` when the `mcp_tokens` group is absent from the archive manifest, and replace it only when `mcp_tokens` is present in the restored backup. Prevents a pre-0.25 config restore from unexpectedly locking out active agents.
   - *Option B:* Remove `/app/config/mcp-tokens.json` on full restore when absent, treating the archive as the complete config state.
