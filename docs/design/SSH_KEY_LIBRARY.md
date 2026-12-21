# Admin SSH key library design

Status: Design proposal (Revision 3) for epic #1794 and children #1799 through #1804.
Baseline commit: `ba107b86` (`main` after v0.24.7).

> **Revision history (draft PR #1931):**
> - **Revision 1:** Fixed B1-B6 (exact-inode legacy `id_truenas` matching including password-bearing systems; two-tier key-id charset; key-only push + saved-policy carryover preserving `write_capability()`; immutable key IDs; UI effective-binding gate before step 5; honest BWS token model, two-project ESO layout, and `bitwarden-sdk` hashed lock) and N1-N8 (monotonic tombstones + `stale_after_restore`; `#1906` collision precedence; honest Python memory drop; stat-keyed cache; ESO sync wait/force-sync; `debug/state.json` scrubbing; `0440` + `fsGroup: APP_GID`; `AuthorizedKeysFile` check). Settled fingerprint policy (§2), kubelet `..data` reader (§4), and one-release aliases + PR 3 path-field rejection (§1, §3).
> - **Revision 2:** Fixed R1/N2 (`collision` never `migratable`; **Import as new id** copy + atomic rebind), R2/N8 (Linux step 5 requires `sshd -T -C user=<svc>,host=,addr=`, confirms absence across all effective files, and verifies old-key login fails when testable), R3 (retired external keys enforced everywhere), N6 (`ssh_user` + list-based rotation hosts), R5 (`key_only` acquires stable-sibling `.lock` without publishing), R6 (dedicated internal verify listener with ESO token + `NetworkPolicy`), and R4 (Git-managed config switching question).
> - **Revision 3 (Owner decisions, Dec 21):** Applied owner decisions: made external secret stores pluggable (`KeyStoreBackend`) with local files as the always-available default; made external secret retirement operator-managed by default across every backend (pending final owner confirmation of `"BWS is yours to manage"`); finalized UI-verified old-key removal with explicit server-side, confirmation, and API/MCP refusal rails; added Admin's Kubernetes `KEY_LIBRARY_DIR` PVC and `KEY_LIBRARY_STATE_KEY` default backup group (`library.json` only, zero external private keys) with monotonic tombstones and `stale_after_restore` restore rules; trimmed obsolete text and rewrote the 3 remaining §10 questions in plain language.

This document defines the shared SSH key library, key-id binding and migration, Admin UI pickers and Keys card, pluggable external secret-store and platform-provisioned keys, multi-host key push, and guided key rotation and retirement. It builds on shipped slices without rewriting working security boundaries.

## Owner decisions (Dec 21)

1. **Pluggable external secret stores; plain local files remain the default.** Do not lock installs into Bitwarden Secrets Manager. External secret stores plug behind one small `KeyStoreBackend` interface covering Bitwarden Secrets Manager, cloud secret managers, native Kubernetes Secrets (including External Secrets Operator as a sync path), and Docker/Compose secrets, while the local-file library in `KEY_LIBRARY_DIR` stays always available (§4).
2. **Admin does not delete secrets in external stores (default for every backend).** Reading `"BWS is yours to manage"` as operator-owned store cleanup (pending final owner confirmation of this reading), Admin retires its own tracking record (`external_records[id].state = "retired"`, blocking bind, push, rotation, and pickers immediately) and displays the exact backend and secret name/path/ID for the operator to retire or delete (§4, §6 step 6).
3. **UI-verified login is required before removing an old key, with explicit anti-lockout rails.** Approved `POST /internal/ssh/verify-key` on `enclosure-ui` in every mode (Unix socket in Compose; dedicated internal-only listener with ESO Secret bearer token and `NetworkPolicy` in Kubernetes). Step 5 (`remove-old`) cannot run until verification and live UI effective-binding checks pass, requires explicit confirmation naming both keys and target hosts, and returns clear structured refusals to humans, HTTP callers, and MCP agents (§6 steps 3 and 5, §8).
4. **Kubernetes Admin PVC at `KEY_LIBRARY_DIR`, included in backups.** Approved a small ReadWriteOnce PVC for Admin's `KEY_LIBRARY_DIR` in Kubernetes. Key-library state (`library.json`, never external private keys) joins the existing default backup groups (`KEY_LIBRARY_STATE_KEY`), while `SSH_KEYS_KEY` remains encrypted-only for local private keys. Restore accumulates tombstones monotonically and marks restored in-progress rotations `stale_after_restore` so they must re-verify before removing any old key (§1, §4).

## Goals and operator rules

1. **No hand-fixing appliances.** Every step in the key lifecycle (create or import, bind to systems, verify host keys, push to all hosts, verify a successor key, remove an old key, and retire) runs through Admin and the UI. How production Git-managed `config.yaml` handles key-binding switches is open in §10 Q2; wherever a deployment uses read-only config or per-key sync manifests, Admin states that plainly, outputs copy-ready YAML, and verifies reload or sync rather than failing opaquely.
2. **No container paths in normal workflows.** Operators select keys by label and id, verified by SHA256 fingerprint. Typed file paths remain only inside a collapsed advanced override.
3. **One store, strict custody.** Admin and the UI read from one shared library contract. In Kubernetes and external secret-store deployments, Admin never writes private key material to its own disk and only the UI mounts private halves (see §4 and §10 Q1 for the read-capable store-token boundary across backends).
4. **Immutable key IDs and fail-closed verification.** A key ID identifies one key pair for its lifetime; every rotation mints a new ID so old and new keys coexist until old-key removal completes. Key reads use descriptor-pinned `O_NOFOLLOW` opens, regular-file checks, and fingerprint verification. Missing or changed keys produce explicit per-system errors and never fall back to another key.
5. **Reusable service layer.** Library, push, and rotation logic live in typed Python services so Admin routes and the planned MCP server full-control tools (#1836) call the same code paths.

## Baseline already shipped on `main`

Several prerequisites of #1794 and first slices of #1800 and #1802 are already merged. The design below extends these modules rather than duplicating them:

| Shipped work | Key files and symbols | What it already provides | Remaining gap |
| --- | --- | --- | --- |
| SCALE middleware sudo (#1793) and key merge (#1834) | `admin_service/services/account_bootstrap.py` (`_MERGE_KEYS`, `_scale_account_lookup_script`) | TrueNAS CORE/SCALE account setup merges `sshpubkey` and updates sudo grants through `midclt call user.update`. | Key-only install mode preserving receipts, key removal during rotation (#1804), and multi-host looping (#1803). |
| Bootstrap preflight (#1795 / #1807) and host-key pin (#1845) | `admin_service/services/account_bootstrap.py` (`preflight`, `trust_host_key`) | `POST /api/admin/system-setup/preflight` checks SSH auth, platform match, account state, sudo path, and strict host keys with inline pin confirmation. | Running preflight and install across all required hosts of a system (#1803). |
| Admin E2E robot (#1796, #1797) | `qa/admin-robot.spec.js`, `qa/admin-robot-scenarios.json`, `qa/fake-appliance/` | Playwright fixture mode and real `sshd` + `midclt` shim containers test bootstrap flows in CI. | Extending scenarios for key pickers, multi-host push, and rotation. |
| Platform SSH key picker (#1859) | `app/services/external_ssh_keys.py` (`ExternalSSHKeys`, `_public_line`, `check_path`, `read_manual`) | Admin reads `KEY_LIBRARY_EXTERNAL_DIR` public halves read-only, rejects symlinks on directory components and leaves plus private-key bytes, and blocks Admin login with external paths (`read_manual` follows symlinks on explicit manual paths and rechecks the resolved target per #1871). | `external.json` metadata, kubelet `..data` reader support, external-only mode, secret-store creation, incident notices, K8s sample manifests (#1802). |
| Platform key IDs and UI resolution (#1906) | `app/config.py` (`SSHConfig.key_id`), `app/services/external_ssh_keys.py` (`platform_key_binding`, `open_platform_key`), `app/services/ssh_probe.py` (`_platform_key_file`) | `ssh.key_id` takes precedence over `ssh.key_path`; UI opens platform keys via pinned `/proc/self/fd/<fd>`; Admin preselects configured platform keys and preserves `key_id` on unrelated saves. | Extending `key_id` to managed and imported keys, changing `SSHConfig.key_path` default to empty with exact-inode legacy compatibility, one-click migration (#1800). |
| Known Hosts backup group (#1897) | `history_service/backup_known_hosts.py` (`sources`, `validate_restore_paths`, `open_source`), `history_service/system_backup.py` | Safe descriptor-pinned backup source opens, local-settings-bound restore target validation, and directory-group ownership boundaries (`SSH_KEYS_KEY` vs `KNOWN_HOSTS_KEY`). | Adding `KEY_LIBRARY_STATE_KEY` (`library.json` in default config/full backups, zero external private keys), updating `SSH_KEYS_KEY` with monotonic tombstone restore, excluding `library.lock` and temp files, keeping debug bundles strictly private-key-free (#1799). |

## 1. Shared key library store (#1799)

### Store location and file layout

The library root comes from `KEY_LIBRARY_DIR` (environment variable or `app` setting), defaulting to `<config dir>/ssh` (`Path(settings.config_file).parent / "ssh"`). Operator HTTP requests never supply or override the store path.

In Docker Compose, `./config` is mounted read-write at `/app/config` in Admin and read-only at `/app/config` in the main UI and backup services, while `./config/ssh` also stays mounted read-only at `/run/ssh` for legacy compatibility. Both Admin and the UI therefore see the exact same directory under `/app/config/ssh` by default.

Layout inside `KEY_LIBRARY_DIR`:

```text
<KEY_LIBRARY_DIR>/
  library.json        # 0640 manifest (schema tnj-key-library-v1)
  library.lock        # 0640 stable sibling flock file
  id_storage_a        # 0640 private key (OpenSSH/PEM, unencrypted)
  id_storage_a.pub    # 0644 OpenSSH public key line
  id_retired_old.pub  # 0644 kept after retirement; private file deleted
```

### Permissions and descriptor safety

Every file and directory is created with its final mode from the start, never passing through a permissive umask (matching `app/services/atomic_write.py::write_atomically` and `app/services/bootstrap_grants.py::recording_bootstrap`):

| Path | Mode | Owner / group | Notes |
| --- | --- | --- | --- |
| `KEY_LIBRARY_DIR` | `0750` | `root` or `APP_UID`, group `APP_GID` | Group traverse allows UI and backup workers (`APP_GID`) to read without world access. |
| Private key `<id>` | `0640` | `root` or `APP_UID`, group `APP_GID` | Written via `write_atomically(..., binary=True, mode=0o640)`. Never created broader. |
| Public key `<id>.pub` | `0644` | `root` or `APP_UID`, group `APP_GID` | Written via `write_atomically(..., binary=True, mode=0o644)`. |
| `library.json` | `0640` | `root` or `APP_UID`, group `APP_GID` | Written atomically while holding an exclusive `flock` on `library.lock`. |
| `library.lock` | `0640` | `root` or `APP_UID`, group `APP_GID` | Stable sibling inode opened with `O_CREAT \| O_RDWR \| O_NOFOLLOW \| O_NONBLOCK`; verified `S_ISREG` and `st_nlink == 1` before locking. |

All reads of `library.json`, local private keys, and local public keys follow the descriptor-pinned pattern established in `external_ssh_keys.py::_directory` and `backup_known_hosts.py::open_source`:

1. Walk each path component with `O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC`.
2. `lstat` the leaf, require `S_ISREG` and `st_nlink == 1`, and bound file size (64 KiB for private keys, 16 KiB for public keys, 2 MiB for `library.json`).
3. Open with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC`, then verify `fstat` matches `lstat` via `os.path.samestat`.
4. For private key reads in `SSHProbe`, keep the descriptor open across `client.connect` and pass `/proc/self/fd/<fd>` to Paramiko (matching `app/services/ssh_probe.py::_platform_key_file`).

External Kubernetes Secret mounts use the bounded kubelet `..data` reader rule defined in §4.

### Key IDs, immutability, collisions, and tombstones

- **Two-tier charset (B2):**
  - **New IDs (generate and import):** strict `^[a-z0-9][a-z0-9._-]{0,127}$` (normalized by lowercasing and collapsing disallowed runs to `-`, matching `SSHKeyManager._normalize_key_name`).
  - **Legacy-accepted IDs (first-load adoption and external keys):** `^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$` (matching `app/services/external_ssh_keys.py::_NAME`). This guarantees that existing `#1906` `ssh.key_id` bindings and hand-dropped files with uppercase letters or a leading `_` stay listed and resolvable after upgrade with zero renames.
  - **Unaccepted filenames:** Any candidate key file in `KEY_LIBRARY_DIR` that fails both charsets is never silently dropped. It is surfaced in `KeyLibrarySnapshot.warnings` and the Keys card with an **Import as new id** action.
- **Reserved names** rejected on generate and import: `library.json`, `library.lock`, `external.json`, `authorized_keys`, `known_hosts`, and any name ending in `.pub`, `.tmp`, `.bak`, or `.old`.
- **Immutable key IDs (design invariant, B4):** A key ID binds to one key pair for its lifetime across both local and external sources. Every rotation mints a new key ID so old and new keys coexist in the library, in Kubernetes Secrets, and on appliances until step 5 completes. In-place external key overwrites are treated as an incident (§4), never as a rotation mode.
- **Tombstones (R3):** Retiring a local key deletes only the private key file `<id>` while keeping `<id>.pub` and the manifest tombstone (`state: "retired"`, `retired_at`, `fingerprint`, `rotated_to`). Retiring an external key sets `external_records[id].state = "retired"` (with `retired_at` and `rotated_to`) in `library.json`, overriding live presence in `KEY_LIBRARY_EXTERNAL_DIR` even while the external store or sync layer still exposes the old secret. For **both** local and external retired IDs, `KeyLibrary` enforces `key_retired`: generate, import, bind (`save_system`, `migrate-bindings`), push, and rotation all refuse them, active pickers omit them, and `used_by` flags any system still bound to a retired ID.
- **External name collisions (R1, N2):** Generate and import refuse any id exposed by `KEY_LIBRARY_EXTERNAL_DIR`. If an upgrade finds an existing local file in `KEY_LIBRARY_DIR` sharing a name with an external key, preserve `#1906` resolution semantics (`external_ssh_keys.py::_legacy_platform_key` / `platform_key_binding`: explicit `ssh.key_id` -> external; `/run/ssh/<name>` -> managed) so working installs do not break on upgrade. Never rename the local file in place (which violates immutable IDs and breaks `/run/ssh/<name>` systems). Instead, mark systems pointing to the colliding local path as `collision` (never `migratable` in §2), surface both entries with a collision warning, and offer **Import as new id** to copy the local key under a fresh non-colliding ID and atomically rebind affected systems in one `_CONFIG_WRITE_LOCK` save.

### Manifest schema (`tnj-key-library-v1`)

`library.json` stores metadata for local (`managed` and `imported`) keys, deployment records for all keys (including `external` keys), pending secret-store creations, and resumable rotation jobs. Storing `keys` and `rotations` in one manifest under `library.lock` guarantees that key state changes (`active` to `rotating` to `retired`) and rotation step progress commit atomically in one `replace()`.

```json
{
  "schema_version": "tnj-key-library-v1",
  "updated_at": "2026-12-21T18:00:00Z",
  "keys": {
    "id_core_a": {
      "id": "id_core_a",
      "algorithm": "ssh-ed25519",
      "fingerprint": "SHA256:47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU",
      "public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleSyntheticKeyBlobNotReal000000000001",
      "comment": "truenas-jbod-ui:id_core_a",
      "label": "Core rack A service key",
      "source": "managed",
      "state": "active",
      "created_at": "2026-12-21T17:30:00Z",
      "updated_at": "2026-12-21T17:35:00Z",
      "retired_at": null,
      "rotated_from": null,
      "rotated_to": null,
      "deployments": [
        {
          "host": "core-a.example.test",
          "port": 22,
          "ssh_user": "jbodmap",
          "platform": "core",
          "fingerprint": "SHA256:47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU",
          "status": "installed",
          "code": null,
          "installed_at": "2026-12-21T17:35:00Z",
          "last_checked_at": "2026-12-21T17:35:00Z"
        }
      ]
    }
  },
  "external_records": {},
  "pending_external": {},
  "rotations": {}
}
```

External keys (`source: "external"`) are merged dynamically from `KEY_LIBRARY_EXTERNAL_DIR` at read time. Their `state` (`"active"` | `"retired"`), `retired_at`, `rotated_to`, `deployments`, `label` overrides, and backend metadata (`store_backend`, `store_secret_ids`, `source_ref`) live under `external_records[id]` in `library.json`. Setting `external_records[id].state = "retired"` immediately blocks binding, pushing, and active pickers while the operator retires the upstream secret (R3).

### Adoption of existing files on first load

Existing installations already have private/public key pairs under `<config dir>/ssh/` without `library.json`:

1. Scan `KEY_LIBRARY_DIR` using the existing `_is_private_key_candidate` filter, additionally skipping `library.json`, `library.lock`, and `external.json`.
2. For each candidate file not yet in `library.json`, check `path.name` against the legacy-accepted charset (`_NAME`). If it fails, emit a warning with an **Import as new id** action rather than dropping it silently.
3. Open valid candidates safely (`O_NOFOLLOW`, regular file, `st_nlink == 1`, size <= 64 KiB), derive the public key and `SHA256:` fingerprint, and read the comment from `<id>.pub` if present and valid.
4. Assign `id = path.name` (no file is renamed, fingerprints are unchanged). Set `source = "managed"` when the `.pub` comment starts with `truenas-jbod-ui:`, otherwise `source = "imported"`. Set `label = path.name` and `state = "active"`.
5. **Read-only safety:** The main UI (which mounts `/app/config` read-only) and Admin on a read-only mount adopt files in memory only and never attempt to write `library.json`. Admin persists the adopted entries to `library.json` under `library.lock` on the first writable load or mutation, leaving all key files untouched.

### Service contract: `app/services/key_library.py`

`KeyLibrary` becomes the shared backend used by both `app` and `admin_service`. Because `admin_service` already imports `app` (and `app` must not import `admin_service` per `tests/test_source_shape.py`), placing `KeyLibrary` under `app/services/key_library.py` introduces zero new cross-package imports. When `app/config.py` imports `app/services/key_library.py`, add that module path to `PUBLIC_DEMO_INPUT_PATHS` in `scripts/public_demo_inputs.py` and its mirror in `tests/test_public_demo_deterministic.py`.

Core methods:

- `list(*, settings: Settings | None = None) -> KeyLibrarySnapshot`: returns merged entries (local + external + pending secret-store), computed `used_by` system ids per key, `store_writable`, `storage_mode`, and `warnings`.
- `get(key_id: str) -> KeyRecord`: looks up one key across local and external sources.
- `resolve_private(key_id: str, *, expected_fingerprint: str | None = None) -> OpenedPrivateKey`: opens the private key descriptor via `O_NOFOLLOW` (or bounded kubelet `..data` hop for `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR`), verifies key material parses and matches the manifest fingerprint (and optional bound fingerprint per §2 policy), and returns an open file descriptor context manager plus metadata. In Admin when a key is `external`, raises `key_private_unavailable_here`.
- `resolve_public(key_id: str, *, expected_fingerprint: str | None = None) -> ResolvedPublicKey`: returns canonical OpenSSH public line, fingerprint, source, and display label. Re-verifies the file on disk against the manifest fingerprint, and when `expected_fingerprint` is supplied (required on every push, install, and rotation), fails closed (`key_fingerprint_changed`) for **all** keys including `external`.
- `generate(name: str, *, label: str | None = None) -> KeyRecord`: acquires `library.lock`, validates writability and storage mode, creates an Ed25519 pair (`0640`/`0644`), writes `library.json`, and returns the record (or delegates to the active `KeyStoreBackend` when `KEY_LIBRARY_MODE=secret-store`).
- `import_key(name: str, private_key_pem: bytes, *, label: str | None = None, comment: str | None = None) -> KeyRecord`: validates size <= 64 KiB, parses Ed25519, RSA (PEM and OpenSSH), or ECDSA private key with `password=None`. Detects encrypted/passphrase-protected headers or `TypeError`/`ValueError` from cryptography loaders and raises `key_passphrase_unsupported` with clear guidance. Writes `0640` private key, `0644` derived `.pub`, and manifest entry under `library.lock`. Never logs or echoes `private_key_pem`. Keep the `POST /api/admin/keys/import` request model behind `admin_service/main.py::validation_error_handler` (which strips `input` from HTTP 422 responses) so malformed requests never echo PEM bytes.
- `rename_label(key_id: str, label: str) -> KeyRecord`: updates `label` (max 120 printable chars).
- `record_deployment(key_id: str, deployment: KeyDeploymentRecord) -> None`: upserts the `(host, port, ssh_user)` row under `library.lock`.

Typed exception hierarchy (`KeyLibraryError(code, detail)`):

| Error code | HTTP status | Meaning |
| --- | --- | --- |
| `key_not_found` | `404` | Key id does not exist in local or external library. |
| `key_retired` | `409` | Local or external key id is tombstoned (`state: "retired"`) and cannot be bound, pushed, or rotated. |
| `key_private_unavailable_here` | `409` | Key is `external` and this service (Admin) holds only the public half. |
| `key_fingerprint_changed` | `409` | On-disk key bytes no longer match the recorded manifest, bound, or confirmed fingerprint. |
| `key_already_exists` | `409` | Active or tombstoned key with that id already exists, or collides with an external key. |
| `key_in_use` | `409` | Retire refused because systems still bind the key or hosts still have it installed. |
| `key_read_only` | `403` | Mutation requested on an `external` key. |
| `key_store_read_only` | `403` | Store mount is read-only or `KEY_LIBRARY_MODE=external-only`. |
| `key_passphrase_unsupported` | `400` | Imported private key is encrypted with a passphrase. |
| `key_invalid_format` | `400` | Oversized, malformed, unsupported algorithm, or symlink/special file. |

`SSHKeyManager` in `app/services/ssh_key_manager.py` becomes a thin compatibility wrapper delegating to `KeyLibrary` until all callers and legacy tests migrate.

### Admin API surface and deprecation window

Added in `admin_service/transport_routes.py` (classified in `tests/test_route_contracts.py` and `qa/ui-routes.json`):

| Method and path | Purpose |
| --- | --- |
| `GET /api/admin/keys` | List all keys (local, external, pending), `used_by`, `deployments`, `storage_mode`, `store_writable`, and `ssh_key_warnings`. |
| `POST /api/admin/keys/generate` | Generate a new Ed25519 key locally or in the configured secret store. |
| `POST /api/admin/keys/import` | Import an unencrypted private key (Ed25519, RSA, ECDSA); returns metadata only, never private bytes. |
| `PATCH /api/admin/keys/{id}` | Rename a key's display `label`. |
| `GET /api/admin/keys/{id}/public` | Return `{ id, algorithm, fingerprint, comment, public_key }` for copy/inspect. |
| `POST /api/admin/keys/migrate-bindings` | Bind `migratable` systems to `ssh.key_id` (or return copyable YAML if config is read-only). |
| `POST /api/admin/systems/{system_id}/keys/push` | Push a library key to all required hosts of a saved system (#1803). |
| `POST /api/admin/system-setup/keys/push` | Draft-system multi-host push before save (#1803). |
| `POST /api/admin/keys/{id}/rotate` | Start or resume a key rotation workflow (#1804). |
| `GET /api/admin/keys/{id}/rotation` | Read current resumable rotation state (#1804). |
| `POST /api/admin/keys/{id}/rotation/{step}` | Execute or retry a rotation step (`install`, `verify`, `switch`, `remove-old`, `retire`) (#1804). |
| `POST /api/admin/keys/{id}/retire` | Standalone retire when unbound and unmounted from appliances (#1804). |

**Legacy deprecation:** `/api/admin/ssh-keys`, `/api/admin/ssh-keys/generate`, and `SystemSetupBootstrapRequest.service_key_name` remain deprecated aliases for one minor release (0.25.x, removed in 0.26.0). Server rejection of client-supplied `service_key_path`/`bootstrap_key_path` (unless `allow_path_override: true`) lands in **PR 3 (`#1801`)**, not PR 1 (`#1799`), because `admin_service/static/admin.js` still sends them until the new pickers ship.

### Backup, restore, and debug bundles

- **Key-library state in default backup groups (`KEY_LIBRARY_STATE_KEY`, non-sensitive):**
  - Add `KEY_LIBRARY_STATE_KEY = "key_library_state"` (`archive_root: "config/ssh/library.json"`, `sensitive: False`, `bundle_types: ("backup",)`, `default_backup: True`, `default_debug: False`, `restore_mode: "file"`) to `history_service/system_backup.py::BACKUP_GROUP_METADATA` and `JSON_STATE_GROUP_KEYS`.
  - Because `DEFAULT_BACKUP_GROUP_KEYS` and `history_service/backup_scheduler/service.py::config_group_keys` include every non-history default group, both manual and scheduled **config** and **full** backups automatically back up `library.json` (tombstones, `deployments`, `external_records`, `pending_external`, and `rotations`) on Docker Compose and Kubernetes Admin PVCs without needing the opt-in encrypted `ssh_keys` group.
  - Private keys from external stores (`KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` or upstream secret stores) are never included in any backup group.
- **Encrypted local key backup (`SSH_KEYS_KEY`, sensitive):**
  - Keeps `ssh_keys` as `sensitive: True`, `default_backup: False` (encrypted backup required), resolving `KEY_LIBRARY_DIR` (default `<config dir>/ssh`). External destinations must match local config (`backup_known_hosts.py::validate_restore_paths`), and `backup_known_hosts.sources()` keeps `KEY_LIBRARY_DIR` in `covered`.
  - Collects local private keys and `.pub` files (plus `library.json` if `KEY_LIBRARY_STATE_KEY` is omitted, deduplicating when both groups are selected), skipping `library.lock` and `*.tmp`. Pre-library backups without `library.json` re-adopt automatically on first load with unchanged IDs and fingerprints.
- **Restore tombstone and rotation safety (N1):**
  - Applies identically when restoring `KEY_LIBRARY_STATE_KEY`, `SSH_KEYS_KEY`, or both: merge tombstones monotonically (union of local and backup `retired` entries across both `keys` and `external_records`); skip/quarantine any backup local private key whose ID is already locally tombstoned with a warning; mark restored in-progress `rotations` as `phase: "stale_after_restore"` (blocking step 5 until fresh step-3 UI verification passes); verify schema, refuse symlinks/hardlinks, preserve `0640`/`0644` modes, and flag fingerprint mismatches.
- **Debug bundles (`_collect_debug_bundle`):**
  - Remove `SSH_KEYS_KEY` from `bundle_types: ("debug",)` unconditionally so debug archives never carry private keys even if scrubbing is disabled.
  - Emit a non-secret `key_library` summary in `debug/state.json` (ids, algorithms, fingerprints, sources, states, usage counts, deployment statuses; zero private bytes or raw container paths) routed through `history_service/system_backup.py::scrub_payload` (N6). Deployment and rotation host rows use `ssh_user` (matching `DebugScrubber.USER_FIELD_NAMES`) and `host` (`HOST_FIELD_NAMES`), and the summary uses lists or key IDs (never hostnames or usernames as dict keys) so every host and user is aliased.
  - Enforce with a planted-key test asserting private key bytes, raw hostnames, and raw `ssh_user` values appear nowhere in logs, API payloads, or `debug/state.json` (values or dict keys).

## 2. System key-ID binding and reversible migration (#1800)

### Configuration schema and precedence

`#1906` already introduced `SSHConfig.key_id: str | None = None` in `app/config.py`. Issue #1800 extends it from external-only keys to the full library:

```yaml
systems:
  - id: core-a
    label: Core A
    truenas:
      platform: core
      host: https://core-a.example.test
    ssh:
      enabled: true
      host: core-a.example.test
      user: jbodmap
      key_id: id_core_a
      key_fingerprint: "SHA256:47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU"
      strict_host_key_checking: true
```

Rules:

1. **Scope:** `ssh.key_id` and optional `ssh.key_fingerprint` are supported at both top-level `ssh` (single-system legacy layout) and `systems[].ssh`.
2. **Precedence:** `key_id` always wins over `key_path` and `SSH_KEY_PATH`. When `key_id` is set and cannot be resolved, that system reports an error naming the `key_id` and pointing to the Admin Keys card; it never falls back to `key_path` or another key.
3. **Default change for `SSHConfig.key_path`:** Change the default in `app/config.py` from `"/run/ssh/id_truenas"` to `""`.
4. **Legacy implicit default compatibility (B1):** `app/config.py::load_settings` pops `defaults["ssh"]["key_path"]` so `"key_path" in ssh.model_fields_set` distinguishes an explicit setting from the legacy implicit default. On load, whenever a system has `ssh.enabled: true`, no `key_id`, and no explicit `key_path` (`"key_path" not in ssh.model_fields_set`), compute today's exact effective legacy path (`SSH_KEY_PATH` if set, otherwise `/run/ssh/id_truenas`), **even when `ssh.password` is also set** (matching `SSHProbe._client`, which passes `key_filename` and `password` together so systems with password SSH disabled still authenticate with the default key):
   - Inspect that exact file via `O_NOFOLLOW` regular-file check.
   - Bind an in-memory `key_id` (and mark the system `migratable`) **only** when that exact file resolves to the **same inode** (`os.path.samestat`) as a **local** (`managed` or `imported`) library key in `KEY_LIBRARY_DIR` **whose name does not collide with an external key** (if it collides, mark the system `collision` and keep the implicit legacy path per R1).
   - Otherwise (for example, `/run/ssh/id_truenas` exists on a mount distinct from `KEY_LIBRARY_DIR`), keep that path as an in-memory implicit legacy override so `SSHProbe` continues dialing it without triggering a missing-library error.
   - **Never** map the implicit default to an `external` key (preserving the `#1906` guard in `app/config.py::_normalize_systems`).

### Bound fingerprint policy

When `ssh.key_fingerprint` or `expected_fingerprint` differs from the key on disk:

- **Runtime SSH connects (`SSHProbe`):** Fail closed (`key_fingerprint_changed`) for `managed` and `imported` keys. For `external` keys, warn and attempt the connect (a mismatched client key fails SSH auth rather than granting access).
- **Push, install, and rotation (`KeyPushService`, `KeyRotationService`):** Fail closed (`key_fingerprint_changed`) for **all** keys, including `external`, unless the resolved fingerprint matches the operator-confirmed `expected_fingerprint`.

### Resolving keys across every SSH caller

Every SSH caller stops reading raw paths whenever `key_id` is present and resolves through `KeyLibrary`. To avoid re-reading `library.json` (up to 2 MiB) and re-hashing key files on every SSH connect in the UI, `KeyLibrary` caches parsed manifest records and verified key fingerprints keyed by `(st_dev, st_ino, st_mtime_ns)` (N4), invalidating immediately on atomic replace or drift while still opening a fresh descriptor pinned via `/proc/self/fd/<fd>` per connection.

| Caller | Location | Resolution path |
| --- | --- | --- |
| Main UI inventory, SMART, SES/SMP, LED locate | `app/services/ssh_probe.py` (`_client`), used by `inventory.py` and `inventory_registry.py` | Replace `_platform_key_file` with `_library_key_file` calling `KeyLibrary.resolve_private(key_id, expected_fingerprint=...)` -> open fd -> `/proc/self/fd/<fd>`. |
| Admin account preflight and bootstrap | `admin_service/services/account_bootstrap.py` | Service key public half via `KeyLibrary.resolve_public(service_key_id, expected_fingerprint=...)`. One-time login key (when using a library key instead of password) via `KeyLibrary.resolve_private(bootstrap_key_id)`. |
| Admin ESXi host prep | `admin_service/services/esxi_host_prep.py` | Accepts `key_id` (or advanced override `key_path`); resolves private key via `KeyLibrary.resolve_private(key_id)`. |
| Admin QuantaStor HA SSH discovery | `admin_service/route_support.py` (`enrich_quantastor_nodes_from_ssh`) | Accepts `ssh_key_id` (or override `ssh_key_path`); resolves via `KeyLibrary`. External UI-only keys return a clear message telling the operator to use a password for discovery (preserving `#1859` behavior). |
| History service | `history_service/collector.py` | Reads from main UI HTTP API (`HISTORY_SOURCE_BASE_URL`), not SSH directly. Any future direct SSH collector must use `KeyLibrary`. |

### Non-destructive, reversible migration from `key_path`

`config.yaml` is never rewritten on startup. Migration happens in three explicit stages:

1. **In-memory detection on load:** `_normalize_systems` in `app/config.py` generalizes `platform_key_binding` into `KeyLibrary.match_legacy_path(key_path, settings)`:
   - Matches explicit paths under `KEY_LIBRARY_DIR`, legacy `/run/ssh/<name>`, `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR`, or `KEY_LIBRARY_EXTERNAL_DIR` (stripping `.pub`).
   - Preserves `#1906` precedence at runtime: `/run/ssh/<name>` resolves to the local file first, and maps to an external key only if no local key with that name exists; implicit defaults follow B1's exact-inode local-only rule above.
   - **Collision guard (R1, N2):** Whenever a local key and an external key share `<name>`, mark any system referencing that local path as **`collision` (never `migratable`)**. Because writing `ssh.key_id: <name>` would resolve to the *external* key under `#1906` precedence, **Bind to library keys** must never silently switch a colliding system.
   - Records an in-memory migration state per system (`bound` | `migratable` | `collision` | `override_unmatched` | `password_only`) without mutating `config.yaml`.
2. **One-click Admin migration (`POST /api/admin/keys/migrate-bindings`) and collision resolution:**
   - For `migratable` systems, Admin displays a banner: `"N systems use key file paths that match library keys"` with **Bind to library keys**, updating each `migratable` system under `_CONFIG_WRITE_LOCK` via `SystemSetupService.save_system` field-preserving mechanics (`ssh.key_id`, `ssh.key_fingerprint`, removing redundant `ssh.key_path`, recording `system.save`).
   - For `collision` systems, Admin skips them during **Bind to library keys** and shows **Import as new id**, which copies the local key to a fresh non-colliding ID and atomically rebinds the affected systems in one `_CONFIG_WRITE_LOCK` save (leaving the original local file untouched until unbound).
   - **Reversibility and read-only config:** Operators can revert via the collapsed advanced override or a pre-migration backup. When `config.yaml` is read-only (see §10 Q2), Admin returns `{ ok: true, config_writable: false, yaml_snippet: "..." }` with copy-ready YAML unless Admin owns the key binding via a §10 Q2 overlay/`key_ref`.
3. **Unmatched `key_path` overrides:**
   - A `key_path` outside library directories stays an advanced override and displays a warning card: *"System `<id>` uses a key path outside the library"* with two actions: **Import this key** (reads the file in Admin if it is a regular non-external file, imports it into the library, and binds the system) or **Pick a library key**.

### Warnings, setup packages, and restore

- `private_key_warnings` in `app/services/ssh_key_manager.py` checks both resolved library keys (existence, regular file, `0600`/`0640` mode, owner/group, fingerprint match against `ssh.key_fingerprint`) and any remaining `key_path` overrides.
- Backup restore and offline setup package import (#1668) accept `ssh.key_id` and `ssh.key_fingerprint` cleanly. When a restored config references an external `key_id` not yet mounted, restore succeeds with a clear warning naming the missing external key instead of rolling back unrelated settings.

## 3. Admin key pickers everywhere and the Keys card (#1801)

### Keys card

Add a **Keys** card (`#admin-section-keys`) to the Setup + Maintenance view, linked from the top `Jump to:` navigation bar.

Each row in the Keys table shows:

- **Name and label:** editable display label plus immutable `id` (monospace sublabel).
- **Algorithm and fingerprint:** e.g. `ssh-ed25519`, full `SHA256:...` fingerprint with copy button.
- **Source badge:** `Created here` (`managed`), `Imported` (`imported`), or `Managed externally` (`external`, with the provider `source_label` when supplied by `external.json`).
- **State badge:** `Active`, `Rotating` (links to active rotation drawer), `Pending sync` (secret-store creation waiting for external sync), `Changed in place` (incident warning when an external key's fingerprint changed under the same id), or `Retired` (hidden behind a `Show retired keys` toggle by default).
- **Where used:** system badges derived from `settings.systems` bindings; clicking selects that system in System Setup.
- **Where installed:** host count summary (e.g. `Installed on 3 hosts`, expandable to show each `host:port`, `ssh_user`, last status, and timestamp from `deployments`).
- **Row actions:**
  - `Copy public key` (always enabled for active/rotating/retired keys).
  - `Rename` (enabled when store is writable).
  - `Push to hosts` (opens multi-host push pre-targeted at systems using this key, #1803; requires confirming `expected_fingerprint`).
  - `Rotate` (starts or resumes guided rotation by minting a new key ID, #1804). For an external key flagged `Changed in place` (B4 incident), the primary action instead reads `Install new public key on hosts` and runs #1803 recovery push with explicit fingerprint confirmation.
  - `Retire` (for local keys: deletes private file and keeps `.pub` + tombstone; for external keys: marks Admin's record `retired` and displays the exact external store item to retire; disabled with tooltip explaining bindings if in use).

Card header actions adapt to `storage_mode` and `store_writable`:

- `local` + writable: **Generate key** and **Import key** buttons.
- `secret-store` (create-capable backend): **Generate in secret store** button (naming the active backend); **Import key** hidden or disabled because Admin never stores local private keys in this mode.
- `external-only` (observe-only backends such as Docker/Compose secrets or native Kubernetes Secrets) or read-only store: info note naming the backend and explaining keys are created externally; create/import controls disabled with reason.
- Empty library state: `"No SSH keys yet. Create or import one."` (or `"No externally managed SSH keys found in KEY_LIBRARY_EXTERNAL_DIR."` in external-only mode).

### Key pickers everywhere

Replace the current 4-option `SSH Key Source` select (`setup-ssh-key-mode`), always-visible `SSH Key Path` input (`setup-ssh-key-path`), and free-text `setup-bootstrap-key-path` with library pickers:

1. **System SSH login key:** One `<select id="setup-ssh-key-id">` labeled **SSH key** containing:
   - Active library keys (`<label> (<id>, <algorithm>) · <source badge text>`, omitting both local and external `retired` keys per R3)
   - `None (password only)`
   - `Create a new key...` (when creation is allowed in the active storage mode; opens an inline name/label form, creates the key, and selects it immediately).
2. **Bootstrap service key:** `<select id="setup-bootstrap-service-key-id">` labeled **Install this key for the service account**, defaulting to the system's selected key. Shows the key's `SHA256:` fingerprint right beneath the select and sends it as `expected_fingerprint` so push/install fails closed on any drift.
3. **Bootstrap one-time login:** Radio or select for **Log in with**: `Password` (default) or `Library key` (`<select id="setup-bootstrap-login-key-id">`). External keys whose private half is absent in Admin are rendered as disabled options labeled `Unavailable in Admin (UI only)`.
4. **ESXi host prep and QuantaStor discovery:** Reuse the system's selected `key_id` picker; if the system uses an external UI-only key, show the same inline prompt explaining that Admin needs a one-time password for those two Admin-initiated SSH actions.

### Collapsed advanced override and path removal

- Remove all `/run/ssh/id_truenas` prefills from `admin_service/templates/index.html` and `admin_service/static/admin.js`.
- Add a collapsed `<details id="setup-ssh-path-override">` labeled **Use a key file path instead (advanced)** containing the free-text `SSH Key Path` input and an optional **Move this key into the library** button.
- When editing a saved system that already uses a non-library `key_path`, this `<details>` auto-opens with the saved path populated; saving without edits keeps that path intact.
- Client-to-server payloads carry `ssh_key_id`, `service_key_id`, `expected_fingerprint`, and `bootstrap_key_id`, never `runtime_private_path`. Starting in **this PR (`#1801`)** (decided in §1), the server rejects client-supplied `service_key_path` or `bootstrap_key_path` unless `allow_path_override: true` is sent explicitly from the advanced override control.

### Module structure and accessibility

`admin_service/static/admin.js` sits near its 9,750-line ceiling in `tests/test_source_shape.py` (9,337 lines at baseline). Implement the Keys card, import/generate dialogs, rotation drawer, and picker state helpers in a new module `admin_service/static/admin_keys.js` (matching the existing `admin_backups.js` and `admin_backup_model.js` split) loaded alongside `admin.js`.

All pickers use native `<select>` elements with explicit `<label for=...>` and `aria-describedby` links to fingerprint/help text, native `<details>` for the advanced override, and `role="status"` live regions for create/import/push/rotation results. Update `qa/ui-states.json` to cover empty library, single local key, read-only external key, and expanded override states, and update `qa/admin-robot.spec.js` in the same PR to assert no visible path input appears in the default flow.

## 4. Platform-provisioned keys, secret-store creation, and storage contract (#1802)

### External directory and optional `external.json`

Keep the `#1859`/`#1906` environment variables:

- `KEY_LIBRARY_EXTERNAL_DIR` (set on Admin): read-only directory of OpenSSH public key files.
- `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` (set on UI and Admin): directory where the UI mounts the matching private key files (never mounted into Admin).

Extend `KEY_LIBRARY_EXTERNAL_DIR` to accept an optional `external.json` manifest (schema `tnj-external-keys-v1`, max 256 KiB, opened through the same bounded reader as key leaves):

```json
{
  "schema_version": "tnj-external-keys-v1",
  "source_label": "Bitwarden Secrets Manager via External Secrets",
  "keys": {
    "reader-20261221": {
      "label": "Production enclosure reader",
      "public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleExternalPublicKeyBlob000000000002",
      "comment": "prod-reader",
      "source_ref": "bws:tnj-ssh-public/reader-20261221",
      "created_at": "2026-12-21T12:00:00Z"
    }
  }
}
```

Merge and safety rules:

1. If `external.json` is absent, directory scanning works exactly as shipped in `#1859`.
2. If `external.json` is present and valid, each entry's `public_key` passes `_public_line` checks (16 KiB limit, strict `load_ssh_public_key` canonical re-encode check, rejection of any `-----BEGIN` / `openssh-key-v1` / private markers). If a matching `<id>.pub` or `<id>` file also exists in `KEY_LIBRARY_EXTERNAL_DIR`, both must hold the exact same public key bytes or that entry is skipped with a warning.
3. If `external.json` is malformed, oversized, or an unpermitted symlink, log and display a warning and keep managed keys working (never crash Admin or UI startup).
4. **In-place external change detection (B4 incident handling):** Because key IDs are immutable, normal rotation always creates a new key ID. If an external key's current fingerprint differs from a recorded deployment fingerprint in `library.json` (or from `ssh.key_fingerprint` on a bound system), an external secret was overwritten in place. The Keys card highlights it as an incident (*"Public key changed in place in external store; hosts may fail SSH auth until updated"*) and offers **Install new public key on hosts** (reusing `#1803` with explicit confirmation of the new fingerprint and one-time setup credentials).

### Storage modes and pluggable secret-store interface (`KeyStoreBackend`)

Add `KEY_LIBRARY_MODE` (default `local`). The plain local-file library in `KEY_LIBRARY_DIR` stays the always-available default with zero external dependencies. External secret stores plug behind one small `KeyStoreBackend` protocol in `app/services/key_secret_store.py` so deployments are never locked into one secret manager:

- **Declared metadata and capabilities:** `backend_id`, `source_label`, and capability flags (`can_create`, `can_read_public`, `can_delete`, `observe_only`).
- **Four narrow operations:**
  1. `list_public() -> list[ExternalPublicKey]`: observes public halves (Admin never reads private halves back).
  2. `create_keypair(key_id: str, private_openssh: bytes, public_openssh: str, *, label: str, fingerprint: str) -> SecretStoreWriteReceipt`: writes a newly generated pair and returns store identifiers for `external_records[key_id]`; raises `key_store_read_only` on observe-only backends.
  3. `sync_status(pending: PendingExternalKey) -> SyncCheckResult`: reports expected sync wait and any backend-specific force-sync hint for async sync paths (such as External Secrets Operator).
  4. `retire_notice(record: ExternalKeyRecord) -> RetireInstructions`: returns the exact backend name, secret path/name/UUID, and operator cleanup steps. **Default across every backend:** Admin does not delete secrets in an external store (`can_delete = False`); it retires its own record and shows the operator what to retire.

#### Backend capability matrix (v1 vs later)

| Backend (`KEY_LIBRARY_SECRET_STORE_BACKEND`) | Ship target | Create | Read | Delete | Observe only | Deployment path |
| --- | --- | --- | --- | --- | --- | --- |
| Local file library (`local`, default) | v1 (always available) | Yes (`KEY_LIBRARY_DIR`) | Yes (public + private in shared mount) | Local private file on retire (keeps `.pub` + tombstone) | No | Default Docker Compose and PVC-managed installs; zero external dependencies. |
| Docker / Compose secrets and mounted dirs (`mounted-dir`) | v1 (`external-only`) | No | Public in Admin; private in UI only | No (operator-managed) | Yes | Covers Compose `secrets:` (`/run/secrets/...`), Swarm secrets, and read-only bind mounts. |
| Native Kubernetes Secrets (+ ESO as a sync path) (`k8s-secret`) | v1 (`external-only` observe + live refresh) | No in v1 (optional RBAC writer later) | Public Secret in Admin (`0444`); private Secret in UI (`0440` + `fsGroup`) | No (operator-managed) | Yes (in v1) | Uses bounded kubelet `..data` reader; works with direct `Secret`s or ESO syncing from any upstream store. |
| Bitwarden Secrets Manager (`bitwarden-sm`) | v1 (first write-capable plugin, `#1802`) | Yes (in-memory generate -> two BWS projects) | Public via synced Secret (Admin never reads private back; token scope in §10 Q1) | No (operator-managed; Admin shows name/UUID) | No | Pairs with ESO syncing two TNJ BWS projects into native K8s Secrets. |
| Cloud secret managers (AWS SM, GCP SM, Azure KV, HashiCorp Vault) | Later (post-v1 plugins) | Yes (native SDK/IAM; often supports true create-only policies) | Public via mounted/synced view (no private read in Admin) | No by default (operator-managed) | Optional (observe-only via ESO works in v1) | Implement `KeyStoreBackend` without changing `KeyLibrary`, pickers, push, or rotation. |

Storage modes map cleanly onto this interface:

- `local` (default): local `KEY_LIBRARY_DIR` handles generate, import, read, and local private-file retirement (`0640` in shared mount).
- `external-only`: observe-only mode (`mounted-dir` or `k8s-secret`); generate and import return `key_store_read_only`; Admin never holds private keys.
- `secret-store`: delegates generate to the configured create-capable `KeyStoreBackend` (in-memory Ed25519 generation, immediate drop of private references in a `finally` block; Python's immutable `bytes` and OpenSSL buffers cannot be reliably zeroed in place, so the boundary is never writing private bytes to Admin disk, logs, or responses, N3); import is refused by default so Admin never accepts local private keys.

#### First write-capable plugin: Bitwarden Secrets Manager + ESO sync (`bitwarden-sm`)

Two upstream constraints shape the `bitwarden-sm` plugin (B6):

1. **Token permission boundary:** Bitwarden SM grants machine accounts only `"Can read"` or `"Can read, write"` per project, with no create-only role. Project isolation (dedicated TNJ-only BWS projects) plus code discipline (tested create-only writer calls, zero read/delete calls) enforce non-read on Admin; accepting a read-capable store token across backends is open in §10 Q1.
2. **ESO discovery layout:** ESO's Bitwarden provider ignores `name.regexp`, tags, and path in `dataFrom.find`, returning a UUID-keyed map. Splitting across **two dedicated BWS projects** with separate ESO `SecretStore` machine accounts avoids a Git edit per key:
   - **Public project (`KEY_LIBRARY_SECRET_STORE_PUBLIC_PROJECT_ID`):** holds public-half JSON secrets; Admin's `ExternalSecret` uses `dataFrom.find` + `templateFrom` to render `<id>.pub` (and optional `external.json`) into Admin's read-only public Kubernetes Secret.
   - **Private project (`KEY_LIBRARY_SECRET_STORE_PRIVATE_PROJECT_ID`):** holds private-half JSON secrets; the UI's `ExternalSecret` renders `<id>` into the UI's private Kubernetes Secret (`0440` + `fsGroup: APP_GID`). Separate projects ensure Admin's ESO store cannot read private secrets.
   - **Prototype gate:** Prototype `dataFrom.find` + `templateFrom` against a pinned ESO version before coding `#1802` and ship verified manifests under `deploy/kubernetes/`. If a cluster uses explicit per-key `ExternalSecret` entries instead, Admin shows copy-ready YAML and waits in `Pending sync`.
3. **Dependency and config:** Bitwarden SM is end-to-end encrypted, so `bitwarden-sm` uses `bitwarden-sdk` gated through the hashed lock (`uv pip compile requirements.txt --universal --python-version=3.12 --generate-hashes --output-file=requirements.lock` under `uv.toml`'s `no-build = true`, plus `tests/test_container_contract.py` and `tests/test_ci_contract.py`). Configure only via env/file secrets (never `config.yaml` or browser responses): `KEY_LIBRARY_SECRET_STORE_BACKEND=bitwarden-sm`, `KEY_LIBRARY_SECRET_STORE_TOKEN_FILE` (`O_NOFOLLOW`), project IDs, optional `KEY_LIBRARY_SECRET_STORE_PREFIX` (default `tnj-ssh-`), and optional API/identity URLs for self-hosted or test stubs.
4. **Sync wait state (N5):** Admin records a public-only `pending_external[key_id]` entry (`id`, `label`, `fingerprint`, `public_key`, `created_at`, `store_backend`, `store_secret_ids`, `expected_sync_seconds`), displays the expected wait window alongside **Refresh** (auto-polling while open) and a copy-ready `kubectl annotate externalsecret <name> force-sync=$(date +%s) --overwrite` hint, and resolves automatically once `KEY_LIBRARY_EXTERNAL_DIR` exposes the matching `key_id` + `fingerprint`.

### Deployment storage contract

#### Docker Compose

Default mounts in `docker-compose.yml` and `docker-compose.nonroot.yml` require no breaking changes:

- `enclosure-admin`: `./config:/app/config` (rw) and `./config/ssh:/run/ssh:ro`.
- `enclosure-ui`: `./config:/app/config:ro` and `./config/ssh:/run/ssh:ro`.
- `enclosure-backup` and `enclosure-backup-scheduler`: `./config:/app/config:ro` with `group_add: [APP_GID]` so `0640` private keys and `library.json` are readable without root.
- `docker-compose.secrets.yml`: add commented examples for `external-only` observe mode using either bind-mounted read-only directories (`KEY_LIBRARY_EXTERNAL_DIR` in Admin, `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` in UI) or Docker Compose file-backed `secrets:` mounted under `/run/secrets/`.

#### Kubernetes

Document two supported Kubernetes profiles and ship verified sample manifests under `deploy/kubernetes/`:

1. **Kubernetes Secret projection and live refresh:**
   Kubernetes Secret volumes update atomically via a `..data` symlink to a sibling timestamped directory (`..YYYY_MM_DD_...`), which plain `O_NOFOLLOW` rejects. Rather than adding init containers and copy sidecars, extend `app/services/external_ssh_keys.py` to support kubelet's `atomic-writer` layout for both direct native Secrets and ESO-synced Secrets:
   - Open `KEY_LIBRARY_EXTERNAL_DIR` / `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` with `O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC` (`dir_fd`).
   - Open regular leaves directly with `O_NOFOLLOW`; if `<leaf>` is a symlink starting with `..data/`, validate `..data` resolves to a direct child name (`..*`, no `/` or `..`), open that child directory with `O_DIRECTORY | O_NOFOLLOW`, then open the leaf with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC` requiring `S_ISREG`, `st_nlink == 1`, and `samestat`. Reject all other symlinks.
   - Admin and UI pick up Secret updates automatically with zero sidecars (a memory-backed `emptyDir` copy sidecar remains only as an optional fallback for non-kubelet mounts).
2. **External Secrets / Native Kubernetes Secrets profile (recommended for production):**
   - `config.yaml` mounted from a ConfigMap **directory** volume (never `subPath`, which cannot observe live updates) or a writable PVC; how rotation step 4 updates system key bindings without manual Git commits is open in §10 Q2.
   - Native Kubernetes Secrets (managed directly or synced by ESO from BWS or any cloud secret manager): Admin mounts the public Secret (`defaultMode: 0444`) at `KEY_LIBRARY_EXTERNAL_DIR=/run/reader-public`; UI mounts the private Secret (`defaultMode: 0440` with pod `securityContext.fsGroup: APP_GID` for nonroot containers, N7) at `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=/run/reader-private`.
   - **Admin PVC and backup contract (decided Dec 21):** Admin runs with `KEY_LIBRARY_MODE=secret-store` (or `external-only`) and a **required** small ReadWriteOnce PVC at `KEY_LIBRARY_DIR` so `library.json` (tombstones, deployment history, `external_records`, `pending_external`, and resumable `rotations`) survives restarts and auto-stops. Mount that same PVC read-only into `enclosure-backup` / `enclosure-backup-scheduler` (with `group_add: [APP_GID]` or matching `fsGroup`) so `KEY_LIBRARY_STATE_KEY` backs up `library.json` automatically in default config and full backups without ever backing up external private keys.
   - UI runs with `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=/run/reader-private` and never mounts Admin's secret-store token or public dir.
3. **PVC-backed managed library profile:**
   - One PVC mounted at the same `KEY_LIBRARY_DIR` path (`rw` in Admin, `ro` in UI and backup pods) alongside the config PVC, included in the Kubernetes backup scope (#1676) with `config.yaml` and `known_hosts`.

Update `docs/ADMIN_TRUST_BOUNDARY.md`, `wiki/Docker-and-GHCR-Deployment.md`, `wiki/Admin-UI-and-System-Setup.md`, and `tests/test_container_contract.py` when `#1802` lands.

## 5. Multi-host key push (#1803)

### Single source of truth for target hosts and platform scope

Promote `_required_hosts(system)` in `app/services/bootstrap_grants.py` to a public function `required_ssh_hosts(system: SystemConfig) -> tuple[RequiredSSHHost, ...]`:

- Preserves the exact current selection rules:
  - Primary `system.ssh.host`, **excluded** when `system.truenas.platform == "quantastor"` and (`ha_enabled` or `ha_nodes` is non-empty) and the primary host matches the QuantaStor VIP (`_vip_identity`).
  - Every non-blank entry in `system.ssh.extra_hosts`.
  - Every non-blank `node.host` in `system.ssh.ha_nodes`.
- Deduplicates by `normalize_ssh_host`, keeping deterministic order (`primary` -> `ha_node` -> `extra_host`) and carrying each host's role and label for the UI table.
- Both `write_capability()` and multi-host push call `required_ssh_hosts(system)`. As a result, "pushed to every required host with writes enabled" and `write_capability().status == "available"` agree by construction.
- Update `write_capability()` in `app/services/bootstrap_grants.py` (surfaced via `app/services/inventory.py`) so when status is `partial` or `unavailable`, its summary lists the exact hostnames still missing or read-only.
- **Platform scope (M3):** `SystemConfig.truenas.platform` (`app/config.py`) admits `core`, `scale`, `linux`, `quantastor`, `esxi`, `ipmi`, and `proxmox`, whereas `SystemSetupBootstrapRequest.platform` (`app/models/domain.py`) omits `proxmox` (API-only per `docs/PROXMOX_VE.md`) and `account_bootstrap.py::_setup` refuses `esxi` (`ESXI_BOOTSTRAP_UNSUPPORTED_DETAIL`) and `ipmi` (`IPMI_BOOTSTRAP_UNSUPPORTED_DETAIL`). `#1803` targets `core`, `scale`, `linux`, and `quantastor` first; unsupported platforms display an explicit `Unsupported on this platform` state with a reason (see §10 Q3).

### Preserving sudo write capability (B3)

`account_bootstrap.py::_install` wraps installation in `app/services/bootstrap_grants.py::recording_bootstrap`, which publishes `unverified` on entry and only re-records `write` when `install_sudo_rules` is true and verified. Running a key-only push through `_install` as written would demote `write_capability()` to `partial` on every host, while sending default sudo fields would drop existing write grants.

`KeyPushService` solves this with two explicit modes:

1. **Key-only install mode (`mode: "key_only"`, default for key re-push and `#1804` step 2):** Acquires the same per-account stable-sibling `.lock` file used by `app/services/bootstrap_grants.py::recording_bootstrap` (R5, serializing against concurrent System Setup bootstraps so `user.query` -> `user.update` cannot race and drop a key) **without** publishing `"unverified"` or modifying the receipt file (`write` or `read` stays intact), and installs/merges the public key without touching sudoers.
2. **Full account/policy push mode (`mode: "account_and_policy"`):** Used when installing or updating sudo rules on a system. Carries forward the saved system's policy via `admin_service/services/account_bootstrap.py::saved_sudo_commands_for_system` and inspects the existing receipt (`app/services/bootstrap_grants.py::_read`) so `allow_write_commands` stays `True` whenever the prior receipt is `write` (unless the operator explicitly disables writes).

### API and execution flow

Endpoints:

- `POST /api/admin/systems/{system_id}/keys/push` (uses the saved system's hosts, platform, port, saved sudo commands, and prior receipt state).
- `POST /api/admin/system-setup/keys/push` (draft-system variant accepting editor host/HA/extra-host fields, matching current single-host bootstrap before first save).

Request fields:

- `key_id` (or explicit `service_key_path` when `allow_path_override: true`) and required `expected_fingerprint` (operator-confirmed fingerprint shown in Admin; fails closed for all keys per §2)
- `mode`: `"key_only"` or `"account_and_policy"`
- `service_user`, `service_shell`, `service_home` (CORE only)
- Policy fields (used only in `"account_and_policy"` mode): `install_sudo_rules`, `allow_write_commands`, `remove_other_sudo_grants`, `sudo_commands`
- One-time login: `bootstrap_user` plus either `bootstrap_password` or `bootstrap_key_id`
- Optional `hosts: list[str] | None` for retrying a subset (validated to be a subset of `required_ssh_hosts`, rejecting arbitrary destinations)

Execution in a new service module `admin_service/services/key_push.py` (`KeyPushService`):

1. Resolve the service public key once via `KeyLibrary.resolve_public(key_id, expected_fingerprint=payload.expected_fingerprint)`. Fail closed on any fingerprint mismatch for all keys (local and external).
2. Validate the requested host subset against `required_ssh_hosts` and reject unsupported platforms cleanly.
3. Run hosts with bounded concurrency (at most 2 concurrent SSH sessions via a bounded executor/semaphore, serialized per normalized host). A failure on one host never cancels or skips the others.
4. For each host:
   - Resolve its `known_hosts_path` via `bootstrap_ssh_target`.
   - Run `ServiceAccountBootstrapService.preflight` and then either the key-only installer (preserving receipts) or `bootstrap_service_account` with carried-forward saved policy.
   - Record the per-host outcome in `library.json` `deployments` under `library.lock` (`host`, `port`, `ssh_user`, `platform`, `fingerprint`, `status`, `code`, `installed_at`, `last_checked_at`).
5. Drop references to one-time credentials before returning. Credentials are never written to `config.yaml`, `library.json`, receipts, or logs.

### Response shape and UI table

Response returns:

- `summary`: `{ total, succeeded, failed, host_key_review, text: "2 of 3 hosts done" }`
- `write_capability`: fresh `write_capability()` evaluation for saved systems (`available` / `partial` / `unavailable` with missing hosts named)
- `results`: ordered list of per-host rows: `{ host, role, label, port, preflight_status, status ("installed"|"already_present"|"restricted"|"host_key_review"|"failed"), code, changes, guidance, fingerprint, previous_fingerprint }`

In Admin, the **Push key to all hosts** panel renders this table with per-row actions:

- On `host_key_review`: inline **Trust this host key** / **Replace saved host key** button (calls existing `POST /api/admin/ssh-keys/trust-host` for that exact host) followed by **Retry this host**.
- On `failed`: exact preflight/bootstrap remediation text and a **Retry this host** button that re-submits only `hosts: [row.host]` and updates only that row, its receipt, and the summary line.

## 6. Key rotation and retirement (#1804)

### Resumable state machine and immutability invariant

**Invariant (B4):** Key IDs are immutable. Every rotation (local or secret-store) mints a brand-new `new_key_id` so old and new keys coexist in the library, in Kubernetes Secrets, and on every appliance until step 5 completes. There is no same-id rotation mode; an out-of-band external overwrite under an existing `key_id` is handled as an incident via §4/§5.

Rotation is a guided sequence launched from the Keys card and stored in `library.json` under `rotations[rotation_id]`. Every host completion and phase transition commits atomically under `library.lock`, so an Admin restart or auto-stop resumes at the exact next incomplete host without repeating completed hosts (persisted on Admin's required Kubernetes PVC at `KEY_LIBRARY_DIR` and backed up via `KEY_LIBRARY_STATE_KEY`).

Rotation record shape:

```json
{
  "rotation_id": "rot-20261221-id_core_a",
  "old_key_id": "id_core_a",
  "new_key_id": "id_core_a-20261221",
  "old_fingerprint": "SHA256:...",
  "new_fingerprint": "SHA256:...",
  "mode": "local",
  "phase": "verifying_successor",
  "target_system_ids": ["core-a", "core-b"],
  "hosts": [
    {
      "host": "core-a.example.test",
      "port": 22,
      "ssh_user": "jbodmap",
      "platform": "core",
      "system_ids": ["core-a"],
      "installed": true,
      "verified": false,
      "old_removed": false,
      "last_code": null,
      "last_detail": null,
      "updated_at": "2026-12-21T18:10:00Z"
    }
  ],
  "created_at": "2026-12-21T18:05:00Z",
  "updated_at": "2026-12-21T18:10:00Z"
}
```

### The six steps

1. **Create successor (`creating_successor` -> `awaiting_sync` -> `installing_successor`):**
   - `local` mode: generates successor key (default name `<old_id>-<YYYYMMDD>`, editable by operator), links `new.rotated_from = old_id`, `old.rotated_to = new_id`, sets `old.state = "rotating"`, snapshots `target_system_ids` and the union of `required_ssh_hosts` across those systems (plus any active `deployments` rows).
   - `secret-store` mode: calls `KeyStoreBackend.create_keypair` for `new_key_id`, records backend identifiers (`store_backend`, `store_secret_ids`), and pauses in `awaiting_sync` until `KEY_LIBRARY_EXTERNAL_DIR` exposes `new_key_id` with matching `new_fingerprint` (showing `sync_status` wait time and force-sync hint per N5).
   - Refuses to start rotation on unsupported platforms (ESXi, Proxmox, or IPMI per §10 Q3) with a clear message and zero manual instructions.

2. **Install successor (`installing_successor`):**
   - Pushes `new_key_id`'s public key to every host with `installed == false`, calling `KeyPushService` (#1803) in **`mode: "key_only"`** with `expected_fingerprint = new_fingerprint` so sudoers and `bootstrap-grants` write receipts remain untouched (B3).
   - **Platform privilege honesty:**
     - On TrueNAS CORE and SCALE, `midclt call user.update` requires a privileged login (`root` or middleware admin); the least-privilege `jbodmap` service account deliberately does not hold `user.update` privileges, so Admin asks for one-time setup credentials (password or admin bootstrap key) rather than weakening `jbodmap`'s sudo rules.
     - On Linux and QuantaStor, when `old_key_id`'s private half is available locally in Admin and the operator only needs to append a key to `jbodmap`'s own `$HOME/.ssh/authorized_keys`, Admin can optionally connect as `jbodmap` using `old_key_id` with zero password prompt; if that fails (for example, root-owned `authorized_keys` or Admin has no private key in Kubernetes), Admin falls back cleanly to one-time credentials.

3. **Verify successor (`verifying_successor`, approved Dec 21):**
   - Because `enclosure-ui` is the real SSH consumer (Admin holds no private keys in Kubernetes, and even in Compose Admin verifying locally does not prove UI mounts, `0640` group access, or config reload), step 3 always delegates verification to an authenticated internal endpoint on `enclosure-ui` (`POST /internal/ssh/verify-key`) in **every** deployment mode.
   - **Transport isolation (R6):** In Compose, bind over a shared Unix socket (matching `history_service/backup_scheduler/main.py` and `admin_service/services/backup_scheduler_client.py`). In Kubernetes, serve `/internal/ssh/verify-key` on a **dedicated internal-only listener/port** (separate app instance that no public Service or Ingress routes to), authenticated with a bearer token from a Kubernetes Secret compared via `hmac.compare_digest`, plus a `NetworkPolicy` allowing only the Admin pod.
   - **Endpoint guardrails:** The UI validates caller auth, checks `(host, port, ssh_user)` against its own `required_ssh_hosts(system)` for `system_id` and `key_id` against its own library, rate-limits calls, opens `key_id` via `KeyLibrary.resolve_private`, connects with `allow_agent=False`, `look_for_keys=False`, and strict `known_hosts`, and runs only a fixed harmless read (`sudo -n -l` when sudo rules are configured, else `true`).
   - **Response includes effective UI binding (B5):** Returns `{ ok, code, verified_fingerprint, effective_binding: { key_id, fingerprint, last_session_fingerprint, last_session_ok } }` so Admin confirms both successor login from the UI container and which key the UI is currently bound to dial.
   - **Hard stop gate:** Any verification failure marks that host `verified = false` and blocks step 5 on that host without blocking other verified hosts.

4. **Switch systems (`switching_systems`):**
   - A system is eligible to switch only when **every** host in `required_ssh_hosts(system)` has `verified == true`.
   - Writable `config.yaml`: Admin atomically updates `ssh.key_id = new_key_id` and `ssh.key_fingerprint = new_fingerprint` under `_CONFIG_WRITE_LOCK`; the UI reloads without restart (#432).
   - Production Git-managed `config.yaml` (R4): switching behavior follows §10 Q2 (recommended Option A: Admin owns the active binding outside Git via a writable overlay or synced binding record; if `config.yaml` stays read-only from Git, Admin renders the copy-ready YAML patch and provides **Check config now** to query the UI's effective binding).

5. **Remove old key (`removing_old_key`, anti-lockout safety rails):**
   - **Three explicit safety rails (enforced server-side for Admin UI, HTTP API, and MCP agents):**
     1. **Hard verification and live UI-binding gate (no bypass):** Before any remote removal command runs on a host, `KeyRotationService` requires `host.verified == true` for `new_key_id` (`new_fingerprint`), `phase != "stale_after_restore"`, and a live `POST /internal/ssh/verify-key` check proving every system targeting `(host, port, ssh_user)` reports `effective_binding.key_id == new_key_id`, `effective_binding.fingerprint == new_fingerprint`, **and** a passing UI login session with `new_fingerprint`. Admin's own view of `settings.systems` alone is never sufficient, and no force or override flag can skip this gate.
     2. **Explicit confirmation required:** `POST /api/admin/keys/{id}/rotation/remove-old` (and the Admin confirmation dialog) requires an explicit confirmation payload (`confirm_remove_old: true`, `old_key_id`, `old_fingerprint`, `new_key_id`, `new_fingerprint`, and target `hosts`) matching the active rotation, blocking accidental clicks, stale tabs, and blind agent retries.
     3. **Clear human, API, and agent refusals:** Failing any check returns `409 Conflict` with a specific code (`rotation_verify_required`, `rotation_ui_binding_stale`, `rotation_stale_after_restore`, `rotation_confirmation_required`, `rotation_removal_unverified`), a plain-English `detail` naming the host and key IDs, and an explicit `next_step` naming the prerequisite to run first.
   - **Platform-specific removal scripts (`admin_service/services/key_rotation.py`):**
     - **TrueNAS CORE and SCALE:** Exclusively through `midclt call user.query` + isolated `python3 -I` filter (mirroring `_MERGE_KEYS` in `account_bootstrap.py`) + `midclt call user.update "$svc_id" '{"sshpubkey": ...}'`. Removes only lines matching `(old_algorithm, old_blob)`, refuses to commit if `(new_algorithm, new_blob)` is missing, and re-queries `user.query` to confirm absence. Direct `authorized_keys` edits on CORE/SCALE are forbidden and tested negatively.
     - **Linux and QuantaStor (R2, N8):** With the one-time privileged login, run `sshd -T -C user=<svc>,host=,addr=` so `Match` blocks and every `AuthorizedKeysFile` entry are evaluated accurately. **Refuse with guidance** if `sshd -T -C` is unavailable or returns unsupported tokens. Expand every effective `AuthorizedKeysFile` path (`%h`, `%u`, `%%`); if the old key blob appears in any file outside `$home_dir/.ssh/authorized_keys`, refuse with guidance naming the file(s) rather than editing only the default file. Otherwise verify the successor blob is present, write a timestamped `0600` backup (`authorized_keys.bak.<epoch>`), atomically replace `authorized_keys` (`0600`, owned by `svc_user`), confirm the old key blob is absent from **every** effective file, and (when the UI still holds `old_key_id`'s private half) confirm via `POST /internal/ssh/verify-key` that a login attempt with `old_key_id` fails authentication (`auth_failed`) before setting `old_removed = true`; refuse with `rotation_removal_unverified` and guidance whenever removal cannot be proven.
     - **ESXi (§10 Q3):** Refused with a clear message and zero manual instructions until a paired ESXi install + `auto-backup.sh` persistence + removal slice lands.
   - Updates `library.json` `deployments`: removes the host from `old_key_id`'s active deployments and confirms `new_key_id`'s deployment.

6. **Retire old key (`retiring` -> `retired`):**
   - Precondition: zero systems bind `old_key_id` (confirmed in both Admin and UI effective bindings), and every host in the rotation either has `old_removed == true` or was explicitly acknowledged as decommissioned/unreachable by the operator in the UI.
   - Local key: unlinks `<old_id>` private file, keeps `<old_id>.pub` and manifest tombstone (`state: "retired"`, `retired_at`, `rotated_to`), marks rotation complete.
   - External / secret-store key (every backend, decided Dec 21): sets `external_records[old_id].state = "retired"` (`retired_at`, `rotated_to`) immediately so bind, push, rotation, and active pickers reject it (`key_retired`, R3). Admin **does not delete** the secret in the external store; it displays `KeyStoreBackend.retire_notice(record)` naming the exact backend and secret name/path/UUID for the operator to retire or delete.
   - Standalone `POST /api/admin/keys/{id}/retire` enforces the same binding check and returns `409 key_in_use` naming every bound system when still referenced.

## 7. Failure modes and Admin-only recovery

Every failure leaves the system in a safe, inspectable state and gives the operator an Admin UI action to recover without hand-editing appliance files:

| Failure scenario | How it is detected | State invariant | Admin-only recovery |
| --- | --- | --- | --- |
| Admin restarts or auto-stops mid-generate or mid-import | `write_atomically` removes uncommitted `.tmp` files; `library.lock` closes on process exit. | Manifest and key pair are either both committed or neither exists. | Reload Keys card and retry generate/import. |
| Admin restarts mid-rotation | `rotations` entry persisted in `library.json` after each host and step (on Admin's required K8s PVC). | Completed hosts keep `installed`/`verified`/`old_removed` flags. | Reopen Keys card; click **Resume rotation** on the `Rotating` badge. |
| `library.json` missing or restored from pre-library backup | `KeyLibrary` detects missing manifest on load. | Existing files are never renamed or overwritten; read-only services adopt in memory. | Admin adopts files automatically on next load/write. |
| Older `library.json` restored over newer store (N1) | Restore merges tombstones and compares backup files against local tombstones. | Tombstones never shrink; retired private files are skipped/quarantined; restored rotations become `stale_after_restore`. | Review restore warnings; re-verify any `stale_after_restore` rotation before resuming. |
| `library.json` corrupt JSON or invalid schema | Strict schema validation on load raises a structured warning. | Mutations fail closed (`library_manifest_corrupt`) instead of overwriting unknown state. | Restore from backup via Admin Backup/Restore, or trigger **Rebuild manifest from key files** (preserving tombstones from backup if available). |
| Local key filename fails legacy charset (B2) | Adoption scan checks `_NAME` regex. | File is never silently dropped or renamed. | Keys card lists the warning with an **Import as new id** action. |
| Local and external key share a name on upgrade (R1, N2) | Library load detects name overlap. | Preserves `#1906` resolution; marks local-path systems `collision` (never `migratable`). | Keys card shows collision warning with **Import as new id** (copies local key and rebinds atomically). |
| Private key replaced on disk (fingerprint drift) | `resolve_private` / `resolve_public` re-hashes key and compares to manifest. | Local connects and all pushes/installs/rotations fail closed (`key_fingerprint_changed`). | Keys card flags the key; generate/import replacement or run rotation. |
| External key overwritten in place under same id (B4) | External fingerprint differs from recorded deployments / `ssh.key_fingerprint`. | Treated as an incident, not rotation; pushes require explicit confirmation of new fingerprint. | Click **Install new public key on hosts** on the flagged key to push via `#1803` with one-time setup credentials. |
| Retired local or external `key_id` (R3) | `keys[id].state` or `external_records[id].state == "retired"`. | Refused by bind, push, and rotation (`key_retired`), omitted from active pickers, and never falls back. | Edit bound system in System Setup to pick an active library key (and retire the old secret in the external store using Admin's displayed cleanup notice). |
| Read-only `config.yaml` (GitOps) or `subPath` ConfigMap lag (B5, R4) | Writability probe and UI effective-binding check on `/internal/ssh/verify-key`. | Step 5 old-key removal stays hard-blocked until UI reports the successor binding. | Resolved via §10 Q2 (Admin-owned binding overlay/`key_ref`, or apply copy-ready YAML and click **Check config now**). |
| Secret-store sync lag or ExternalSecret error (N5) | `pending_external` entry remains unmatched after expected `refreshInterval`. | Private key was never stored on Admin; old keys keep working. | Keys card shows wait window, fingerprint, copy-ready `kubectl annotate ... force-sync`, and **Refresh**. |
| Multi-host push fails on 1 of 3 hosts | Per-host preflight/bootstrap result. | Succeeding hosts keep installed key and write receipts; UI `write_capability` stays `partial` naming missing host. | Fix remediation shown in row (or click inline **Trust this host key**), then click **Retry this host**. |
| Step 5 requested before verify passes or without confirmation | Server-side gate in `KeyRotationService` (Admin UI, HTTP API, and MCP). | Returns `409` (`rotation_verify_required`, `rotation_ui_binding_stale`, `rotation_stale_after_restore`, or `rotation_confirmation_required`) with `next_step`; old key stays untouched on every host. | Run step 3 verify (and confirm switch in step 4), then submit explicit confirmation naming both keys and hosts. |
| Non-default Linux `AuthorizedKeysFile` or unprovable removal (R2, N8) | `sshd -T -C user=<svc>,host=,addr=` unavailable, old blob in extra file, or old key still authenticates. | Step 5 refuses removal and never sets `old_removed = true` when removal cannot be proven. | Admin displays the detected file(s) or probe failure and remediation guidance. |
| Existing restricted SSH key options on appliance (`key_restricted`) | `_MERGE_KEYS` / `_LINUX_KEYS` emits `TNJ_KEY_RESTRICTED=1`. | No duplicate unrestricted copy is added. | Admin warns operator to pick another key or clear restrictions intentionally. |
| Bad symlink, hardlink, or private key in `KEY_LIBRARY_EXTERNAL_DIR` | Bounded reader + `_public_line` checks. | Bad entry skipped with explicit warning; managed keys keep operating. | Fix external mount/Secret and click **Refresh** on Keys card. |
| Debug bundle requested with secrets (N6) | `SSH_KEYS_KEY` excluded; summary emits `ssh_user` + list hosts and runs `scrub_payload`. | Zero private bytes and zero raw host/user values or map keys enter a debug archive. | Operators get safe, scrubbed `key_library` summary in `debug/state.json`. |

## 8. Alignment with MCP full-control tools (#1836)

Epic #1836 exposes key library operations through the MCP server's full-control scope. Keeping all state transitions in `KeyLibrary`, `KeyPushService`, and `KeyRotationService` lets MCP tools wrap the exact same validated services without duplicating logic:

- Read tools (`keys_list`, `key_get_public`, `key_rotation_status`) return structured metadata, fingerprints, `used_by`, and `deployments`, never private material or container paths.
- Write tools (`key_generate`, `key_rename`, `keys_migrate_bindings`, `key_push`, `key_rotate_step`, `key_retire`) enforce the exact same lock, writability, mode, `expected_fingerprint`, UI-verify/binding gate, explicit confirmation payload, and structured `409` refusal (`code`, `detail`, `next_step`) rails as Admin HTTP routes, so agents cannot skip verification or lock out appliances.
- One-time appliance bootstrap passwords must remain ephemeral and out-of-band (never persisted in MCP tool logs or transcripts); MCP rotation/push tools accept either a library `bootstrap_key_id` or an operator-supplied ephemeral credential channel per #1836's security contract.

## 9. Test plan and rollout order

### Test plan by tier

All new Python test modules must be classified in `scripts/dev_check.py` (`WINDOWS_PORTABLE_TEST_MODULES` or `WINDOWS_EXCLUSIONS`) and assigned to one shard in `scripts/run_test_shard.py`.

| Child | Tier 1 (Unit, contract, JS, fixture Playwright) | Tier 2 (Fake appliance / Compose) | Tier 3 (Live disposable appliances) |
| --- | --- | --- | --- |
| #1799 Store | `tests/test_key_library.py`: first-load adoption, two-tier charset (B2), generate, import (Ed25519, RSA PEM/OpenSSH, ECDSA, passphrase/oversize refused, 422 never echoes PEM), `library.lock` concurrency, creation-time `0640`/`0644` modes, symlink/hardlink refusal, fingerprint drift, local + external `retired` enforcement (R3), `#1906` collision precedence (`collision` never `migratable` + **Import as new id**, R1/N2), read-only refusal, route tests, planted-key negative test + `debug/state.json` `scrub_payload` test proving raw hosts and `ssh_user` never leak as values or dict keys (N6). `tests/test_system_backup.py`: `KEY_LIBRARY_STATE_KEY` in default config/full backups (zero external private keys), `SSH_KEYS_KEY` encrypted round-trip, monotonic tombstones + quarantined retired key + `stale_after_restore` (N1). | Compose nonroot + backup worker test proving `APP_GID` reads `0640` private keys and `library.json`. | Backup/restore round-trip on release candidate. |
| #1800 Binding and migration | `tests/test_config*.py` and `tests/test_admin_service.py`: load matrix (`key_id` only, `key_path` library vs external vs override, both, implicit default with and without `ssh.password` + distinct `/run/ssh` mount + external `id_truenas` non-adoption per B1, `SSH_KEY_PATH` env-only), unknown/retired local & external `key_id` refusal (R3), colliding local/external path marked `collision` and skipped by `migrate-bindings` + atomic **Import as new id** rebind (R1), fingerprint policy, stat-keyed cache invalidation (N4), bind-to-library save, read-only config YAML snippet, `private_key_warnings`, setup package + backup restore acceptance. | Image-only upgrade smoke verifying existing `key_path` and implicit-default configs keep working unchanged on startup. | Upgrade check against existing multi-system config. |
| #1801 Pickers and Keys card | `tests/js/admin_keys.test.js` (picker state omitting retired local & external keys per R3, override auto-expand, create-then-select, external read-only & incident badges); `qa/admin-robot.spec.js` (asserts no visible path input in default flow); `qa/admin-draft-target-ownership.spec.js`; `qa/ui-states.json` + `qa/ui-coverage.spec.js`; server rejects `service_key_path`/`bootstrap_key_path` without `allow_path_override: true`; `tests/test_route_contracts.py` + `qa/ui-routes.json` + `qa/ui-read-reach.json`. | Fixture browser legs + Admin clean-room browser QA. | Manual visual sanity check at 1600/1920 px. |
| #1802 External keys and secret store | `tests/test_key_library.py`: `external.json` merge, mismatch/malformed/private-material refusals, kubelet `..data` bounded single-hop reader accepting timestamped child and rejecting traversal/multi-hop symlinks, in-place external change incident notice (B4), pluggable `KeyStoreBackend` registry (`mounted-dir`/Docker secrets observe-only, `k8s-secret` observe-only, `bitwarden-sm` two-project writer stub asserting create-only API calls, zero external delete calls, zero private files on Admin disk, `retire_notice` output, and `pending_external` -> synced transition). `tests/test_container_contract.py` & `tests/test_ci_contract.py` for Compose mounts, K8s `deploy/kubernetes/` Secret/ESO + Admin PVC + backup mount manifests (`0440` + `fsGroup`), and `bitwarden-sdk` hashed lock (`no-build = true`). | Compose secrets overlay smoke; ESO `dataFrom.find` + `templateFrom` prototype render check against pinned ESO version. | K8s staging sync test with native K8s Secrets / ESO + Bitwarden SM. |
| #1803 Multi-host push | `tests/test_bootstrap_write_capability.py` (parity between `required_ssh_hosts` and `write_capability`, QuantaStor VIP exclusion, missing-host summary); `tests/test_key_push.py` (multi-host fan-out, concurrency cap, partial failure isolation, single-host retry, `expected_fingerprint` fail-closed for external keys, retired external key refused per R3, `key_only` mode acquires account `.lock` without publishing `"unverified"` so `write_capability` stays `available` per B3/R5, policy mode carries forward `saved_sudo_commands_for_system`, unsupported-platform refusal, zero credential persistence). | `qa/fake-appliance/` two-container HA pair where one node has password login disabled and the second succeeds, then single-host retry clears it; verify write capability stays `available`. | Multi-host / HA push against disposable appliances. |
| #1804 Rotation and retirement | `tests/test_key_rotation.py`: 6-step state machine, immutable key IDs (B4), Admin restart resume, write-enabled system stays `available` (B3), UI verify dedicated internal listener + constant-time token + allowlist/rate-limit checks (R6), step-5 anti-lockout rails (refuses `409` with `rotation_verify_required`, `rotation_ui_binding_stale`, `rotation_stale_after_restore`, `rotation_confirmation_required` and `next_step`; zero bypass flags), CORE/SCALE removal asserts `midclt` `user.update` and zero direct `authorized_keys` edits, Linux removal requires `sshd -T -C user=<svc>,host=,addr=` (refusing when unavailable or multi-file outside `.ssh/authorized_keys`), verifies old blob absent from every effective file and old-key login fails `auth_failed` (R2/N8), external retirement sets `external_records[id].state="retired"` and emits `retire_notice` without calling external delete (R3), ESXi refusal until §10 Q3, retire-while-bound refusal. | `qa/fake-appliance/` full rotation E2E + injected verify failure + stale UI binding gate test; verify old key fails `auth_failed` after step 5. | Live rotation on disposable CORE and SCALE test appliances (`#1798`), confirming old key fails `auth_failed` and UI refresh continues uninterrupted. |

### Repository contracts that move together

Implementers must update these coupled surfaces in the same PR when touching them (per `CONTRIBUTING.md`):

- `scripts/public_demo_inputs.py` and `tests/test_public_demo_deterministic.py` when `app/config.py` imports `app/services/key_library.py`.
- `tests/test_route_contracts.py`, `qa/ui-routes.json`, and `qa/ui-read-reach.json` for every added or changed Admin/UI route (including `POST /internal/ssh/verify-key`).
- `qa/ui-states.json` and `qa/admin-robot.spec.js` for every added or changed Admin control.
- `scripts/dev_check.py` and `scripts/run_test_shard.py` for every new `tests/test_*.py` module.
- `tests/test_source_shape.py` if any file ceiling lowers or a module splits (keep `admin.js` under ceiling by placing new JS in `admin_service/static/admin_keys.js`).
- `tests/test_container_contract.py` and `tests/test_ci_contract.py` when Compose overlays, K8s manifests, or `requirements.txt`/`requirements.lock` change.

### Rollout order

Each child ships as its own bounded PR on top of the previous one:

1. **PR 1 (#1799): Key library store and API.** Introduces `app/services/key_library.py`, `library.json` + `library.lock`, two-tier charset adoption, `/api/admin/keys*` (keeping `/api/admin/ssh-keys*` as deprecated aliases for one minor release without rejecting legacy client path fields yet), `KEY_LIBRARY_STATE_KEY` default backup group (`library.json` only, zero external private keys) plus `SSH_KEYS_KEY` encrypted backup with monotonic tombstones and `stale_after_restore`, and hard private-key exclusion + `scrub_payload` for debug bundles. Zero UI changes yet.
2. **PR 2 (#1800): Key-id binding and migration.** Extends `ssh.key_id` + `ssh.key_fingerprint` to all library keys, wires every SSH caller through `KeyLibrary` with stat-keyed caching, changes `SSHConfig.key_path` default to `""` with exact-inode legacy `id_truenas` compatibility, implements the runtime vs install fingerprint policy, and adds `POST /api/admin/keys/migrate-bindings` (writable + read-only YAML modes).
3. **PR 3 (#1801): Admin Keys card and pickers everywhere.** Adds `admin_service/static/admin_keys.js`, Keys card, pickers across System Setup/Bootstrap/ESXi/QuantaStor, collapsed advanced path override, removes `/run/ssh/id_truenas` prefills, turns on server rejection of client-supplied `service_key_path`/`bootstrap_key_path` unless `allow_path_override: true`, and updates `qa/admin-robot.spec.js` and `qa/ui-states.json`.
4. **PR 4 (#1802): Pluggable external stores, secret-store creation, and K8s contract.** Adds `external.json`, kubelet `..data` bounded single-hop reader, `KEY_LIBRARY_MODE` (`local` / `external-only` / `secret-store`), pluggable `KeyStoreBackend` (`app/services/key_secret_store.py`) shipping `mounted-dir` (Docker/Compose secrets), `k8s-secret` (native K8s Secrets + ESO sync), and `bitwarden-sm` (`bitwarden-sdk` hashed lock, create-only calls, `retire_notice`), `pending_external` sync UI with force-sync hints, in-place change incident notices, verified `deploy/kubernetes/` Secret/ESO + Admin PVC + backup mount manifests, and docs.
5. **PR 5 (#1803): Multi-host key push.** Promotes `required_ssh_hosts`, adds `KeyPushService` (key-only and policy-preserving modes, `expected_fingerprint` fail-closed) and push routes, per-host table with inline trust and single-host retry, and missing-host summaries in `write_capability()`.
6. **PR 6 (#1804): Guided key rotation and retirement.** Adds `KeyRotationService`, resumable 6-step workflow in `library.json` with immutable key IDs, authenticated UI verify + effective-binding endpoint (`POST /internal/ssh/verify-key`: Unix socket in Compose, dedicated internal listener in K8s), unbypassable step-5 verification + confirmation + structured `409` refusal rails, platform-specific old-key removal (CORE/SCALE middleware, Linux/QuantaStor `sshd -T -C` + atomic exact-line + failed old-key login proof), local retirement and operator-managed external retirement notices, and fake-appliance + live rotation tests.
7. **Follow-up (0.26.0, after one minor release deprecation window):** Remove deprecated `/api/admin/ssh-keys*` and legacy `service_key_name` aliases; add post-v1 cloud secret-manager plugins behind `KeyStoreBackend` as needed.

## 10. Open questions for the owner

1. **Letting Admin use a secret-store token that can also read keys (`#1794` / `#1802`).**
   Some external secret stores (including Bitwarden Secrets Manager) do not offer a "create-only" token: any token allowed to create a new SSH key can also read existing keys in that same project or folder. (Other stores, like cloud IAM, can block reads.) Should Admin be allowed to use a read-capable token when a backend requires it, locked down to a dedicated TNJ-only project or path, so you can click **Generate key** inside Admin?
   - **Option A (Recommended):** Yes. Allow a read-capable token when a backend has no create-only option, restricted to a dedicated TNJ-only project or path, mounted only in Admin, with automated tests proving Admin's code never reads private keys back.
   - **Option B:** No. Keep Admin out of any backend that lacks a create-only token; create keys directly in the secret store and let Admin only observe public keys, push them, and guide rotation.
   - **Author (Neon) / Reviewer (Opus):** Both recommend Option A.

2. **Switching which key a system uses when production `config.yaml` lives in Git (`#1800` / `#1804`).**
   Because every rotation creates a new key ID, switching a system to the new key changes its key binding. If production `config.yaml` is read-only from Git, switching keys would normally force a manual Git commit on every rotation. Should Admin own the active key binding outside the Git config so rotations finish inside Admin with no Git commit?
   - **Option A (Recommended):** Yes. Keep systems, hosts, and policies in Git `config.yaml`, and let Admin store the active key binding in its own writable state (or a synced binding record) that Git config does not overwrite. Rotation finishes inside Admin with zero Git commits.
   - **Option B:** No, keep `config.yaml` as the single source of truth. Either mount production `config.yaml` writable on a PVC, or accept a manual Git commit during rotation (Admin prints the exact snippet and waits before removing the old key).
   - **Author (Neon) / Reviewer (Opus):** Both recommend Option A (Admin owns the key switch outside Git).

3. **Which platforms get key push and rotation in version 1 (`#1803` / `#1804`).**
   Confirm the version-1 platform line: ship TrueNAS CORE, TrueNAS SCALE, Linux, and QuantaStor first; leave ESXi for a later paired update (because ESXi needs its own install, reboot-persistence, and removal support together); and mark Proxmox (API-only) and IPMI as unsupported with a clear message.
   - **Option A (Recommended):** Yes. Ship CORE, SCALE, Linux, and QuantaStor in v1; add ESXi later as one complete slice (refusing ESXi cleanly until then); keep Proxmox and IPMI marked unsupported.
   - **Option B:** Expand v1 scope now (for example, add ESXi or Proxmox SSH support in this same wave).
   - **Author (Neon) / Reviewer (Opus):** Both recommend Option A.
