# Admin SSH key library design

Status: Design proposal for epic #1794 and children #1799 through #1804.
Baseline commit: `ba107b86` (`main` after v0.24.7).

This document defines the shared SSH key library, key-id binding and migration, Admin UI pickers and Keys card, platform-provisioned and secret-store-backed keys, multi-host key push, and guided key rotation and retirement. It builds on shipped slices without rewriting working security boundaries.

## Goals and operator rules

1. **No hand-fixing appliances.** Every step in the key lifecycle (create or import, bind to systems, verify host keys, push to all hosts, verify a successor key, remove an old key, and retire) runs through Admin and the UI. When `config.yaml` is read-only (for example, managed in Git), Admin shows copy-ready YAML and verifies reload rather than failing opaquely.
2. **No container paths in normal workflows.** Operators select keys by label and id, verified by SHA256 fingerprint. Typed file paths remain only inside a collapsed advanced override.
3. **One store, strict custody.** Admin and the UI read from one shared library contract. In Kubernetes and secret-store deployments, Admin never writes private key material to its own storage and never reads private material back from the secret store; only the UI holds private halves.
4. **Fail closed on identity or filesystem drift.** Key reads use descriptor-pinned `O_NOFOLLOW` opens, regular-file checks, and fingerprint verification. Missing or changed keys produce explicit per-system errors and never fall back to another key.
5. **Reusable service layer.** Library, push, and rotation logic live in typed Python services so Admin routes and the planned MCP server full-control tools (#1836) call the same code paths.

## Baseline already shipped on `main`

Several prerequisites of #1794 and first slices of #1800 and #1802 are already merged. The design below extends these modules rather than duplicating them:

| Shipped work | Key files and symbols | What it already provides | Remaining gap |
| --- | --- | --- | --- |
| SCALE middleware sudo (#1793) and key merge (#1834) | `admin_service/services/account_bootstrap.py` (`_MERGE_KEYS`, `_scale_account_lookup_script`) | TrueNAS CORE/SCALE account setup merges `sshpubkey` and updates sudo grants through `midclt call user.update`. | Key removal during rotation (#1804) and multi-host looping (#1803). |
| Bootstrap preflight (#1795 / #1807) and host-key pin (#1845) | `admin_service/services/account_bootstrap.py` (`preflight`, `trust_host_key`) | `POST /api/admin/system-setup/preflight` checks SSH auth, platform match, account state, sudo path, and strict host keys with inline pin confirmation. | Running preflight and install across all required hosts of a system (#1803). |
| Admin E2E robot (#1796, #1797) | `qa/admin-robot.spec.js`, `qa/admin-robot-scenarios.json`, `qa/fake-appliance/` | Playwright fixture mode and real `sshd` + `midclt` shim containers test bootstrap flows in CI. | Extending scenarios for key pickers, multi-host push, and rotation. |
| Platform SSH key picker (#1859) | `app/services/external_ssh_keys.py` (`ExternalSSHKeys`, `_public_line`, `check_path`, `read_manual`) | Admin reads `KEY_LIBRARY_EXTERNAL_DIR` public halves read-only, rejects symlinks and private-key bytes, and blocks Admin login with external paths. | `external.json` metadata, external-only mode, secret-store creation, rotation notices, K8s sample manifests (#1802). |
| Platform key IDs and UI resolution (#1906) | `app/config.py` (`SSHConfig.key_id`), `app/services/external_ssh_keys.py` (`platform_key_binding`, `open_platform_key`), `app/services/ssh_probe.py` (`_platform_key_file`) | `ssh.key_id` takes precedence over `ssh.key_path`; UI opens platform keys via pinned `/proc/self/fd/<fd>`; Admin preselects configured platform keys and preserves `key_id` on unrelated saves. | Extending `key_id` to managed and imported keys, changing `SSHConfig.key_path` default to empty, one-click migration (#1800). |
| Known Hosts backup group (#1897) | `history_service/backup_known_hosts.py` (`sources`, `validate_restore_paths`, `open_source`), `history_service/system_backup.py` | Safe descriptor-pinned backup source opens, local-settings-bound restore target validation, and directory-group ownership boundaries (`SSH_KEYS_KEY` vs `KNOWN_HOSTS_KEY`). | Including `library.json` in `SSH_KEYS_KEY`, excluding `library.lock` and temp files, keeping debug bundles strictly private-key-free (#1799). |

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
| `library.lock` | `0640` | `root` or `APP_UID`, group `APP_GID` | Stable sibling inode opened with `O_CREAT | O_RDWR | O_NOFOLLOW | O_NONBLOCK`; verified `S_ISREG` and `st_nlink == 1` before locking. |

All reads of `library.json`, private keys, and public keys follow the descriptor-pinned pattern already established in `external_ssh_keys.py::_directory` and `backup_known_hosts.py::open_source`:

1. Walk each path component with `O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC`.
2. `lstat` the leaf, require `S_ISREG` and `st_nlink == 1`, and bound file size (64 KiB for private keys, 16 KiB for public keys, 2 MiB for `library.json`).
3. Open with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC`, then verify `fstat` matches `lstat` via `os.path.samestat`.
4. For private key reads in `SSHProbe`, keep the descriptor open across `client.connect` and pass `/proc/self/fd/<fd>` to Paramiko (matching `app/services/ssh_probe.py::_platform_key_file`).

### Key IDs, collisions, and tombstones

- Allowed characters: `^[a-z0-9][a-z0-9._-]{0,127}$` (normalized by lowercasing and collapsing disallowed runs to `-`, matching `SSHKeyManager._normalize_key_name`).
- Reserved names rejected on generate and import: `library.json`, `library.lock`, `external.json`, `authorized_keys`, `known_hosts`, and any name ending in `.pub`, `.tmp`, `.bak`, or `.old`.
- **Tombstones:** Retiring a key deletes only the private key file `<id>`. Its `<id>.pub` file and its manifest entry remain with `state: "retired"`, `retired_at`, `fingerprint`, and `rotated_to`. Generate and import refuse any tombstoned id (`key_already_exists`) so historical audit trails and stale configs can never silently resolve to a new key under an old name.
- **External name collisions:** Generate and import refuse any id currently exposed by `KEY_LIBRARY_EXTERNAL_DIR`. If an upgrade finds an existing local file in `KEY_LIBRARY_DIR` that shares a name with an external key, both are surfaced with a clear configuration warning and the ambiguous id refuses resolution until the conflict is cleared (preserving `_legacy_platform_key` conservatism).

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
          "user": "jbodmap",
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
  "pending_external": {},
  "rotations": {}
}
```

External keys (`source: "external"`) are merged dynamically from `KEY_LIBRARY_EXTERNAL_DIR` at read time. Their `deployments` and `label` overrides (if set in Admin when `KEY_LIBRARY_DIR` is writable) are stored in `library.json` under an `external_records` map keyed by `id`, so Admin still tracks where externally managed keys were pushed without taking ownership of their key material.

### Adoption of existing files on first load

Existing installations already have private/public key pairs under `<config dir>/ssh/` without `library.json`:

1. Scan `KEY_LIBRARY_DIR` using the existing `_is_private_key_candidate` filter, additionally skipping `library.json`, `library.lock`, and `external.json`.
2. For each candidate file not yet in `library.json`, open it safely (`O_NOFOLLOW`, regular file, size <= 64 KiB), derive its public key and `SHA256:` fingerprint, and read the comment from `<id>.pub` if present and valid.
3. Assign `id = path.name` (no file is renamed, fingerprints are unchanged). Set `source = "managed"` when the `.pub` comment starts with `truenas-jbod-ui:`, otherwise `source = "imported"`. Set `label = path.name` and `state = "active"`.
4. **Read-only safety:** The main UI (which mounts `/app/config` read-only) and Admin on a read-only mount adopt files in memory only and never attempt to write `library.json`. Admin persists the adopted entries to `library.json` under `library.lock` on the first writable load or mutation, leaving all key files untouched.

### Service contract: `app/services/key_library.py`

`KeyLibrary` becomes the shared backend used by both `app` and `admin_service`. Because `admin_service` already imports `app` (and `app` must not import `admin_service` per `tests/test_source_shape.py`), placing `KeyLibrary` under `app/services/key_library.py` introduces zero new cross-package imports. When `app/config.py` imports `app/services/key_library.py`, that module path must also be added to `PUBLIC_DEMO_INPUT_PATHS` in `scripts/public_demo_inputs.py` and its mirror in `tests/test_public_demo_deterministic.py`.

Core methods:

- `list(*, settings: Settings | None = None) -> KeyLibrarySnapshot`: returns merged entries (local + external + pending secret-store), computed `used_by` system ids per key, `store_writable`, `storage_mode`, and `warnings`.
- `get(key_id: str) -> KeyRecord`: looks up one key across local and external sources.
- `resolve_private(key_id: str, *, expected_fingerprint: str | None = None) -> OpenedPrivateKey`: opens the private key descriptor via `O_NOFOLLOW`, verifies key material parses and matches the manifest fingerprint (and optional bound fingerprint), and returns an open file descriptor context manager plus metadata. In Admin when a key is `external`, raises `key_private_unavailable_here`.
- `resolve_public(key_id: str, *, expected_fingerprint: str | None = None) -> ResolvedPublicKey`: returns canonical OpenSSH public line, fingerprint, source, and display label. Re-verifies the file on disk against the manifest fingerprint.
- `generate(name: str, *, label: str | None = None) -> KeyRecord`: acquires `library.lock`, validates writability and storage mode, creates an Ed25519 pair (`0640`/`0644`), writes `library.json`, and returns the record (or delegates to the secret-store writer when `KEY_LIBRARY_MODE=secret-store`).
- `import_key(name: str, private_key_pem: bytes, *, label: str | None = None, comment: str | None = None) -> KeyRecord`: validates size <= 64 KiB, parses Ed25519, RSA (PEM and OpenSSH), or ECDSA private key with `password=None`. Detects encrypted/passphrase-protected headers or `TypeError`/`ValueError` from cryptography loaders and raises `key_passphrase_unsupported` with clear guidance. Writes `0640` private key, `0644` derived `.pub`, and manifest entry under `library.lock`. Never logs or echoes `private_key_pem`.
- `rename_label(key_id: str, label: str) -> KeyRecord`: updates `label` (max 120 printable chars).
- `record_deployment(key_id: str, deployment: KeyDeploymentRecord) -> None`: upserts the `(host, port, user)` row under `library.lock`.

Typed exception hierarchy (`KeyLibraryError(code, detail)`):

| Error code | HTTP status | Meaning |
| --- | --- | --- |
| `key_not_found` | `404` | Key id does not exist in local or external library. |
| `key_retired` | `409` | Key id is tombstoned; private file is deleted and cannot be bound or pushed. |
| `key_private_unavailable_here` | `409` | Key is `external` and this service (Admin) holds only the public half. |
| `key_fingerprint_changed` | `409` | On-disk key bytes no longer match the recorded manifest or bound fingerprint. |
| `key_already_exists` | `409` | Active or tombstoned key with that id already exists, or collides with an external key. |
| `key_in_use` | `409` | Retire refused because systems still bind the key or hosts still have it installed. |
| `key_read_only` | `403` | Mutation requested on an `external` key. |
| `key_store_read_only` | `403` | Store mount is read-only or `KEY_LIBRARY_MODE=external-only`. |
| `key_passphrase_unsupported` | `400` | Imported private key is encrypted with a passphrase. |
| `key_invalid_format` | `400` | Oversized, malformed, unsupported algorithm, or symlink/special file. |

`SSHKeyManager` in `app/services/ssh_key_manager.py` becomes a thin compatibility wrapper delegating to `KeyLibrary` until all callers and legacy tests migrate.

### Admin API surface

Added in `admin_service/transport_routes.py` (and classified in `tests/test_route_contracts.py` and `qa/ui-routes.json`):

| Method and path | Purpose |
| --- | --- |
| `GET /api/admin/keys` | List all keys (local, external, pending), `used_by`, `deployments`, `storage_mode`, `store_writable`, and `ssh_key_warnings`. |
| `POST /api/admin/keys/generate` | Generate a new Ed25519 key locally or in the configured secret store. |
| `POST /api/admin/keys/import` | Import an unencrypted private key (Ed25519, RSA, ECDSA); response returns metadata only, never private bytes. |
| `PATCH /api/admin/keys/{id}` | Rename a key's display `label`. |
| `GET /api/admin/keys/{id}/public` | Return `{ id, algorithm, fingerprint, comment, public_key }` for copy/inspect. |
| `POST /api/admin/keys/migrate-bindings` | Bind systems whose `key_path` matches a library key to `ssh.key_id` (or return copyable YAML if config is read-only). |
| `POST /api/admin/systems/{system_id}/keys/push` | Push a library key to all required hosts of a saved system (#1803). |
| `POST /api/admin/system-setup/keys/push` | Draft-system multi-host push before save (#1803). |
| `POST /api/admin/keys/{id}/rotate` | Start or resume a key rotation workflow (#1804). |
| `GET /api/admin/keys/{id}/rotation` | Read current resumable rotation state (#1804). |
| `POST /api/admin/keys/{id}/rotation/{step}` | Execute or retry a rotation step (`install`, `verify`, `switch`, `remove-old`, `retire`) (#1804). |
| `POST /api/admin/keys/{id}/retire` | Standalone retire when unbound and unmounted from appliances (#1804). |

Existing `/api/admin/ssh-keys` and `/api/admin/ssh-keys/generate` stay wired as deprecated aliases for one minor release (documented in the changelog) and return the same library entries plus legacy path fields for callers not yet updated.

### Backup, restore, and debug bundles

- **Encrypted backups (`SSH_KEYS_KEY` in `history_service/system_backup.py`):**
  - Continues using the `ssh_keys` directory group (`sensitive: True`, encrypted backup required).
  - Resolves source and restore directory from `KEY_LIBRARY_DIR` (default `<config dir>/ssh`). If `KEY_LIBRARY_DIR` is set outside `<config dir>`, restore validates that the local deployment configures the same destination (matching `backup_known_hosts.py::validate_restore_paths` so an archive never picks a filesystem target).
  - Collection includes `library.json`, private keys, and `.pub` files, and skips `library.lock` and `*.tmp` staging files.
  - Overlap boundary with `#1897`: `backup_known_hosts.sources()` keeps `SSH_KEYS_KEY`'s directory in `covered` so a custom `known_hosts` file inside `KEY_LIBRARY_DIR` is owned solely by `ssh_keys` when selected.
  - Restoring an older backup without `library.json` succeeds cleanly: first load adopts the restored files automatically with unchanged IDs and fingerprints.
  - Restoring a backup with `library.json` verifies schema version, refuses symlinks and hardlinks, preserves `0640`/`0644` modes, and flags any manifest/file fingerprint mismatch instead of silently trusting drifted bytes.
- **Debug bundles (`_collect_debug_bundle`):**
  - Remove `SSH_KEYS_KEY` from `bundle_types: ("debug",)` (or hard-exclude private key files even if secret scrubbing is turned off). Debug bundles are support artifacts and must never carry SSH private key bytes.
  - Instead, include a non-secret `key_library` summary inside `debug/state.json` (key ids, algorithms, fingerprints, sources, states, usage counts, deployment statuses; zero private bytes and zero raw container paths).
  - Enforce this with a planted-key test that generates a distinctive marker key, exports a debug bundle, inspects logs and API payloads, and asserts the private key bytes appear nowhere.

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
4. **Legacy implicit default compatibility:** On load, if a system has `ssh.enabled: true`, no `key_id`, no explicit `key_path` (`"key_path" not in ssh.model_fields_set`), no `SSH_KEY_PATH`, and no `ssh.password`, check whether a library key named `id_truenas` exists (or `/run/ssh/id_truenas` exists). If so, resolve it in memory to `id_truenas` and mark it as a migration candidate so existing single-system installs keep working without any startup write to `config.yaml`.

### Resolving keys across every SSH caller

Every SSH caller stops reading raw paths whenever `key_id` is present and resolves through `KeyLibrary`:

| Caller | Location | Resolution path |
| --- | --- | --- |
| Main UI inventory, SMART, SES/SMP, LED locate | `app/services/ssh_probe.py` (`_client`), used by `inventory.py` and `inventory_registry.py` | Replace `_platform_key_file` with `_library_key_file` calling `KeyLibrary.resolve_private(key_id)` -> open fd -> `/proc/self/fd/<fd>`. |
| Admin account preflight and bootstrap | `admin_service/services/account_bootstrap.py` | Service key public half via `KeyLibrary.resolve_public(service_key_id)`. One-time login key (when using a library key instead of password) via `KeyLibrary.resolve_private(bootstrap_key_id)`. |
| Admin ESXi host prep | `admin_service/services/esxi_host_prep.py` | Accepts `key_id` (or advanced override `key_path`); resolves private key via `KeyLibrary.resolve_private(key_id)`. |
| Admin QuantaStor HA SSH discovery | `admin_service/route_support.py` (`enrich_quantastor_nodes_from_ssh`) | Accepts `ssh_key_id` (or override `ssh_key_path`); resolves via `KeyLibrary`. External UI-only keys return a clear message telling the operator to use a password for discovery (preserving `#1859` behavior). |
| History service | `history_service/collector.py` | Reads from main UI HTTP API (`HISTORY_SOURCE_BASE_URL`), not SSH directly. Any future direct SSH collector must use `KeyLibrary`. |

### Non-destructive, reversible migration from `key_path`

`config.yaml` is never rewritten on startup. Migration happens in three explicit stages:

1. **In-memory detection on load:** `_normalize_systems` in `app/config.py` generalizes `platform_key_binding` into `KeyLibrary.match_legacy_path(key_path, settings)`:
   - Matches paths under `KEY_LIBRARY_DIR`, legacy `/run/ssh/<name>`, `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR`, or `KEY_LIBRARY_EXTERNAL_DIR` (stripping `.pub`).
   - Preserves `#1906` ambiguity protection: `/run/ssh/<name>` maps to a managed key first, and only maps to an external key if no managed key with that name exists.
   - Records an in-memory migration state per system (`bound` | `migratable` | `override_unmatched` | `password_only`) without mutating `config.yaml`.
2. **One-click Admin migration (`POST /api/admin/keys/migrate-bindings`):**
   - When one or more systems are `migratable`, Admin displays a banner on System Setup and the Keys card: `"N systems use key file paths that match library keys"` with a **Bind to library keys** button.
   - Clicking it updates each migratable system under `_CONFIG_WRITE_LOCK` using the same field-preserving save mechanics as `SystemSetupService.save_system`: sets `ssh.key_id` and `ssh.key_fingerprint`, removes the redundant `ssh.key_path`, leaves every unrelated field intact, and records a `system.save` entry in the config-change journal (triggering automatic config backup when enabled).
   - **Reversibility:** Operators can revert any system to a typed `key_path` via the collapsed advanced override or restore the pre-migration config backup.
   - **Read-only config (`config.yaml` not writable by Admin):** Instead of failing on write, `POST /api/admin/keys/migrate-bindings` returns `{ ok: true, config_writable: false, yaml_snippet: "..." }` and Admin displays the exact YAML diff/snippet to commit in Git.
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
- **State badge:** `Active`, `Rotating` (links to active rotation drawer), `Pending sync` (secret-store creation waiting for ExternalSecret), or `Retired` (hidden behind a `Show retired keys` toggle by default).
- **Where used:** system badges derived from `settings.systems` bindings; clicking selects that system in System Setup.
- **Where installed:** host count summary (e.g. `Installed on 3 hosts`, expandable to show each `host:port`, `user`, last status, and timestamp from `deployments`).
- **Row actions:**
  - `Copy public key` (always enabled for active/rotating/retired keys).
  - `Rename` (enabled when store is writable).
  - `Push to hosts` (opens multi-host push pre-targeted at systems using this key, #1803).
  - `Rotate` (starts or resumes guided rotation, #1804; for `external` keys with a detected fingerprint change, reads `Install new public key on hosts`).
  - `Retire` (enabled for local keys only; disabled with tooltip explaining bindings if in use).

Card header actions adapt to `storage_mode` and `store_writable`:

- `local` + writable: **Generate key** and **Import key** buttons.
- `secret-store`: **Generate in secret store** button (with a note naming the configured secret-store backend); **Import key** hidden or disabled because Admin never stores local private keys in this mode.
- `external-only` or read-only store: info note explaining keys are managed externally; create/import controls disabled with reason.
- Empty library state: `"No SSH keys yet. Create or import one."` (or `"No externally managed SSH keys found in KEY_LIBRARY_EXTERNAL_DIR."` in external-only mode).

### Key pickers everywhere

Replace the current 4-option `SSH Key Source` select (`setup-ssh-key-mode`), always-visible `SSH Key Path` input (`setup-ssh-key-path`), and free-text `setup-bootstrap-key-path` with library pickers:

1. **System SSH login key:** One `<select id="setup-ssh-key-id">` labeled **SSH key** containing:
   - Library keys (`<label> (<id>, <algorithm>) · <source badge text>`)
   - `None (password only)`
   - `Create a new key...` (when creation is allowed in the active storage mode; opens an inline name/label form, creates the key, and selects it immediately).
2. **Bootstrap service key:** `<select id="setup-bootstrap-service-key-id">` labeled **Install this key for the service account**, defaulting to the system's selected key. Shows the key's `SHA256:` fingerprint right beneath the select so the operator can verify it before clicking **Check setup** or **Set up the user**.
3. **Bootstrap one-time login:** Radio or select for **Log in with**: `Password` (default) or `Library key` (`<select id="setup-bootstrap-login-key-id">`). External keys whose private half is absent in Admin are rendered as disabled options labeled `Unavailable in Admin (UI only)`.
4. **ESXi host prep and QuantaStor discovery:** Reuse the system's selected `key_id` picker; if the system uses an external UI-only key, show the same inline prompt explaining that Admin needs a one-time password for those two Admin-initiated SSH actions.

### Collapsed advanced override and path removal

- Remove all `/run/ssh/id_truenas` prefills from `admin_service/templates/index.html` and `admin_service/static/admin.js`.
- Add a collapsed `<details id="setup-ssh-path-override">` labeled **Use a key file path instead (advanced)** containing the free-text `SSH Key Path` input and an optional **Move this key into the library** button.
- When editing a saved system that already uses a non-library `key_path`, this `<details>` auto-opens with the saved path populated; saving without edits keeps that path intact.
- Client-to-server payloads carry `ssh_key_id`, `service_key_id`, and `bootstrap_key_id`, never `runtime_private_path`. The server rejects client-supplied `service_key_path` or `bootstrap_key_path` unless `allow_path_override: true` is sent explicitly from the advanced override control.

### Module structure and accessibility

`admin_service/static/admin.js` is currently near its 9,750-line ceiling in `tests/test_source_shape.py`. Implement the Keys card, import/generate dialogs, rotation drawer, and picker state helpers in a new module `admin_service/static/admin_keys.js` (matching the existing `admin_backups.js` and `admin_backup_model.js` split) loaded alongside `admin.js`.

All pickers use native `<select>` elements with explicit `<label for=...>` and `aria-describedby` links to fingerprint/help text, native `<details>` for the advanced override, and `role="status"` live regions for create/import/push/rotation results. Update `qa/ui-states.json` to cover empty library, single local key, read-only external key, and expanded override states, and update `qa/admin-robot.spec.js` in the same PR to assert no visible path input appears in the default flow.

## 4. Platform-provisioned keys, secret-store creation, and storage contract (#1802)

### External directory and optional `external.json`

Keep the `#1859`/`#1906` environment variables:

- `KEY_LIBRARY_EXTERNAL_DIR` (set on Admin): read-only directory of regular OpenSSH public key files.
- `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` (set on UI and Admin): directory where the UI mounts the matching regular private key files (never mounted into Admin).

Extend `KEY_LIBRARY_EXTERNAL_DIR` to accept an optional `external.json` manifest (schema `tnj-external-keys-v1`, max 256 KiB, opened via `O_NOFOLLOW`, regular file, `st_nlink == 1`):

```json
{
  "schema_version": "tnj-external-keys-v1",
  "source_label": "Bitwarden Secrets Manager via External Secrets",
  "keys": {
    "reader": {
      "label": "Production enclosure reader",
      "public_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleExternalPublicKeyBlob000000000002",
      "comment": "prod-reader",
      "source_ref": "bws:project-jbod/reader",
      "rotated_at": "2026-12-20T12:00:00Z"
    }
  }
}
```

Merge and safety rules:

1. If `external.json` is absent, directory scanning works exactly as shipped in `#1859`.
2. If `external.json` is present and valid, each entry's `public_key` passes the exact same `_public_line` checks (16 KiB limit, strict `load_ssh_public_key` canonical re-encode check, rejection of any `-----BEGIN` / `openssh-key-v1` / private markers). If a matching `<id>.pub` or `<id>` file also exists in `KEY_LIBRARY_EXTERNAL_DIR`, both must hold the exact same public key bytes or that entry is skipped with a warning.
3. If `external.json` is malformed, oversized, or a symlink, log and display a warning and keep managed keys working (and do not crash Admin or UI startup).
4. **Rotation detection:** When an external key's current fingerprint differs from any recorded deployment fingerprint in `library.json` (or from `ssh.key_fingerprint` on a bound system), the Keys card highlights the key with *"Public key changed in external store"* and offers **Install new public key on its hosts** (#1803 / #1804).

### Storage modes and secret-store key creation (owner decision from #1794)

Add `KEY_LIBRARY_MODE` (default `local`):

| `KEY_LIBRARY_MODE` | Target deployment | Generate behavior | Import behavior | Private key on Admin disk |
| --- | --- | --- | --- | --- |
| `local` (default) | Docker Compose | Generates Ed25519 pair in `KEY_LIBRARY_DIR`. | Imports into `KEY_LIBRARY_DIR`. | Yes (`0640` in shared config mount). |
| `external-only` | Read-only / strictly externally provisioned installs | Refused (`key_store_read_only`). | Refused (`key_store_read_only`). | Never. |
| `secret-store` | Kubernetes / production with Bitwarden Secrets Manager | Generates Ed25519 pair in memory, writes it to configured secret store via pluggable writer, drops private bytes immediately. | Refused (or optional write-only import to secret store; default refused for simplicity). | Never. |

Secret-store writer design (`app/services/key_secret_store.py`):

- Define a narrow `SecretStoreKeyWriter` protocol with one method: `create_keypair(key_id: str, private_openssh: bytes, public_openssh: str, *, label: str) -> SecretStoreWriteReceipt`.
- First implementation: Bitwarden Secrets Manager (`KEY_LIBRARY_SECRET_STORE_BACKEND=bitwarden-sm`), configured solely via environment variables and file-backed secrets (never in `config.yaml` and never returned to the browser):
  - `KEY_LIBRARY_SECRET_STORE_TOKEN_FILE` (read at request time with `O_NOFOLLOW`, write-only machine-account token scoped to one Bitwarden SM project)
  - `KEY_LIBRARY_SECRET_STORE_PROJECT_ID` (single target project UUID)
  - `KEY_LIBRARY_SECRET_STORE_PREFIX` (optional key name prefix, default `tnj-ssh-`)
  - `KEY_LIBRARY_SECRET_STORE_API_URL` / `KEY_LIBRARY_SECRET_STORE_IDENTITY_URL` (defaults to official endpoints, overridable for self-hosted or test stubs)
- **Zero local private custody:** Admin generates the Ed25519 key in memory, sends the write-only create call(s) to Bitwarden SM, zeros/drops the private buffer in a `finally` block, and never reads private material back.
- **Sync wait state:** Admin records a public-only entry in `pending_external[key_id]` (holding `id`, `label`, `fingerprint`, `public_key`, `created_at`, `store_ref`, `sync_timeout_at`). The Keys card displays the key as **Pending secret-store sync** with a Refresh button (and auto-poll while the card is open). Once External Secrets Operator syncs the secret and the matching `key_id` + `fingerprint` appears in `KEY_LIBRARY_EXTERNAL_DIR`, the pending entry resolves automatically into the live `Managed externally` entry. Operators can already inspect or copy the public key, and once synced, bind and push it cleanly.

### Deployment storage contract

#### Docker Compose

Default mounts in `docker-compose.yml` and `docker-compose.nonroot.yml` require no breaking changes:

- `enclosure-admin`: `./config:/app/config` (rw) and `./config/ssh:/run/ssh:ro`.
- `enclosure-ui`: `./config:/app/config:ro` and `./config/ssh:/run/ssh:ro`.
- `enclosure-backup` and `enclosure-backup-scheduler`: `./config:/app/config:ro` with `group_add: [APP_GID]` so `0640` private keys and `library.json` are readable without root.
- `docker-compose.secrets.yml`: add an optional commented example mounting `./external-ssh-public:/run/ssh-external-public:ro` into Admin (`KEY_LIBRARY_EXTERNAL_DIR`) and `./external-ssh-private:/run/ssh-external-private:ro` into UI (`KEY_LIBRARY_EXTERNAL_RUNTIME_DIR`).

#### Kubernetes

Document two supported Kubernetes profiles and ship sample manifests under `deploy/kubernetes/`:

1. **Secret-store / GitOps profile (recommended for production):**
   - `config.yaml` mounted read-only from ConfigMap or GitOps sync; systems bind keys via `ssh.key_id`.
   - External Secrets Operator syncs SSH keys from Bitwarden SM into two Kubernetes Secrets (or one Secret projected by key selector): a public-only Secret for Admin and a private-key Secret for the UI.
   - Because Kubernetes projected Secret volumes use `..data` symlinks (which `O_NOFOLLOW` intentionally rejects), each pod uses a tiny init container (and optional sync sidecar for live rotation without restart; see Open Question 6) that copies regular files into a memory-backed `emptyDir` (`medium: Memory`) with mode `0644` (Admin `/run/reader-public`) or `0400`/`0640` (UI `/run/reader-private`).
   - Admin runs with `KEY_LIBRARY_MODE=secret-store` (or `external-only`), `KEY_LIBRARY_EXTERNAL_DIR=/run/reader-public`, `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=/run/reader-private`, and a small writable PVC (or `emptyDir` if deployment history does not need to persist across Admin restarts) at `KEY_LIBRARY_DIR` for `library.json` metadata and rotation state.
   - UI runs with `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=/run/reader-private` and never mounts Admin's token or public dir.
2. **PVC-backed managed library profile:**
   - One PVC mounted at the same `KEY_LIBRARY_DIR` path (`rw` in Admin, `ro` in UI) alongside the config PVC.
   - Included in the Kubernetes backup scope (#1676) together with `config.yaml` and `known_hosts`.

Update `docs/ADMIN_TRUST_BOUNDARY.md`, `wiki/Docker-and-GHCR-Deployment.md`, `wiki/Admin-UI-and-System-Setup.md`, and `tests/test_container_contract.py` when #1802 lands.

## 5. Multi-host key push (#1803)

### Single source of truth for target hosts

Promote `_required_hosts(system)` in `app/services/bootstrap_grants.py` to a public function `required_ssh_hosts(system: SystemConfig) -> tuple[RequiredSSHHost, ...]`:

- Preserves the exact current selection rules:
  - Primary `system.ssh.host`, **excluded** when `system.truenas.platform == "quantastor"` and (`ha_enabled` or `ha_nodes` is non-empty) and the primary host matches the QuantaStor VIP (`_vip_identity`).
  - Every non-blank entry in `system.ssh.extra_hosts`.
  - Every non-blank `node.host` in `system.ssh.ha_nodes`.
- Deduplicates by `normalize_ssh_host`, keeping deterministic order (`primary` -> `ha_node` -> `extra_host`) and carrying each host's role and label for the UI table.
- Both `write_capability()` and multi-host push call `required_ssh_hosts(system)`. As a result, "pushed to every required host with writes enabled" and `write_capability().status == "available"` agree by construction.
- Update `write_capability()` in `app/services/bootstrap_grants.py` (surfaced via `app/services/inventory.py`) so when status is `partial` or `unavailable`, its summary lists the exact hostnames still missing or read-only.

### API and execution flow

Endpoints:

- `POST /api/admin/systems/{system_id}/keys/push` (uses the saved system's hosts, platform, port, and saved sudo commands).
- `POST /api/admin/system-setup/keys/push` (draft-system variant accepting editor host/HA/extra-host fields, matching current single-host bootstrap before first save).

Request fields:

- `key_id` (or explicit `service_key_path` when `allow_path_override: true`)
- `service_user`, `service_shell`, `service_home` (CORE only)
- `install_sudo_rules`, `allow_write_commands`, `remove_other_sudo_grants`, `sudo_commands`
- One-time login: `bootstrap_user` plus either `bootstrap_password` or `bootstrap_key_id`
- Optional `hosts: list[str] | None` for retrying a subset (validated to be a subset of `required_ssh_hosts`, rejecting arbitrary destinations)

Execution in a new service module `admin_service/services/key_push.py` (`KeyPushService`):

1. Resolve the service public key once via `KeyLibrary.resolve_public(key_id)` and compute its fingerprint.
2. Validate the requested host subset against `required_ssh_hosts`.
3. Run hosts with bounded concurrency (at most 2 concurrent SSH sessions via a bounded executor/semaphore, serialized per normalized host). A failure on one host never cancels or skips the others.
4. For each host:
   - Resolve its `known_hosts_path` via `bootstrap_ssh_target`.
   - Run `ServiceAccountBootstrapService.preflight` and then `bootstrap_service_account` (which writes the per-host write receipt via `recording_bootstrap`).
   - Record the per-host outcome in `library.json` `deployments` under `library.lock` (`host`, `port`, `user`, `platform`, `fingerprint`, `status`, `code`, `installed_at`, `last_checked_at`).
5. Clear one-time credentials from memory before returning. Credentials are never written to `config.yaml`, `library.json`, receipts, or logs.

### Response shape and UI table

Response returns:

- `summary`: `{ total, succeeded, failed, host_key_review, text: "2 of 3 hosts done" }`
- `write_capability`: fresh `write_capability()` evaluation for saved systems (`available` / `partial` / `unavailable` with missing hosts named)
- `results`: ordered list of per-host rows: `{ host, role, label, port, preflight_status, status ("installed"|"already_present"|"restricted"|"host_key_review"|"failed"), code, changes, guidance, fingerprint, previous_fingerprint }`

In Admin, the **Push key to all hosts** panel renders this table with per-row actions:

- On `host_key_review`: inline **Trust this host key** / **Replace saved host key** button (calls existing `POST /api/admin/ssh-keys/trust-host` for that exact host) followed by **Retry this host**.
- On `failed`: exact preflight/bootstrap remediation text and a **Retry this host** button that re-submits only `hosts: [row.host]` and updates only that row, its receipt, and the summary line.

## 6. Key rotation and retirement (#1804)

### Resumable state machine

Rotation is a guided sequence launched from the Keys card and stored in `library.json` under `rotations[rotation_id]`. Every host completion and phase transition commits atomically under `library.lock`, so an Admin restart or auto-stop resumes at the exact next incomplete host without repeating completed hosts.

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
  "hosts": {
    "core-a.example.test:22:jbodmap": {
      "host": "core-a.example.test",
      "port": 22,
      "user": "jbodmap",
      "platform": "core",
      "system_ids": ["core-a"],
      "installed": true,
      "verified": false,
      "old_removed": false,
      "last_code": null,
      "last_detail": null,
      "updated_at": "2026-12-21T18:10:00Z"
    }
  },
  "created_at": "2026-12-21T18:05:00Z",
  "updated_at": "2026-12-21T18:10:00Z"
}
```

### The six steps

1. **Create successor (`creating_successor` -> `awaiting_sync` -> `installing_successor`):**
   - `local` mode: generates successor key (default name `<old_id>-<YYYYMMDD>`, editable by operator), links `new.rotated_from = old_id`, `old.rotated_to = new_id`, sets `old.state = "rotating"`, snapshots `target_system_ids` and the union of `required_ssh_hosts` across those systems (plus any active `deployments` rows).
   - `secret-store` mode: calls `SecretStoreKeyWriter.create_keypair` for the successor and pauses in `awaiting_sync` until `KEY_LIBRARY_EXTERNAL_DIR` exposes the successor with matching fingerprint.
   - `external-observed` mode (operator rotated an existing external key directly in the secret store under the same `key_id`): starts directly at step 2 with `old_fingerprint` and `new_fingerprint` for the same `key_id`.

2. **Install successor (`installing_successor`):**
   - Pushes `new_key_id`'s public key to every host with `installed == false`, reusing `KeyPushService` (#1803).
   - **Platform privilege honesty:**
     - On TrueNAS CORE and SCALE, `midclt call user.update` requires a privileged login (`root` or middleware admin); the least-privilege `jbodmap` service account deliberately does not hold `user.update` privileges, so Admin asks for one-time setup credentials (password or admin bootstrap key) rather than weakening `jbodmap`'s sudo rules.
     - On Linux and QuantaStor, when `old_key_id`'s private half is available locally in Admin and the operator only needs to append a key to `jbodmap`'s own `$HOME/.ssh/authorized_keys` (no sudo policy change), Admin can optionally connect as `jbodmap` using `old_key_id` with zero password prompt; if that fails (for example, root-owned `authorized_keys` or Admin has no private key in Kubernetes), Admin falls back cleanly to one-time credentials.

3. **Verify successor (`verifying_successor`):**
   - For every host with `installed == true` and `verified == false`, opens a fresh SSH connection as `service_user` using **only** the successor key (`allow_agent=False`, `look_for_keys=False`, strict host key checking) and runs a harmless read command (`sudo -n -l` when sudo rules are configured, otherwise `true`).
   - **Admin-without-private-key path (Kubernetes / secret-store):** Because Admin never holds private keys in secret-store mode, Admin delegates step 3 to a bounded internal read-only endpoint on `enclosure-ui` (`POST /internal/ssh/verify-key`, enabled only when configured for internal Admin-to-UI reachability and carrying only `{ system_id, host, port, user, key_id, expected_fingerprint }`, never arbitrary commands or paths). The UI opens the successor key from `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` via `open_platform_key`, runs the fixed harmless read, and returns `{ ok, code, fingerprint }`.
   - **Hard stop gate:** If verification fails on a host, that host is marked `verified = false` with its failure code and remediation text, and step 5 (old key removal) is refused for that host. Other verified hosts are not blocked.

4. **Switch systems (`switching_systems`):**
   - A system is eligible to switch only when **every** host in `required_ssh_hosts(system)` has `verified == true`.
   - Writable `config.yaml`: Admin atomically updates `ssh.key_id = new_key_id` and `ssh.key_fingerprint = new_fingerprint` for each eligible system under `_CONFIG_WRITE_LOCK`. The main UI picks up the config change on its next request without restart (#432).
   - Read-only / Git-managed `config.yaml`: Admin renders the exact YAML patch per system and provides a **Check config now** button that reloads `config.yaml` and advances the step only after observing the new `key_id` (and `key_fingerprint` when set) on disk.
   - For `external-observed` same-id rotation with no `key_fingerprint` pinned in `config.yaml`, step 4 is a no-op that advances immediately once all hosts verify.

5. **Remove old key (`removing_old_key`):**
   - Server-side preconditions enforced per host before any remote command runs:
     1. `host.verified == true` for the successor key.
     2. No system in the currently loaded `settings.systems` that targets this `(host, port, user)` still binds `old_key_id` (or `old_fingerprint` in same-id external rotation).
   - **Platform-specific removal scripts (`admin_service/services/key_rotation.py`):**
     - **TrueNAS CORE and SCALE:** Exclusively through `midclt call user.query` + an isolated `python3 -I` filter (mirroring `_MERGE_KEYS` in `account_bootstrap.py`) + `midclt call user.update "$svc_id" '{"sshpubkey": ...}'`. The filter removes only lines matching `(old_algorithm, old_blob)` (preserving all other keys and options), refuses to commit if `(new_algorithm, new_blob)` is not present in the resulting `sshpubkey`, and re-queries `user.query` afterwards to verify the old key is absent. Direct edits to `authorized_keys` on CORE or SCALE are forbidden and tested negatively.
     - **Linux and QuantaStor:** Resolves `$home_dir/.ssh/authorized_keys`, verifies the successor key blob is present before changing anything, writes a timestamped mode `0600` backup copy (`authorized_keys.bak.<epoch>`) in the same `.ssh` directory, writes the filtered lines to a temp file (`0600`, owned by `svc_user`), and atomically renames it over `authorized_keys`.
     - **ESXi:** Applies the same verified backup-and-atomic-replace exact-line removal against `/etc/ssh/keys-<user>/authorized_keys` (see Open Question 5).
   - Updates `library.json` `deployments`: removes the host from `old_key_id`'s active deployments and confirms `new_key_id`'s deployment.

6. **Retire old key (`retiring` -> `retired`):**
   - Precondition: zero systems bind `old_key_id`, and every host in the rotation either has `old_removed == true` or was explicitly acknowledged as decommissioned/unreachable by the operator in the UI.
   - Local key: unlinks `<old_id>` private file, keeps `<old_id>.pub` and manifest tombstone (`state: "retired"`, `retired_at`), marks rotation complete.
   - External / secret-store key: marks rotation complete and displays the exact secret name (`source_ref`) to archive or remove in Bitwarden Secrets Manager (see Open Question 3).
   - Standalone `POST /api/admin/keys/{id}/retire` enforces the same binding check and returns `409 key_in_use` naming every bound system when still referenced.

## 7. Failure modes and Admin-only recovery

Every failure leaves the system in a safe, inspectable state and gives the operator an Admin UI action to recover without hand-editing appliance files:

| Failure scenario | How it is detected | State invariant | Admin-only recovery |
| --- | --- | --- | --- |
| Admin restarts or auto-stops mid-generate or mid-import | `write_atomically` removes uncommitted `.tmp` files; `library.lock` closes on process exit. | Manifest and key pair are either both committed or neither exists. | Reload Keys card and retry generate/import. |
| Admin restarts mid-rotation | `rotations` entry persisted in `library.json` after each host and step. | Completed hosts keep `installed`/`verified`/`old_removed` flags. | Reopen Keys card; click **Resume rotation** on the `Rotating` badge. |
| `library.json` missing or restored from pre-library backup | `KeyLibrary` detects missing manifest on load. | Existing files are never renamed or overwritten; read-only services adopt in memory. | Admin adopts files automatically on next load/write. |
| `library.json` corrupt JSON or invalid schema | Strict schema validation on load raises a structured warning. | Mutations fail closed (`library_manifest_corrupt`) instead of overwriting unknown state. | Restore from backup via Admin Backup/Restore, or trigger Admin's **Rebuild manifest from key files** recovery action (re-adopts valid keys, preserves tombstones from backup if available). |
| Private key replaced on disk (fingerprint drift) | `resolve_private` / `resolve_public` re-hashes key and compares to manifest. | Raises `key_fingerprint_changed`; key is not silently used for managed/imported keys. | Keys card flags the key; operator imports/generates a replacement or runs rotation. |
| Unknown or retired `key_id` in `config.yaml` | Config resolution and `private_key_warnings`. | Per-system error names the missing/retired id; never falls back to another key. | Edit system in Admin System Setup and pick an active library key (or update Git YAML). |
| Read-only `config.yaml` (GitOps) on bind or rotation switch | Writability probe before write (or `EROFS`/`EACCES` catch). | No partial write; Admin stays healthy. | Admin displays exact copy-ready YAML snippet and **Check config now** re-read button. |
| Secret-store sync lag or ExternalSecret error | `pending_external` entry remains unmatched after sync window. | Private key was never stored on Admin; old keys keep working. | Keys card shows sync status, fingerprint, and **Refresh**; operator fixes ESO/secret sync and resumes without re-generating. |
| Multi-host push fails on 1 of 3 hosts (offline, password login off, unknown host key) | Per-host preflight/bootstrap result. | Succeeding hosts keep their installed key and receipt; UI `write_capability` stays `partial` naming missing host. | Fix remediation shown in row (or click inline **Trust this host key**), then click **Retry this host**. |
| Successor verify fails on 1 host during rotation | Step 3 fresh SSH connect with successor key fails. | Step 5 removal is hard-blocked for that host; old key stays working on that host. | Re-run step 2/3 for that host from the rotation table once fixed; other hosts can continue. |
| Existing restricted SSH key options on appliance (`key_restricted`) | `_MERGE_KEYS` / `_LINUX_KEYS` emits `TNJ_KEY_RESTRICTED=1`. | No duplicate unrestricted copy is added. | Admin warns operator to pick another key or clear restrictions intentionally. |
| Symlink, hardlink, or private key placed in `KEY_LIBRARY_EXTERNAL_DIR` | `_directory` + `_public_line` `O_NOFOLLOW` and content checks. | Bad entry skipped with explicit warning; managed keys keep operating. | Fix external mount to copy regular public key files and click **Refresh** on Keys card. |
| Debug bundle requested with secrets | `SSH_KEYS_KEY` excluded from debug bundles unconditionally. | Zero private key bytes can enter a debug archive even if scrubbing is turned off. | Operators get safe `key_library` metadata summary in `debug/state.json`. |

## 8. Alignment with MCP full-control tools (#1836)

Epic #1836 exposes key library operations through the MCP server's full-control scope. Keeping all state transitions in `KeyLibrary`, `KeyPushService`, and `KeyRotationService` lets MCP tools wrap the exact same validated services without duplicating logic:

- Read tools (`keys_list`, `key_get_public`, `key_rotation_status`) return structured metadata, fingerprints, `used_by`, and `deployments`, never private material or container paths.
- Write tools (`key_generate`, `key_rename`, `keys_migrate_bindings`, `key_push`, `key_rotate_step`, `key_retire`) enforce the same lock, writability, mode, and precondition gates as Admin HTTP routes.
- One-time appliance bootstrap passwords must remain ephemeral and out-of-band (never persisted in MCP tool logs or transcripts); MCP rotation/push tools accept either a library `bootstrap_key_id` or an operator-supplied ephemeral credential channel per #1836's security contract.

## 9. Test plan and rollout order

### Test plan by tier

All new Python test modules must be classified in `scripts/dev_check.py` (`WINDOWS_PORTABLE_TEST_MODULES` or `WINDOWS_EXCLUSIONS`) and assigned to one shard in `scripts/run_test_shard.py`.

| Child | Tier 1 (Unit, contract, JS, fixture Playwright) | Tier 2 (Fake appliance / Compose) | Tier 3 (Live disposable appliances) |
| --- | --- | --- | --- |
| #1799 Store | `tests/test_key_library.py`: first-load adoption without rename, generate, import (Ed25519, RSA PEM/OpenSSH, ECDSA, passphrase refused, oversize refused), `library.lock` concurrency, creation-time `0640`/`0644` modes, symlink/hardlink refusal, fingerprint drift, tombstones, read-only refusal, route tests, planted-key negative test across API/logs/debug bundle. `tests/test_system_backup.py`: `ssh_keys` round-trip with `library.json` and legacy backup re-adoption. | Compose nonroot + backup worker test proving `APP_GID` reads `0640` private keys and `library.json`. | Backup/restore round-trip on release candidate. |
| #1800 Binding and migration | `tests/test_config*.py` and `tests/test_admin_service.py`: load matrix (`key_id` only, `key_path` library vs external vs override, both, neither with legacy `id_truenas`, `SSH_KEY_PATH` env-only), unknown/retired `key_id` refusal, bind-to-library save preserving unrelated fields, read-only config YAML snippet output, `private_key_warnings`, setup package + backup restore acceptance. | Image-only upgrade smoke verifying existing `key_path` configs keep working unchanged on startup. | Upgrade check against existing multi-system config. |
| #1801 Pickers and Keys card | `tests/js/admin_keys.test.js` (picker state, override auto-expand, create-then-select, external read-only badges); `qa/admin-robot.spec.js` (asserts no visible path input in default flow); `qa/admin-draft-target-ownership.spec.js`; `qa/ui-states.json` + `qa/ui-coverage.spec.js` (empty, one key, external read-only, override expanded); `tests/test_route_contracts.py` + `qa/ui-routes.json` + `qa/ui-read-reach.json`. | Fixture browser legs + Admin clean-room browser QA. | Manual visual sanity check at 1600/1920 px. |
| #1802 External keys and secret store | `tests/test_key_library.py`: `external.json` merge, mismatch/malformed/symlink/private-material refusals, external fingerprint-change notice, `external-only` refusal, `secret-store` Bitwarden SM writer stub (verifying zero private files written to Admin disk and `pending_external` -> synced transition). `tests/test_container_contract.py` for Compose and K8s mount contracts. | Compose secrets overlay smoke; K8s manifest schema validation (`kubectl`/`kubeconform` or YAML contract test). | K8s staging sync test with External Secrets Operator + Bitwarden SM. |
| #1803 Multi-host push | `tests/test_bootstrap_write_capability.py` (parity between `required_ssh_hosts` and `write_capability`, QuantaStor VIP exclusion, missing-host summary); `tests/test_key_push.py` (multi-host fan-out, concurrency cap, partial failure isolation, single-host retry, zero credential persistence). | `qa/fake-appliance/` two-container HA pair where one node has password login disabled and the second succeeds, then single-host retry clears it. | Multi-host / HA push against disposable appliances. |
| #1804 Rotation and retirement | `tests/test_key_rotation.py`: 6-step state machine, Admin restart resume at every step, verify failure blocks step 5 on failed host only, CORE/SCALE removal asserts `midclt` `user.update` and zero direct `authorized_keys` edits, Linux exact-line removal with `0600` backup, retire-while-bound refusal, UI-delegated verify seam for external keys. | `qa/fake-appliance/` full rotation E2E + injected verify failure test; verify old key fails `auth_failed` after step 5. | Live rotation on disposable CORE and SCALE test appliances (`#1798`), confirming old key fails `auth_failed` and UI refresh continues uninterrupted. |

### Repository contracts that move together

Implementers must update these coupled surfaces in the same PR when touching them (per `CONTRIBUTING.md`):

- `scripts/public_demo_inputs.py` and `tests/test_public_demo_deterministic.py` when `app/config.py` imports `app/services/key_library.py`.
- `tests/test_route_contracts.py`, `qa/ui-routes.json`, and `qa/ui-read-reach.json` for every added or changed Admin/UI route.
- `qa/ui-states.json` and `qa/admin-robot.spec.js` for every added or changed Admin control.
- `scripts/dev_check.py` and `scripts/run_test_shard.py` for every new `tests/test_*.py` module.
- `tests/test_source_shape.py` if any file ceiling lowers or a module splits (keep `admin.js` under ceiling by placing new JS in `admin_service/static/admin_keys.js`).
- `tests/test_container_contract.py` when Compose overlays or documented mounts change.

### Rollout order

Each child ships as its own bounded PR on top of the previous one:

1. **PR 1 (#1799): Key library store and API.** Introduces `app/services/key_library.py`, `library.json` + `library.lock`, adoption, `/api/admin/keys*` (keeping `/api/admin/ssh-keys*` as deprecated aliases for one minor release), `SSH_KEYS_KEY` backup/restore handling, and hard private-key exclusion from debug bundles. Zero UI changes yet.
2. **PR 2 (#1800): Key-id binding and migration.** Extends `ssh.key_id` + `ssh.key_fingerprint` to all library keys, wires every SSH caller through `KeyLibrary`, changes `SSHConfig.key_path` default to `""` with legacy `id_truenas` compatibility, and adds `POST /api/admin/keys/migrate-bindings` (writable + read-only YAML modes).
3. **PR 3 (#1801): Admin Keys card and pickers everywhere.** Adds `admin_service/static/admin_keys.js`, Keys card, pickers across System Setup/Bootstrap/ESXi/QuantaStor, collapsed advanced path override, removes `/run/ssh/id_truenas` prefills, and updates `qa/admin-robot.spec.js` and `qa/ui-states.json`.
4. **PR 4 (#1802): External manifest, secret-store creation, and K8s contract.** Adds `external.json`, `KEY_LIBRARY_MODE` (`local` / `external-only` / `secret-store`), Bitwarden SM write-only writer (`app/services/key_secret_store.py`), `pending_external` sync UI, external rotation notices, sample `deploy/kubernetes/` manifests, and docs.
5. **PR 5 (#1803): Multi-host key push.** Promotes `required_ssh_hosts`, adds `KeyPushService` and push routes, per-host table with inline trust and single-host retry, and missing-host summaries in `write_capability()`.
6. **PR 6 (#1804): Guided key rotation and retirement.** Adds `KeyRotationService`, resumable 6-step workflow in `library.json`, UI-delegated verify seam for secret-store mode, platform-specific old-key removal (CORE/SCALE middleware, Linux/QuantaStor/ESXi atomic exact-line), standalone retire, and fake-appliance + live rotation tests.
7. **Follow-up (next minor release after #1799 ships):** Remove deprecated `/api/admin/ssh-keys*` and legacy `service_key_name` aliases once one minor release deprecation window closes.

## 10. Open questions for the owner

1. **Successor key verification in Kubernetes / secret-store mode (#1804 step 3).**
   In secret-store mode, Admin never holds private keys, so Admin cannot directly SSH with the successor key to verify it before step 5 removes the old key.
   - Option A: Add a narrow, authenticated internal read-only endpoint on `enclosure-ui` (`POST /internal/ssh/verify-key`) that opens `key_id` from the UI's private mount, runs only the fixed harmless read (`sudo -n -l` or `true`), and returns `{ ok, code, fingerprint }` to Admin.
   - Option B: Skip automated verification in secret-store mode and require the operator to confirm after checking the main UI refresh status manually.
   - **Recommendation:** Option A. It preserves strict private-key custody (private material never leaves the UI container) while keeping step 3 automated, per-host, and fail-closed before old-key removal.

2. **Bitwarden Secrets Manager secret layout for `Generate in secret store` (#1799 / #1802).**
   When Admin creates a key pair in Bitwarden Secrets Manager, how should the private and public halves be stored?
   - Option A: Two separate secrets per key (`<prefix><id>.private` and `<prefix><id>.public`) in the target project.
   - Option B: One JSON secret per key containing both `private_key` and `public_key` fields, split by External Secrets Operator templates.
   - **Recommendation:** Option A. Separate secrets let ESO and RBAC project only `.public` to Admin and `.private` to the UI without relying on template extraction to avoid leaking private fields into Admin's mount.

3. **Retiring old secrets in Bitwarden Secrets Manager (#1804 step 6).**
   Once Admin removes the old public key from all appliances, what should happen to the old secret in Bitwarden SM?
   - Option A: Keep Admin's Bitwarden SM token strictly write-only (create only, no read or delete). Admin retires its local tracking record and displays the exact Bitwarden secret name/UUID for the operator to archive or delete in Bitwarden SM.
   - Option B: Grant Admin delete permission on the project so step 6 deletes the old secret automatically.
   - **Recommendation:** Option A. Keeping the token create-only prevents a compromised Admin container from deleting live production secrets, while step 5 has already revoked the old key from every appliance.

4. **Bound `ssh.key_fingerprint` mismatch policy on runtime SSH connect (#1800).**
   When `ssh.key_fingerprint` is recorded next to `ssh.key_id` in `config.yaml` and later differs from the key file on disk:
   - Option A: Fail closed (`key_fingerprint_changed`) for `managed` and `imported` keys, but warn visibly and still connect for `external` keys (which can legitimately rotate in Bitwarden SM before Git-managed `config.yaml` updates).
   - Option B: Fail closed for all keys, including `external`, until `config.yaml` updates `ssh.key_fingerprint`.
   - Option C: Warn only for all keys (relying on `library.json` fingerprint check for local tamper detection).
   - **Recommendation:** Option A. Local files should never change behind `library.json`'s back, whereas failing closed on external keys would break monitoring during a secret-store rotation before the operator commits a fingerprint update to Git.

5. **ESXi old-key removal in #1804 step 5.**
   ESXi stores authorized keys at `/etc/ssh/keys-<user>/authorized_keys` rather than a POSIX home directory.
   - Option A: Support ESXi exact-line removal against `/etc/ssh/keys-<user>/authorized_keys` (with backup and atomic rename) in #1804.
   - Option B: Defer ESXi removal to a follow-up and display manual removal instructions on ESXi systems.
   - **Recommendation:** Option A. Supporting ESXi in #1804 upholds the rule that every operator step works through Admin with no hand-fixing appliances, and ESXi root SSH is already exercised by `esxi_host_prep.py`.

6. **Live refresh of Kubernetes mounted external keys without pod restarts (#1802).**
   Because `O_NOFOLLOW` rejects Kubernetes projected Secret symlinks, an init container copies regular files into a memory-backed `emptyDir` at startup. When Admin runs `Generate in secret store` or rotates a key, pods need the new regular file to appear.
   - Option A: Include a small sync sidecar loop in the sample Kubernetes manifests that copies updated projected Secret files atomically into the regular-file `emptyDir` whenever the projection changes.
   - Option B: Keep init containers only and have Admin prompt the operator (or trigger a rollout) to restart Admin and UI pods after secret-store writes.
   - **Recommendation:** Option A. A tiny sync loop lets `Generate in secret store` and rotation complete end-to-end in Admin without interrupting monitoring or losing Admin's open rotation view.

7. **Deprecation window for legacy route and bootstrap payload names (#1799 / #1801).**
   - Option A: Keep `/api/admin/ssh-keys`, `/api/admin/ssh-keys/generate`, and `SystemSetupBootstrapRequest.service_key_name` as deprecated aliases for one minor release (0.25.x, removed in 0.26.0), while immediately rejecting client-supplied `service_key_path`/`bootstrap_key_path` unless `allow_path_override: true` is set.
   - Option B: Remove `/api/admin/ssh-keys*` immediately in #1799.
   - **Recommendation:** Option A. Matches #1799's acceptance criteria and avoids breaking existing scripts or in-flight MCP integrations during the 0.25.x transition.
