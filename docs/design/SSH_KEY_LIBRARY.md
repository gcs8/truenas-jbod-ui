# Admin SSH key library design

Status: Design proposal (Revision 9) for epic #1794 and children #1799 through #1804.
Baseline commit: `ba107b86` (`main` after v0.24.7).

> **Revision history (draft PR #1931):**
> - **Revision 1:** Fixed B1-B6 (exact-inode legacy `id_truenas` matching including password-bearing systems; two-tier key-id charset; key-only push + saved-policy carryover preserving `write_capability()`; immutable key IDs; UI effective-binding gate before step 5; honest BWS token model, two-project ESO layout, and `bitwarden-sdk` hashed lock) and N1-N8 (monotonic tombstones + `stale_after_restore`; `#1906` collision precedence; honest Python memory drop; stat-keyed cache; ESO sync wait/force-sync; `debug/state.json` scrubbing; `0440` + `fsGroup: APP_GID`; `AuthorizedKeysFile` check). Settled fingerprint policy (§2), kubelet `..data` reader (§4), and one-release aliases + PR 3 path-field rejection (§1, §3).
> - **Revision 2:** Fixed R1/N2 (`collision` never `migratable`; **Import as new id** copy + atomic rebind), R2/N8 (Linux step 5 requires `sshd -T -C user=<svc>,host=,addr=`, confirms absence across all effective files, and verifies old-key login fails when testable), R3 (retired external keys enforced everywhere), N6 (`ssh_user` + list-based rotation hosts), R5 (`key_only` acquires stable-sibling `.lock` without publishing), R6 (dedicated internal verify listener with ESO token + `NetworkPolicy`), and R4 (Git-managed config switching question).
> - **Revision 3 (Owner decisions, Dec 21):** Applied initial owner decisions: pluggable external secret stores (`KeyStoreBackend`) with local files always default; operator-managed external retirement; UI-verified old-key removal with anti-lockout rails; Kubernetes Admin PVC + `KEY_LIBRARY_STATE_KEY` default backup group.
> - **Revision 4 (Opus r3 fixes + final owner decisions, Dec 21):** Fixed D1 (`ssh_keys` covers `key_library_state` on backup and restore so targets never overlap in `_ImportActivationTransaction._record_target`, keeping pre-upgrade FULL backups restorable), D2 (Admin's Kubernetes RWO PVC is exclusive to Admin and never shared with backup pods; Admin exports non-secret `library.json` into `enclosure-backup-scheduler`'s state path, Profile 3 requires RWX or a single multi-container Pod, and Kubernetes uses `securityContext.fsGroup`/`supplementalGroups`), D3 (`ssh_keys` restore uses additive union merge so post-backup rotated keys are never deleted, plus `restore_would_rebind_retired_key` guard on `config.yaml` restore), and D4 (`requires_sync_path` startup and pre-generate check refusing `409 key_store_sync_unconfigured` when no working external/runtime sync path exists). Applied final Dec 21 owner decisions: confirmed TNJ never deletes or retires secrets in any external store; decided simple per-backend token setup for unaided users; made Admin-owned key bindings outside Git `config.yaml` the decided design; finalized v1 platform scope (CORE, SCALE, Linux, QuantaStor; ESXi later; IPMI unsupported) and documented the Proxmox VE investigation (`pmxcfs` cluster replication and why Proxmox stays unsupported in v1). Zero open owner questions remain.
> - **Revision 5 (Codex P2 fixes, Dec 21):** Projected read-only `key-metadata.json` (`KEY_LIBRARY_METADATA_FILE`, fingerprints and local/external retirement tombstones) alongside `key-bindings.json` in Kubernetes Profile 2 so `enclosure-ui` enforces `KeyLibrary.resolve_private` and `POST /internal/ssh/verify-key` without mounting Admin's PVC (§1, §4, §6, §9); excluded orphaned deployment-only hosts from rotation snapshots and required pre-rotation reconciliation (`409 rotation_unreconciled_deployments`) so push and UI verify stay strictly bounded to `required_ssh_hosts(system)` (§6, §7, §9).
> - **Revision 6 (Codex P2 fix + legacy-path audit, Dec 21):** Resolved explicit and implicit legacy library paths against merged tombstones during restore preflight and `preserve_live_key_bindings` (§1, §7, §9), and applied the same effective-binding check across bind, `used_by`, runtime SSH, push path overrides, rotation/retirement, and UI verify so path-bound systems without `ssh.key_id` never bypass `key_id` guards (§1, §2, §5, §6, §9).
> - **Revision 7 (Codex security fix, Dec 21):** Hardened every remote `authorized_keys` edit (install, push, rotation removal, and future ESXi/Proxmox slices) to validate ownership/mode first, perform writes as `svc_user` wherever possible, use descriptor-relative `O_NOFOLLOW|O_EXCL` backup/temp creation and atomic rename on pinned parent/file descriptors, refuse on symlink/owner/mode/inode drift without writing, and test pre-placed backup symlinks and parent swaps (§5, §6, §7, §9).
> - **Revision 8 (Codex P2 fix, Dec 21):** Added the `external-only` rotation successor-selection branch (distinct `new_key_id` + confirmed fingerprint, wait on the existing external reader with no `create_keypair` call, then reuse install/verify/switch/remove-old and operator-managed retire notice), updated the Keys card `Rotate` behavior, and added an `external-only` rotation test line (§3, §6, §9).
> - **Revision 9 (Dec 22 owner decisions):** Confirmed that Admin may add new keys to an external secret store and never changes or deletes anything already there, added the failed second-write secret-store recovery row (§7), unified §8 MCP tool names with `docs/design/MCP_SERVER.md` (allowing step 1 via `start_ssh_key_rotation` to create or select the successor key and open the rotation record), and aligned §8 and MCP references with the Dec 22 rule that MCP `full` scope covers this app only (never pushing or removing keys on appliances; people still do those steps in Admin).

This document defines the shared SSH key library, key-id binding and migration, Admin UI pickers and Keys card, pluggable external secret-store and platform-provisioned keys, multi-host key push, and guided key rotation and retirement. It builds on shipped slices without rewriting working security boundaries.

## Owner decisions (Dec 21–22)

1. **Pluggable external secret stores; plain local files remain the default.** Do not lock installs into Bitwarden Secrets Manager. External secret stores plug behind one small `KeyStoreBackend` interface covering Bitwarden Secrets Manager, cloud secret managers, native Kubernetes Secrets (including External Secrets Operator as a sync path), and Docker/Compose secrets, while the local-file library in `KEY_LIBRARY_DIR` stays always available (§4).
2. **Admin may add new keys to an external secret store and never changes or deletes anything there (confirmed Dec 21–22).** External secret-store updates, deletions, and cleanup belong to the user or an external agent, never TNJ. Every external backend is add-only (`can_delete = False`, with zero update, overwrite, delete, or retire mutations); Admin retires only its own tracking record (`external_records[id].state = "retired"`, blocking bind, push, rotation, and pickers immediately) and displays the exact backend and secret name/path/ID (`retire_notice`) for the operator or agent to retire (§4, §6 step 6, §8).
3. **UI-verified login is required before removing an old key, with explicit anti-lockout rails.** Approved `POST /internal/ssh/verify-key` on `enclosure-ui` in every mode (Unix socket in Compose; dedicated internal-only listener with ESO Secret bearer token and `NetworkPolicy` in Kubernetes). Step 5 (`remove-old`) cannot run until verification and live UI effective-binding checks pass, requires explicit confirmation naming both keys and target hosts, and returns clear structured refusals to humans and HTTP callers (§6 steps 3 and 5, §8).
4. **Kubernetes Admin PVC at `KEY_LIBRARY_DIR`, safely backed up without Multi-Attach.** Approved a small ReadWriteOnce PVC mounted **exclusively** by Admin in Kubernetes (never shared with backup pods); Admin exports non-secret `library.json` to `enclosure-backup-scheduler` on every commit so scheduled backups work across nodes and after Admin auto-stops. `KEY_LIBRARY_STATE_KEY` joins default backups (`ssh_keys` covers `key_library_state` whenever both are selected so restore targets stay disjoint), and `ssh_keys` restore is additive (union) with monotonic tombstones, `stale_after_restore`, and retired-key config-rebind protection so restoring an older backup never deletes a live rotated key or locks out appliances (§1, §4).
5. **Secret-store token scope puts simplicity for an unaided user first.** Allow a read-capable store token when a backend has no create-only role (such as Bitwarden SM), restricted to dedicated TNJ-only projects/paths with tested create-only code discipline, and ship **one plain, step-by-step setup page per supported backend** usable without agent help (§4).
6. **Admin owns active key bindings outside Git-managed `config.yaml`.** On writable `config.yaml` installs (default Compose), Admin writes `ssh.key_id` and `ssh.key_fingerprint` directly in `config.yaml`. On read-only Git-managed `config.yaml` installs (Kubernetes GitOps), Admin owns active key bindings in `library.json["bindings"]` and publishes a non-secret `key-bindings.json` projection (a single dedicated ConfigMap in Kubernetes, or a shared file) so rotations switch keys inside Admin with zero Git commits and zero RWO Multi-Attach (§2, §4, §6 step 4).
7. **Version-1 platform scope and Proxmox VE conclusion.** Ship key push and rotation in v1 for **TrueNAS CORE, TrueNAS SCALE, Linux, and QuantaStor**. Defer **ESXi** to a later paired slice (install + `auto-backup.sh` persistence + removal together). Mark **IPMI** and **Proxmox VE** unsupported in v1 with clear messages: Proxmox VE has no REST API for host SSH `authorized_keys`, and TNJ's `proxmox` platform is strictly API-only today (`docs/PROXMOX_VE.md`). §5 records the `pmxcfs` cluster-replication and standalone design for any future Proxmox SSH slice.

## Goals and operator rules

1. **No hand-fixing appliances.** Every step in the key lifecycle (create or import, bind to systems, verify host keys, push to all hosts, verify a successor key, remove an old key, and retire) runs through Admin and the UI. On read-only Git-managed `config.yaml` installs, Admin owns active key bindings outside Git via `key-bindings.json` (and falls back cleanly to copy-ready YAML + live UI verification when no bindings projection is wired).
2. **No container paths in normal workflows.** Operators select keys by label and id, verified by SHA256 fingerprint. Typed file paths remain only inside a collapsed advanced override.
3. **One store, strict custody.** Admin and the UI read from one shared library contract. In Kubernetes and external secret-store deployments, Admin never writes private key material to its own disk and only the UI mounts private halves (see §4 for per-backend token scope and setup guides).
4. **Immutable key IDs and fail-closed verification.** A key ID identifies one key pair for its lifetime; every rotation mints a new ID so old and new keys coexist until old-key removal completes. Key reads use descriptor-pinned `O_NOFOLLOW` opens, regular-file checks, and fingerprint verification. Missing or changed keys produce explicit per-system errors and never fall back to another key.
5. **Reusable service layer.** Library, push, and rotation logic live in typed Python services so Admin routes and app-only MCP full-control tools (#1836) call the same library code paths; appliance-changing push and rotation steps remain Admin-only.

## Baseline already shipped on `main`

Several prerequisites of #1794 and first slices of #1800 and #1802 are already merged. The design below extends these modules rather than duplicating them:

| Shipped work | Key files and symbols | What it already provides | Remaining gap |
| --- | --- | --- | --- |
| SCALE middleware sudo (#1793) and key merge (#1834) | `admin_service/services/account_bootstrap.py` (`_MERGE_KEYS`, `_scale_account_lookup_script`) | TrueNAS CORE/SCALE account setup merges `sshpubkey` and updates sudo grants through `midclt call user.update`. | Key-only install mode preserving receipts, key removal during rotation (#1804), and multi-host looping (#1803). |
| Bootstrap preflight (#1795 / #1807) and host-key pin (#1845) | `admin_service/services/account_bootstrap.py` (`preflight`, `trust_host_key`) | `POST /api/admin/system-setup/preflight` checks SSH auth, platform match, account state, sudo path, and strict host keys with inline pin confirmation. | Running preflight and install across all required hosts of a system (#1803). |
| Admin E2E robot (#1796, #1797) | `qa/admin-robot.spec.js`, `qa/admin-robot-scenarios.json`, `qa/fake-appliance/` | Playwright fixture mode and real `sshd` + `midclt` shim containers test bootstrap flows in CI. | Extending scenarios for key pickers, multi-host push, and rotation. |
| Platform SSH key picker (#1859) | `app/services/external_ssh_keys.py` (`ExternalSSHKeys`, `_public_line`, `check_path`, `read_manual`) | Admin reads `KEY_LIBRARY_EXTERNAL_DIR` public halves read-only, rejects symlinks on directory components and leaves plus private-key bytes, and blocks Admin login with external paths (`read_manual` follows symlinks on explicit manual paths and rechecks the resolved target per #1871). | `external.json` metadata, kubelet `..data` reader support, external-only mode, secret-store creation, incident notices, K8s sample manifests (#1802). |
| Platform key IDs and UI resolution (#1906) | `app/config.py` (`SSHConfig.key_id`), `app/services/external_ssh_keys.py` (`platform_key_binding`, `open_platform_key`), `app/services/ssh_probe.py` (`_platform_key_file`) | `ssh.key_id` takes precedence over `ssh.key_path`; UI opens platform keys via pinned `/proc/self/fd/<fd>`; Admin preselects configured platform keys and preserves `key_id` on unrelated saves. | Extending `key_id` to managed and imported keys, changing `SSHConfig.key_path` default to empty with exact-inode legacy compatibility, one-click migration (#1800). |
| Known Hosts backup group (#1897) | `history_service/backup_known_hosts.py` (`sources`, `validate_restore_paths`, `open_source`), `history_service/system_backup.py` | Safe descriptor-pinned backup source opens, local-settings-bound restore target validation, and directory-group ownership boundaries (`SSH_KEYS_KEY` vs `KNOWN_HOSTS_KEY`). | Adding `KEY_LIBRARY_STATE_KEY` (`library.json` in default config/full backups, covered by `SSH_KEYS_KEY` when both are selected, zero external private keys), updating `SSH_KEYS_KEY` with additive union + monotonic tombstone restore, excluding `library.lock` and temp files, keeping debug bundles strictly private-key-free (#1799). |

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
- **Tombstones (R3):** Retiring a local key deletes only the private key file `<id>` while keeping `<id>.pub` and the manifest tombstone (`state: "retired"`, `retired_at`, `fingerprint`, `rotated_to`). Retiring an external key sets `external_records[id].state = "retired"` (with `retired_at` and `rotated_to`) in `library.json`, overriding live presence in `KEY_LIBRARY_EXTERNAL_DIR` even while the external store or sync layer still exposes the old secret. For **both** local and external retired IDs, `KeyLibrary` enforces `key_retired` across explicit `key_id` and resolved legacy library paths (explicit `ssh.key_path`, `service_key_path`/`bootstrap_key_path` overrides, and implicit legacy defaults): generate, import, bind (`save_system` including `allow_path_override: true`, `migrate-bindings`), runtime SSH, push, rotation, and restore all refuse them, active pickers omit them, and `used_by` flags any system still bound via `ssh.key_id` or a legacy library path.
- **External name collisions (R1, N2):** Generate and import refuse any id exposed by `KEY_LIBRARY_EXTERNAL_DIR`. If an upgrade finds an existing local file in `KEY_LIBRARY_DIR` sharing a name with an external key, preserve `#1906` resolution semantics (`external_ssh_keys.py::_legacy_platform_key` / `platform_key_binding`: explicit `ssh.key_id` -> external; `/run/ssh/<name>` -> managed) so working installs do not break on upgrade. Never rename the local file in place (which violates immutable IDs and breaks `/run/ssh/<name>` systems). Instead, mark systems pointing to the colliding local path as `collision` (never `migratable` in §2), surface both entries with a collision warning, and offer **Import as new id** to copy the local key under a fresh non-colliding ID and atomically rebind affected systems in one `_CONFIG_WRITE_LOCK` save.

### Manifest schema (`tnj-key-library-v1`)

`library.json` stores metadata for local (`managed` and `imported`) keys, deployment records for all keys (including `external` keys), Admin-owned system key bindings for read-only/Git-managed configs (`bindings`), pending secret-store creations, and resumable rotation jobs. Storing `keys`, `bindings`, and `rotations` in one manifest under `library.lock` guarantees that key state changes (`active` to `rotating` to `retired`), binding updates, and rotation step progress commit atomically in one `replace()`.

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
  "bindings": {},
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

- `list(*, settings: Settings | None = None) -> KeyLibrarySnapshot`: returns merged entries (local + external + pending secret-store), computed `used_by` system ids per key (covering explicit `ssh.key_id`, `library.json["bindings"]`, and resolved explicit/implicit legacy library paths), `store_writable`, `storage_mode`, and `warnings`.
- `get(key_id: str) -> KeyRecord`: looks up one key across local and external sources.
- `resolve_private(key_id: str, *, expected_fingerprint: str | None = None) -> OpenedPrivateKey`: opens the private key descriptor via `O_NOFOLLOW` (or bounded kubelet `..data` hop for `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR`), enforces retirement state (`key_retired`) and manifest/bound fingerprints (reading `library.json`, or `KEY_LIBRARY_METADATA_FILE` when configured on UI pods that do not mount `KEY_LIBRARY_DIR`, §4), verifies key material parses, and returns an open file descriptor context manager plus metadata. In Admin when a key is `external`, raises `key_private_unavailable_here`.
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
| `key_store_sync_unconfigured` | `409` | `KEY_LIBRARY_MODE=secret-store` is enabled for a backend with `requires_sync_path = True`, but no working external/runtime sync path is wired for this deployment. |
| `restore_would_rebind_retired_key` | `409` | Restoring `config.yaml` would rebind one or more systems (via `ssh.key_id` or an explicit/implicit legacy library path) to a key already retired in the merged tombstones. |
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
  - Because `DEFAULT_BACKUP_GROUP_KEYS` and `history_service/backup_scheduler/service.py::config_group_keys` include every non-history default group, both manual and scheduled **config** and **full** backups automatically back up `library.json` (tombstones, `bindings`, `deployments`, `external_records`, `pending_external`, and `rotations`) without needing the opt-in encrypted `ssh_keys` group. In Kubernetes, `enclosure-backup-scheduler` reads Admin's pushed snapshot from its own state directory rather than mounting Admin's RWO PVC (§4).
  - Private keys from external stores (`KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` or upstream secret stores) are never included in any backup group.
- **Disjoint backup and restore ownership (`SSH_KEYS_KEY` covers `KEY_LIBRARY_STATE_KEY`, D1):**
  - `_ImportActivationTransaction._record_target` (`history_service/system_backup.py`) refuses any two restore targets whose paths overlap (`_journal_paths_overlap`). Because `<KEY_LIBRARY_DIR>/library.json` sits inside `<KEY_LIBRARY_DIR>`, `KEY_LIBRARY_STATE_KEY` and `SSH_KEYS_KEY` follow the exact covered-ownership rule in `history_service/backup_known_hosts.py::sources` (*"Selected directory groups already own these files"*):
    - **When `SSH_KEYS_KEY` is not selected** (default config/full backups, and Kubernetes secret-store/external-only backups): `KEY_LIBRARY_STATE_KEY` backs up and restores `<KEY_LIBRARY_DIR>/library.json` as a standalone file target.
    - **When `SSH_KEYS_KEY` is selected** (for example, an encrypted FULL backup with SSH Keys checked): `SSH_KEYS_KEY` owns `<KEY_LIBRARY_DIR>` including `library.json`; `KEY_LIBRARY_STATE_KEY` emits zero duplicate members and records `covered_by: "ssh_keys"` (`present: false`). At restore time, whenever `SSH_KEYS_KEY` is selected, `_resolve_import_restore_destinations` and `_activate_import_bundle` omit `KEY_LIBRARY_STATE_KEY` from `_ImportActivationTransaction._record_target` (so targets never overlap) and run the `library.json` merge inside the `SSH_KEYS_KEY` restore path (reading `library.json` from `ssh_keys`, or falling back to a staged `key_library_state` member if a bundle carried one).
    - **Pre-upgrade FULL backups** (created before `KEY_LIBRARY_STATE_KEY` existed, with or without `ssh_keys`): omit `key_library_state` from `manifest["groups"]`. Restore treats the missing group as absent (`preserved_absent_groups`), preserves live `library.json`, restores pre-library key files additively without deleting newer live keys (below), and auto-adopts any newly restored pre-library files on next load with unchanged IDs and fingerprints.
- **Encrypted local key backup (`SSH_KEYS_KEY`, sensitive):**
  - Keeps `ssh_keys` as `sensitive: True`, `default_backup: False` (encrypted backup required), resolving `KEY_LIBRARY_DIR` (default `<config dir>/ssh`). External destinations must match local config (`backup_known_hosts.py::validate_restore_paths`), and `backup_known_hosts.sources()` keeps `KEY_LIBRARY_DIR` in `covered`.
  - Collects local private keys, `.pub` files, and `library.json`, skipping `library.lock` and `*.tmp`.
- **Additive key-file restore, monotonic tombstones, and anti-lockout rebind guard (N1, D3):**
  - **Never replace `<KEY_LIBRARY_DIR>` wholesale:** Blind `activate_directory` replacement would delete a rotated successor key that was created after the backup, while tombstoning the old key in the archive, locking out every appliance. Instead, `SSH_KEYS_KEY` restore builds the staged directory as an **additive union merge** inside the journaled rollback transaction before atomic swap:
    1. **Preserve live keys:** Copy forward every existing live non-tombstoned regular key file (`<id>` and `<id>.pub`) that is absent from the archive, guaranteeing every key referenced by live `library.json` (`keys`, `bindings`, `deployments`), live `config.yaml`, or created after the backup survives restore untouched.
    2. **Monotonic manifest merge:** Merge `library.json` monotonically (same logic for `KEY_LIBRARY_STATE_KEY` standalone or inside `SSH_KEYS_KEY`): union all `retired` tombstones across `keys` and `external_records`, preserve live active/newer keys and live `bindings` whose archived counterpart is retired, and mark any restored in-progress `rotations` as `phase: "stale_after_restore"` (blocking step 5 until fresh step-3 UI verification passes).
    3. **Quarantine retired archive keys:** Never write an archive local private key whose ID is retired in the merged tombstones (skip/quarantine with a warning; keep `.pub` for audit only). Verify schema, refuse symlinks/hardlinks, preserve `0640`/`0644` modes, and flag fingerprint mismatches.
    4. **Same-ID fingerprint conflict:** If live disk and the archive both hold a private key for `<id>` with **different** fingerprints, fail preflight with a structured conflict error naming `<id>` and both fingerprints rather than overwriting a working key.
    5. **Prevent silent rebind to a retired key on `config.yaml` restore:** Whenever `CONFIG_FILE_KEY` is restored alongside `KEY_LIBRARY_STATE_KEY` or `SSH_KEYS_KEY` (or onto a live store whose `library.json` already retired a key), preflight resolves every restored system's effective library key binding (explicit `ssh.key_id`, explicit legacy library `ssh.key_path` under `KEY_LIBRARY_DIR`, `/run/ssh/<name>`, `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR`, or `KEY_LIBRARY_EXTERNAL_DIR`, and the implicit legacy default `SSH_KEY_PATH` or `/run/ssh/id_truenas` when `ssh.enabled: true` and `key_path` is omitted, matching by library path/name even after the retired private file has been deleted while sparing an existing file on a distinct non-library mount) against the merged tombstones. If any system would be rebound to a retired key, preflight refuses with `409 restore_would_rebind_retired_key` naming each affected system, the retired `key_id`, and its live `rotated_to` successor, unless the operator explicitly enables `preserve_live_key_bindings: true` to keep the live active `ssh.key_id`/`ssh.key_fingerprint` (and clear any conflicting legacy `ssh.key_path`) for both `key_id`-bound and legacy path-bound systems while restoring the rest of `config.yaml`.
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

Every SSH caller stops reading raw paths whenever `key_id` is present or an explicit `ssh.key_path` / implicit legacy default matches a library key (including local and external tombstones from `library.json` or `KEY_LIBRARY_METADATA_FILE`), resolving through `KeyLibrary` so legacy path-bound systems cannot bypass `key_retired` or fingerprint checks at runtime. To avoid re-reading `library.json` (up to 2 MiB) and re-hashing key files on every SSH connect in the UI, `KeyLibrary` caches parsed manifest records and verified key fingerprints keyed by `(st_dev, st_ino, st_mtime_ns)` (N4), invalidating immediately on atomic replace or drift while still opening a fresh descriptor pinned via `/proc/self/fd/<fd>` per connection.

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
   - Matches explicit paths under `KEY_LIBRARY_DIR`, legacy `/run/ssh/<name>`, `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR`, or `KEY_LIBRARY_EXTERNAL_DIR` (stripping `.pub`), covering both active library keys and retired tombstones so bind (`save_system`, `migrate-bindings`), runtime SSH, push, rotation, and restore enforce tombstones uniformly.
   - Preserves `#1906` precedence at runtime: `/run/ssh/<name>` resolves to the local file first, and maps to an external key only if no local key with that name exists; implicit defaults follow B1's exact-inode local-only rule above.
   - **Collision guard (R1, N2):** Whenever a local key and an external key share `<name>`, mark any system referencing that local path as **`collision` (never `migratable`)**. Because writing `ssh.key_id: <name>` would resolve to the *external* key under `#1906` precedence, **Bind to library keys** must never silently switch a colliding system.
   - Records an in-memory migration state per system (`bound` | `migratable` | `collision` | `override_unmatched` | `password_only`) without mutating `config.yaml`.
2. **One-click Admin migration (`POST /api/admin/keys/migrate-bindings`) and collision resolution:**
   - For `migratable` systems, Admin displays a banner: `"N systems use key file paths that match library keys"` with **Bind to library keys**, updating each `migratable` system under `_CONFIG_WRITE_LOCK` via `SystemSetupService.save_system` field-preserving mechanics (`ssh.key_id`, `ssh.key_fingerprint`, removing redundant `ssh.key_path`, recording `system.save`).
   - For `collision` systems, Admin skips them during **Bind to library keys** and shows **Import as new id**, which copies the local key to a fresh non-colliding ID and atomically rebinds the affected systems in one `_CONFIG_WRITE_LOCK` save (leaving the original local file untouched until unbound).
   - **Admin-owned key bindings outside Git `config.yaml` (decided Dec 21):** On writable `config.yaml` installs (default Docker Compose), Admin updates `ssh.key_id` and `ssh.key_fingerprint` directly in `config.yaml` under `_CONFIG_WRITE_LOCK` so YAML stays single-source-of-truth for manual edits. On read-only Git-managed `config.yaml` installs (Kubernetes GitOps), Admin writes active system bindings (`{ system_id: { key_id, key_fingerprint, updated_at, rotation_id } }`) into `library.json["bindings"]` and publishes a non-secret `key-bindings.json` projection (`KEY_LIBRARY_BINDINGS_CONFIGMAP` in Kubernetes, or a shared `KEY_LIBRARY_BINDINGS_FILE`). On load, `app/config.py::load_settings` reads `KEY_LIBRARY_BINDINGS_FILE` (via the bounded kubelet `..data` reader, failing closed with a warning if malformed) and overlays `bindings[system_id]` on top of `config.yaml` (matching the override precedence pattern of `_load_runtime_overrides_config`), so migrations and rotations switch keys inside Admin with zero Git commits. Operators can still revert via the collapsed advanced override or a pre-migration backup. If a read-only `config.yaml` deployment has not wired `KEY_LIBRARY_BINDINGS_CONFIGMAP` or `KEY_LIBRARY_BINDINGS_FILE`, Admin degrades cleanly to returning `{ ok: true, config_writable: false, yaml_snippet: "..." }` with copy-ready YAML.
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
  - `Rotate` (starts or resumes guided rotation with a distinct successor key ID, #1804: mints a new ID in `local`/`secret-store` modes, or in `external-only` mode lets the operator or an agent select an externally provisioned successor by distinct key ID and confirm its fingerprint with no `create_keypair` call). For an external key flagged `Changed in place` (B4 incident), the primary action instead reads `Install new public key on hosts` and runs #1803 recovery push with explicit fingerprint confirmation.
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

- **Declared metadata and capabilities:** `backend_id`, `source_label`, and capability flags (`can_create`, `can_read_public`, `can_delete`, `observe_only`, `requires_sync_path`).
- **Five narrow operations:**
  1. `list_public() -> list[ExternalPublicKey]`: observes public halves (Admin never reads private halves back).
  2. `check_sync_path(settings, *, ui_status) -> SyncPathStatus`: validates before startup readiness and before any `create_keypair` call that a working sync/observation path is wired for this deployment when `requires_sync_path` is `True` (D4).
  3. `create_keypair(key_id: str, private_openssh: bytes, public_openssh: str, *, label: str, fingerprint: str) -> SecretStoreWriteReceipt`: adds a newly generated pair under a new key ID (never modifying or overwriting an existing secret) and returns store identifiers for `external_records[key_id]`; raises `key_store_read_only` on observe-only backends and `key_store_sync_unconfigured` if `check_sync_path` fails.
  4. `sync_status(pending: PendingExternalKey) -> SyncCheckResult`: reports expected sync wait and any backend-specific force-sync hint for async sync paths (such as External Secrets Operator).
  5. `retire_notice(record: ExternalKeyRecord) -> RetireInstructions`: returns the exact backend name, secret path/name/UUID, and cleanup steps for the user or an external agent. **Confirmed across every backend:** Admin may add new keys to an external secret store and never changes or deletes anything there (`can_delete = False`, zero update or delete mutations); Admin retires only its own record and shows what to retire.

#### Backend capability matrix (v1 vs later)

| Backend (`KEY_LIBRARY_SECRET_STORE_BACKEND`) | Ship target | Create | Read | Change / Delete | Needs sync path | Observe only | Deployment path |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Local file library (`local`, default) | v1 (always available) | Yes (`KEY_LIBRARY_DIR`) | Yes (public + private in shared mount) | Local private file on retire (keeps `.pub` + tombstone) | No | No | Default Docker Compose and PVC-managed installs; zero external dependencies. |
| Docker / Compose secrets and mounted dirs (`mounted-dir`) | v1 (`external-only`) | No | Public in Admin; private in UI only | No (never changes or deletes; user/agent-managed) | No | Yes | Covers Compose `secrets:` (`/run/secrets/...`), Swarm secrets, and read-only bind mounts. |
| Native Kubernetes Secrets (+ ESO as a sync path) (`k8s-secret`) | v1 (`external-only` observe + live refresh) | No in v1 (optional RBAC writer later) | Public Secret in Admin (`0444`); private Secret in UI (`0440` + `fsGroup`) | No (never changes or deletes; user/agent-managed) | No | Yes (in v1) | Uses bounded kubelet `..data` reader; works with direct `Secret`s or ESO syncing from any upstream store. |
| Bitwarden Secrets Manager (`bitwarden-sm`) | v1 (first write-capable plugin, `#1802`) | Yes (in-memory generate -> two BWS projects) | Public via synced Secret (Admin never reads private back) | No (never changes or deletes; user/agent-managed; Admin shows name/UUID) | Yes (ESO / external sync required) | No | Pairs with ESO syncing two TNJ BWS projects into native K8s Secrets. |
| Cloud secret managers (AWS SM, GCP SM, Azure KV, HashiCorp Vault) | Later (post-v1 plugins) | Yes (native SDK/IAM; often supports true create-only policies) | Public via mounted/synced view (no private read in Admin) | No (never changes or deletes; user/agent-managed) | Yes (ESO / CSI driver) | Optional (observe-only via ESO works in v1) | Implement `KeyStoreBackend` without changing `KeyLibrary`, pickers, push, or rotation. |

Storage modes map cleanly onto this interface:

- `local` (default): local `KEY_LIBRARY_DIR` handles generate, import, read, and local private-file retirement (`0640` in shared mount).
- `external-only`: observe-only mode (`mounted-dir` or `k8s-secret`); generate and import return `key_store_read_only`; Admin never holds private keys.
- `secret-store`: delegates generate to the configured create-capable `KeyStoreBackend` (in-memory Ed25519 generation, immediate drop of private references in a `finally` block; Python's immutable `bytes` and OpenSSL buffers cannot be reliably zeroed in place, so the boundary is never writing private bytes to Admin disk, logs, or responses, N3); import is refused by default so Admin never accepts local private keys.
  - **Working sync-path gate (D4):** When `backend.requires_sync_path` is `True`, Admin checks on startup and before every generate or rotation start that (1) `KEY_LIBRARY_EXTERNAL_DIR` is configured and readable on Admin, (2) `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` is configured on Admin, distinct from `KEY_LIBRARY_DIR`, and reported mounted/readable by `enclosure-ui` over the internal check endpoint, and (3) the deployment has an active external sync path (for example, Docker Compose has no built-in Bitwarden SM sync path). If the check fails, Admin shows a clear configuration banner on the Keys card and **refuses** generate/rotation with `409 key_store_sync_unconfigured` before making any upstream secret-store API call (preventing orphaned secrets stuck in `pending_external` forever), telling the operator either to wire an external sync path or switch `KEY_LIBRARY_MODE=local`.

#### First write-capable plugin: Bitwarden Secrets Manager + ESO sync (`bitwarden-sm`)

Two upstream constraints shape the `bitwarden-sm` plugin (B6):

1. **Token scope and plain setup guide (decided Dec 21):** Bitwarden SM grants machine accounts only `"Can read"` or `"Can read, write"` per project, with no create-only role. Because unaided-user simplicity comes first, Admin accepts a read-capable store token when a backend has no create-only role, restricted to **dedicated TNJ-only projects/paths** (never a personal or general vault) and enforced by tested create-only code discipline (zero read, update, or delete API calls in Admin; only creating new secrets). Every supported external backend ships with **one plain, self-contained setup page** (linked directly from the Keys card) that walks a human user without agent help through creating the dedicated projects/token and pasting the sample manifests. Future cloud backends use a one-snippet create-only IAM policy when simple, or the same dedicated-prefix rule otherwise.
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
- `enclosure-backup` and `enclosure-backup-scheduler`: `./config:/app/config:ro` with Compose `group_add: [APP_GID]` so `0640` private keys and `library.json` are readable without root.
- `docker-compose.secrets.yml`: add commented examples for `external-only` observe mode using either bind-mounted read-only directories (`KEY_LIBRARY_EXTERNAL_DIR` in Admin, `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` in UI) or Docker Compose file-backed `secrets:` mounted under `/run/secrets/`.

#### Kubernetes

Document two supported Kubernetes profiles and ship verified sample manifests under `deploy/kubernetes/`. In all Kubernetes manifests, non-root group access uses pod `securityContext.fsGroup: APP_GID` and `securityContext.supplementalGroups: [APP_GID]` (never the Compose-only `group_add` key):

1. **Kubernetes Secret and ConfigMap live refresh:**
   Kubernetes Secret and ConfigMap directory volumes update atomically via a `..data` symlink to a sibling timestamped directory (`..YYYY_MM_DD_...`), which plain `O_NOFOLLOW` rejects. Rather than adding init containers and copy sidecars, extend `app/services/external_ssh_keys.py` to support kubelet's `atomic-writer` layout for native Secrets, ESO-synced Secrets, `KEY_LIBRARY_BINDINGS_FILE`, and `KEY_LIBRARY_METADATA_FILE`:
   - Open the volume root directory with `O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC` (`dir_fd`).
   - Open regular leaves directly with `O_NOFOLLOW`; if `<leaf>` is a symlink starting with `..data/`, validate `..data` resolves to a direct child name (`..*`, no `/` or `..`), open that child directory with `O_DIRECTORY | O_NOFOLLOW`, then open the leaf with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC` requiring `S_ISREG`, `st_nlink == 1`, and `samestat`. Reject all other symlinks.
   - Admin and UI pick up Secret and binding/metadata ConfigMap updates automatically with zero sidecars (a memory-backed `emptyDir` copy sidecar remains only as an optional fallback for non-kubelet mounts).
2. **External Secrets / Native Kubernetes Secrets profile (recommended for production):**
   - `config.yaml` mounted from a Git-managed ConfigMap **directory** volume (never `subPath`, which cannot observe live updates).
   - **Admin-owned bindings and read-only metadata projection outside Git (decided Dec 21):** Admin stores active bindings in `library.json["bindings"]` and patches one dedicated non-secret ConfigMap (`KEY_LIBRARY_BINDINGS_CONFIGMAP`, e.g. `tnj-key-bindings`, via a narrow Role granting `get`/`patch` on that single resource name only) on every `library.json` commit, Admin startup, backup restore, and observed external-dir refresh with two keys:
     - `key-bindings.json` (`KEY_LIBRARY_BINDINGS_FILE=/run/key-bindings/key-bindings.json`): active per-system `{ key_id, key_fingerprint, updated_at, rotation_id }` bindings.
     - `key-metadata.json` (`KEY_LIBRARY_METADATA_FILE=/run/key-bindings/key-metadata.json`, schema `tnj-key-metadata-v1`, <= 256 KiB): read-only per-key metadata projected from `library.json` across `keys`, `external_records`, and observed external public keys (`id`, `source`, `algorithm`, `fingerprint`, `state` (`"active"` | `"rotating"` | `"retired"`), `retired_at`, `rotated_to`; zero private bytes, hostnames, usernames, or secret-store tokens).
     `enclosure-ui` mounts that ConfigMap as a directory volume (never `subPath`), receiving key switches, fingerprints, and retirement tombstones across every node with zero Git commits and zero RWO Multi-Attach.
   - Native Kubernetes Secrets (managed directly or synced by ESO from BWS or any cloud secret manager): Admin mounts the public Secret (`defaultMode: 0444`) at `KEY_LIBRARY_EXTERNAL_DIR=/run/reader-public`; UI mounts the private Secret (`defaultMode: 0440` with pod `securityContext.fsGroup: APP_GID`, N7) at `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=/run/reader-private`.
   - **Admin exclusive RWO PVC and scheduler export path (D2):** Admin runs with `KEY_LIBRARY_MODE=secret-store` (or `external-only`) and a **required** small ReadWriteOnce PVC at `KEY_LIBRARY_DIR` mounted **only** by the `enclosure-admin` pod (never mounted into `enclosure-backup`, `enclosure-backup-scheduler`, or `enclosure-ui`, eliminating `Multi-Attach error` on multi-node clusters). On every `library.json` commit (and on Admin startup / before auto-stop), Admin pushes the validated non-secret `library.json` bytes (<= 2 MiB, zero private keys) to `enclosure-backup-scheduler` over the authenticated scheduler API (dedicated internal Service + bearer token + `NetworkPolicy` in Kubernetes) and appends a config-change journal event. `enclosure-backup-scheduler` atomically saves that snapshot on its own PVC (`<BACKUP_ARCHIVE_STATE_DIR>/key-library-state.json`, `0640`) and includes it as `config/ssh/library.json` (`KEY_LIBRARY_STATE_KEY`) in config and full backups, even when Admin is auto-stopped or scheduled on a different node. Manual Admin-driven backup/restore reads and writes Admin's own RWO PVC directly (and pushes the merged `library.json` back to the scheduler and updates `key-bindings.json` + `key-metadata.json` in `KEY_LIBRARY_BINDINGS_CONFIGMAP` after restore).
   - UI runs with `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR=/run/reader-private`, `KEY_LIBRARY_BINDINGS_FILE=/run/key-bindings/key-bindings.json`, and `KEY_LIBRARY_METADATA_FILE=/run/key-bindings/key-metadata.json`, and never mounts Admin's secret-store token, RWO PVC, or public dir. `KeyLibrary` reads `KEY_LIBRARY_METADATA_FILE` via the bounded kubelet `..data` reader and stat-keyed cache (failing closed if configured and missing or malformed), so `KeyLibrary.resolve_private` and `POST /internal/ssh/verify-key` enforce fingerprints and local/external `key_retired` tombstones even while upstream external Secrets still expose retired private keys.
3. **PVC-backed managed library profile (local private keys in Kubernetes, D2):**
   - Because Admin (`rw`), UI (`ro`), and backup pods (`ro`) must all access `KEY_LIBRARY_DIR` in this profile, multi-node clusters **must** back `KEY_LIBRARY_DIR` with a **ReadWriteMany (RWX)** PVC (for example NFS, CephFS, or Longhorn RWX) using `securityContext.fsGroup: APP_GID` and `securityContext.supplementalGroups: [APP_GID]`.
   - An RWO PVC is supported in Profile 3 **only** when Admin, UI, and backup run as containers inside a **single multi-container Pod** sharing the volume (or a single-node cluster whose CSI driver allows same-node multi-pod RWO; `ReadWriteOncePod` drivers still require one Pod). Never mount an RWO PVC across separate pods on a multi-node cluster.
   - Included in the Kubernetes backup scope (#1676) with `config.yaml` and `known_hosts`.

Update `docs/ADMIN_TRUST_BOUNDARY.md`, `wiki/Docker-and-GHCR-Deployment.md`, `wiki/Admin-UI-and-System-Setup.md`, one plain setup page per supported external backend, and `tests/test_container_contract.py` when `#1802` lands.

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
- **Platform scope (decided Dec 21):** `SystemConfig.truenas.platform` (`app/config.py`) admits `core`, `scale`, `linux`, `quantastor`, `esxi`, `ipmi`, and `proxmox`, whereas `SystemSetupBootstrapRequest.platform` (`app/models/domain.py`) omits `proxmox` (API-only per `docs/PROXMOX_VE.md`) and `account_bootstrap.py::_setup` refuses `esxi` (`ESXI_BOOTSTRAP_UNSUPPORTED_DETAIL`) and `ipmi` (`IPMI_BOOTSTRAP_UNSUPPORTED_DETAIL`).
  - **Version 1 supported:** `core`, `scale`, `linux`, and `quantastor`.
  - **Deferred to a later paired slice:** `esxi` (requires host install, `/sbin/auto-backup.sh` reboot persistence, and removal together under the same pinned-descriptor `authorized_keys` contract below; refused cleanly in v1).
  - **Unsupported in v1:** `ipmi` (BMC-only, no host SSH) and `proxmox` (API-only today; see Proxmox VE analysis below). Unsupported platforms display an explicit `Unsupported on this platform` state with a clear reason.

### Proxmox VE investigation and future SSH design

- **Why Proxmox VE stays unsupported in v1:**
  1. **No PVE API for host SSH keys:** The Proxmox VE REST API (`/api2/json/...`) manages cluster/node status, VMs/containers, storage, and PVE auth realms/cloud-init guest keys, not host SSH `authorized_keys`. Using interactive console endpoints (`/nodes/{node}/termproxy` or `vncshell`) would require root-equivalent `Sys.Console` privileges and break `docs/PROXMOX_VE.md`'s read-only audit-token boundary (`app/services/proxmox_api.py::allow_get`).
  2. **TNJ's `proxmox` platform is strictly API-only today:** `docs/PROXMOX_VE.md`, `app/services/proxmox_api.py`, and `app/services/system_setup.py::default_ssh_commands_for_platform` (`[]`) use zero SSH collection and store no SSH host list. Without a real SSH consumer on `enclosure-ui`, step 3 (`POST /internal/ssh/verify-key`) would have nothing to verify. Operators who want Linux/SAS/SES SSH collection from a Proxmox host today can configure it as a `linux` system with a dedicated `jbodmap` account and use v1 multi-host push and rotation without touching `root` or `pmxcfs`.
- **Safe design if TNJ adds Proxmox SSH collection later (post-v1 paired slice):**
  1. **Preferred path (least-privilege `jbodmap` service account):** PVE's cluster filesystem (`pmxcfs`) replicates only `/root/.ssh/authorized_keys`. A non-root `jbodmap` user with narrow sudoers stays local per node and reuses the standard multi-host `linux` push and rotation flow across all cluster nodes with zero risk to PVE's inter-node cluster keys.
  2. **If a future slice specifically targets `root` (`pmxcfs`-replicated keys):**
     - **Detect cluster vs standalone first:** Inspect `readlink /root/.ssh/authorized_keys`, `pvecm status` (quorum), and `/etc/pve/.members`.
     - **Clustered host (`/root/.ssh/authorized_keys -> /etc/pve/priv/authorized_keys`):** Refuse unless `Quorate: Yes` (`pmxcfs` is read-only without quorum). Perform **one write per cluster** to `/etc/pve/priv/authorized_keys` without breaking the `/root/.ssh/authorized_keys` symlink (never `os.replace()` the symlink itself; verify `pmxcfs` FUSE write/rename semantics on a real disposable PVE cluster before implementing). Preserve every non-TNJ line strictly (especially inter-node `root@<node>` cluster keys required for live migration, HA, and storage replication), editing only the exact `(algorithm, blob)` line and refusing if the successor key is missing. Then **verify on every cluster member** via `POST /internal/ssh/verify-key` (confirming `pmxcfs` replicated the successor key to every node before step 4/5, and confirming the old key fails `auth_failed` on every node after step 5).
     - **Standalone non-cluster PVE host (or non-symlink regular `/root/.ssh/authorized_keys`):** Detect single-node / regular-file layout and run the single-host pinned-descriptor `linux` path (`sshd -T -C`, preserving any valid symlink target and never converting a symlink into a regular file).

### Preserving sudo write capability (B3)

`account_bootstrap.py::_install` wraps installation in `app/services/bootstrap_grants.py::recording_bootstrap`, which publishes `unverified` on entry and only re-records `write` when `install_sudo_rules` is true and verified. Running a key-only push through `_install` as written would demote `write_capability()` to `partial` on every host, while sending default sudo fields would drop existing write grants.

`KeyPushService` solves this with two explicit modes:

1. **Key-only install mode (`mode: "key_only"`, default for key re-push and `#1804` step 2):** Acquires the same per-account stable-sibling `.lock` file used by `app/services/bootstrap_grants.py::recording_bootstrap` (R5, serializing against concurrent System Setup bootstraps so `user.query` -> `user.update` cannot race and drop a key) **without** publishing `"unverified"` or modifying the receipt file (`write` or `read` stays intact), and installs/merges the public key without touching sudoers.
2. **Full account/policy push mode (`mode: "account_and_policy"`):** Used when installing or updating sudo rules on a system. Carries forward the saved system's policy via `admin_service/services/account_bootstrap.py::saved_sudo_commands_for_system` and inspects the existing receipt (`app/services/bootstrap_grants.py::_read`) so `allow_write_commands` stays `True` whenever the prior receipt is `write` (unless the operator explicitly disables writes).

### Safe remote `authorized_keys` edits

Every remote `authorized_keys` write in this design (Linux/QuantaStor install/bootstrap in `account_bootstrap.py` replacing shell `_LINUX_KEYS` redirects, multi-host key push in `KeyPushService` §5, rotation step 2 install and step 5 removal in §6, and the later ESXi and any future Proxmox slices) must obey the same pinned-descriptor security contract:

1. **Validate ownership and mode first:** Walk and pin `$home_dir` and `$home_dir/.ssh` via `O_DIRECTORY | O_NOFOLLOW` (creating `.ssh` at `0700` via `dir_fd` on `$home_dir` if absent during install) and open `authorized_keys` with `O_NOFOLLOW`. Verify non-permissive ownership and modes before any read or write (`$home_dir` not group/world-writable; `.ssh` `0700`; `authorized_keys` regular file, `st_nlink == 1`, `0600`, owned by `svc_user`, or `root` only where legitimately root-owned).
2. **Write as `svc_user` wherever possible (not `root`):** Even when connected via a privileged bootstrap login (`root` or `sudo`), drop UID/GID/supplementary groups to `svc_user` before creating backups, temp files, or replacements inside a `svc_user`-owned `$HOME/.ssh` tree so a compromised service account can never redirect a privileged writer into `/root/.ssh/authorized_keys` or another root-owned file. Only write as `root` when the target path itself is legitimately root-owned (for example, a root-managed `AuthorizedKeysFile` or the later ESXi slice), still strictly under pinned descriptors.
3. **Descriptor-relative `O_NOFOLLOW | O_EXCL` creation on pinned parent and file descriptors:** Using the pinned `.ssh` parent `dir_fd`, create any backup file with a non-predictable unique name (`authorized_keys.bak.<epoch>.<rand>`) and the replacement staging file via `O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW` at `0600` relative to `dir_fd`, `fsync` both, and atomically swap via descriptor-relative rename (`os.replace(tmp_name, "authorized_keys", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)`).
4. **Refuse on any drift without writing:** Pin both the parent `dir_fd` and opened `authorized_keys` fd and re-verify `fstat` (`st_dev`, `st_ino`, `st_uid`, `st_gid`, `st_mode`, `st_nlink == 1`) before writing and before replacement. Refuse immediately without writing or renaming on any symlink, hardlink, unexpected owner or mode, or parent/file inode change between checks.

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

1. Resolve the service public key once via `KeyLibrary.resolve_public(key_id, expected_fingerprint=payload.expected_fingerprint)`. When `allow_path_override: true` supplies `service_key_path` (or `bootstrap_key_path`), resolve any library-matching path through `KeyLibrary.match_legacy_path` first so retired library keys cannot bypass `key_retired`. Fail closed on any fingerprint mismatch for all keys (local and external).
2. Validate the requested host subset against `required_ssh_hosts` and reject unsupported platforms cleanly.
3. Run hosts with bounded concurrency (at most 2 concurrent SSH sessions via a bounded executor/semaphore, serialized per normalized host). A failure on one host never cancels or skips the others.
4. For each host:
   - Resolve its `known_hosts_path` via `bootstrap_ssh_target`.
   - Run `ServiceAccountBootstrapService.preflight` and then either the key-only installer (preserving receipts) or `bootstrap_service_account` with carried-forward saved policy; on Linux and QuantaStor, both paths edit `authorized_keys` exclusively through the §5 pinned-descriptor `svc_user` contract above.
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

**Invariant (B4):** Key IDs are immutable. Every rotation (`local`, `secret-store`, or `external-only`) uses a distinct `new_key_id` so old and new keys coexist in the library, in Kubernetes Secrets, and on every appliance until step 5 completes. There is no same-id rotation mode; an out-of-band external overwrite under an existing `key_id` is handled as an incident via §4/§5.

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

1. **Create or select successor (`creating_successor` -> `awaiting_sync` -> `installing_successor`):**
   - **Pre-rotation orphaned-deployment reconciliation:** Before creating or selecting a successor key, check `old_key_id`'s active `deployments` rows against the union of `required_ssh_hosts(system)` across `target_system_ids` (all saved systems whose effective binding resolves to `old_key_id`, covering explicit `ssh.key_id`, `library.json["bindings"]`, explicit legacy library `ssh.key_path`, and the implicit legacy default). If any active deployment references a `(host, port, ssh_user)` outside that set (for example, a host removed from a saved system or belonging to an unbound system), refuse to start with `409 rotation_unreconciled_deployments` naming each orphaned `(host, port, ssh_user)` and `next_step`: either re-attach the host to a bound saved system (so it enters `required_ssh_hosts(system)` normally) or explicitly acknowledge those exact rows as decommissioned/externally managed (`acknowledge_orphaned_deployments`, marking them `status: "decommissioned"` in `library.json`). Once reconciled, the rotation snapshots `target_system_ids` and the union of `required_ssh_hosts(system)` across those saved systems **only**, so every rotation host stays strictly inside the authorization set shared by `KeyPushService` (§5) and `POST /internal/ssh/verify-key` (step 3). (If a host is later removed from saved systems mid-rotation, step 6 already requires explicit operator acknowledgement as decommissioned before retirement.)
   - `local` mode: generates successor key (default name `<old_id>-<YYYYMMDD>`, editable by operator), links `new.rotated_from = old_id`, `old.rotated_to = new_id`, sets `old.state = "rotating"`, and commits the reconciled `target_system_ids` and `required_ssh_hosts(system)` union snapshot.
   - `secret-store` mode: runs `KeyStoreBackend.check_sync_path` first (failing with `409 key_store_sync_unconfigured` and zero upstream API calls if no sync path is wired, D4), calls `KeyStoreBackend.create_keypair` for `new_key_id`, records backend identifiers (`store_backend`, `store_secret_ids`), commits the reconciled snapshot, and pauses in `awaiting_sync` until `KEY_LIBRARY_EXTERNAL_DIR` exposes `new_key_id` with matching `new_fingerprint` (showing `sync_status` wait time and force-sync hint per N5).
   - `external-only` mode (native Kubernetes Secrets, Docker/Compose secrets): the operator or an agent provisions the successor keypair in their store; in TNJ they select it by a distinct `new_key_id` (refusing `new_key_id == old_key_id`, any retired ID, or a key in another active rotation) and confirm its expected `new_fingerprint`. TNJ commits the reconciled `target_system_ids` and `required_ssh_hosts(system)` union snapshot (`mode: "external-only"`, recording `external_records[old_id].rotated_to = new_key_id` and `state = "rotating"`) with no `KeyStoreBackend.create_keypair` call, waits in `awaiting_sync` until the existing external reader (`KEY_LIBRARY_EXTERNAL_DIR`, including kubelet `..data` refresh) exposes `new_key_id` with matching `new_fingerprint` (failing closed with `key_fingerprint_changed` on drift), and then enters the existing install, verify, switch, and remove-old steps. At step 6, the old key's secret stays untouched in the store and TNJ only shows `KeyStoreBackend.retire_notice(record)` naming what to retire (owner decision).
   - Refuses to start rotation on unsupported platforms (`esxi`, `proxmox`, `ipmi` per §5) with a clear message and zero manual instructions.

2. **Install successor (`installing_successor`):**
   - Pushes `new_key_id`'s public key to every host with `installed == false`, calling `KeyPushService` (#1803) in **`mode: "key_only"`** with `expected_fingerprint = new_fingerprint` so sudoers and `bootstrap-grants` write receipts remain untouched (B3).
   - **Platform privilege honesty:**
     - On TrueNAS CORE and SCALE, `midclt call user.update` requires a privileged login (`root` or middleware admin); the least-privilege `jbodmap` service account deliberately does not hold `user.update` privileges, so Admin asks for one-time setup credentials (password or admin bootstrap key) rather than weakening `jbodmap`'s sudo rules.
     - On Linux and QuantaStor, when `old_key_id`'s private half is available locally in Admin and the operator only needs to append a key to `jbodmap`'s own `$HOME/.ssh/authorized_keys`, Admin can optionally connect as `jbodmap` using `old_key_id` with zero password prompt; if that fails (for example, root-owned `authorized_keys` or Admin has no private key in Kubernetes), Admin falls back cleanly to one-time credentials, still running the `authorized_keys` update under the §5 pinned-descriptor `svc_user` contract (dropping to `svc_user` whenever `$HOME/.ssh` is service-account-owned).

3. **Verify successor (`verifying_successor`, approved Dec 21):**
   - Because `enclosure-ui` is the real SSH consumer (Admin holds no private keys in Kubernetes, and even in Compose Admin verifying locally does not prove UI mounts, `0640` group access, or config reload), step 3 always delegates verification to an authenticated internal endpoint on `enclosure-ui` (`POST /internal/ssh/verify-key`) in **every** deployment mode.
   - **Transport isolation (R6):** In Compose, bind over a shared Unix socket (matching `history_service/backup_scheduler/main.py` and `admin_service/services/backup_scheduler_client.py`). In Kubernetes, serve `/internal/ssh/verify-key` on a **dedicated internal-only listener/port** (separate app instance that no public Service or Ingress routes to), authenticated with a bearer token from a Kubernetes Secret compared via `hmac.compare_digest`, plus a `NetworkPolicy` allowing only the Admin pod.
   - **Endpoint guardrails:** The UI validates caller auth, checks `(host, port, ssh_user)` against its own `required_ssh_hosts(system)` for `system_id` and `key_id` against its own library (reading `KEY_LIBRARY_METADATA_FILE` in Kubernetes Profile 2 to enforce fingerprints and local/external `key_retired` tombstones without mounting Admin's PVC, §4), rate-limits calls, opens `key_id` via `KeyLibrary.resolve_private`, connects with `allow_agent=False`, `look_for_keys=False`, and strict `known_hosts`, and runs only a fixed harmless read (`sudo -n -l` when sudo rules are configured, else `true`).
   - **Response includes effective UI binding (B5):** Returns `{ ok, code, verified_fingerprint, effective_binding: { key_id, fingerprint, last_session_fingerprint, last_session_ok } }` (resolving the UI's effective binding across explicit `ssh.key_id`, `KEY_LIBRARY_BINDINGS_FILE`, explicit legacy `ssh.key_path`, and the implicit legacy default) so Admin confirms both successor login from the UI container and which key the UI is currently bound to dial, preventing legacy path-bound systems from passing step 5's UI-binding gate.
   - **Hard stop gate:** Any verification failure marks that host `verified = false` and blocks step 5 on that host without blocking other verified hosts.

4. **Switch systems (`switching_systems`):**
   - A system is eligible to switch only when **every** host in `required_ssh_hosts(system)` has `verified == true`.
   - Writable `config.yaml` (default Compose): Admin atomically updates `ssh.key_id = new_key_id` and `ssh.key_fingerprint = new_fingerprint` (removing any redundant legacy `ssh.key_path`) under `_CONFIG_WRITE_LOCK`; the UI reloads without restart (#432).
   - Read-only Git-managed `config.yaml` (decided Dec 21, R4): Admin writes the new binding (`key_id`, `key_fingerprint`, `rotation_id`, `updated_at`) into `library.json["bindings"]` and publishes `key-bindings.json` to `KEY_LIBRARY_BINDINGS_CONFIGMAP` (Kubernetes) or `KEY_LIBRARY_BINDINGS_FILE` (shared volume) so rotation finishes inside Admin with zero Git commits. Step 5 still verifies the live UI effective binding via `POST /internal/ssh/verify-key` so ConfigMap propagation lag can never trigger premature old-key removal. If an operator leaves bindings projection unconfigured on a read-only `config.yaml`, Admin prints the copy-ready YAML patch and provides **Check config now**.

5. **Remove old key (`removing_old_key`, anti-lockout safety rails):**
   - **Three explicit safety rails (enforced server-side for Admin UI and HTTP API):**
     1. **Hard verification and live UI-binding gate (no bypass):** Before any remote removal command runs on a host, `KeyRotationService` requires `host.verified == true` for `new_key_id` (`new_fingerprint`), `phase != "stale_after_restore"`, and a live `POST /internal/ssh/verify-key` check proving every system targeting `(host, port, ssh_user)` reports `effective_binding.key_id == new_key_id`, `effective_binding.fingerprint == new_fingerprint`, **and** a passing UI login session with `new_fingerprint`. Admin's own view of `settings.systems` alone is never sufficient, and no force or override flag can skip this gate.
     2. **Explicit confirmation required:** `POST /api/admin/keys/{id}/rotation/remove-old` (and the Admin confirmation dialog) requires an explicit confirmation payload (`confirm_remove_old: true`, `old_key_id`, `old_fingerprint`, `new_key_id`, `new_fingerprint`, and target `hosts`) matching the active rotation, blocking accidental clicks, stale tabs, and blind agent retries.
     3. **Clear human, API, and agent refusals:** Failing any check returns `409 Conflict` with a specific code (`rotation_verify_required`, `rotation_ui_binding_stale`, `rotation_stale_after_restore`, `rotation_confirmation_required`, `rotation_removal_unverified`), a plain-English `detail` naming the host and key IDs, and an explicit `next_step` naming the prerequisite to run first.
   - **Platform-specific removal scripts (`admin_service/services/key_rotation.py`):**
     - **TrueNAS CORE and SCALE:** Exclusively through `midclt call user.query` + isolated `python3 -I` filter (mirroring `_MERGE_KEYS` in `account_bootstrap.py`) + `midclt call user.update "$svc_id" '{"sshpubkey": ...}'`. Removes only lines matching `(old_algorithm, old_blob)`, refuses to commit if `(new_algorithm, new_blob)` is missing, and re-queries `user.query` to confirm absence. Direct `authorized_keys` edits on CORE/SCALE are forbidden and tested negatively.
     - **Linux and QuantaStor (R2, N8):** With the one-time privileged login, run `sshd -T -C user=<svc>,host=,addr=` so `Match` blocks and every `AuthorizedKeysFile` entry are evaluated accurately. **Refuse with guidance** if `sshd -T -C` is unavailable or returns unsupported tokens. Expand every effective `AuthorizedKeysFile` path (`%h`, `%u`, `%%`); if the old key blob appears in any file outside `$home_dir/.ssh/authorized_keys`, refuse with guidance naming the file(s) rather than editing only the default file. Otherwise enforce the §5 pinned-descriptor `authorized_keys` contract: validate `$home_dir`, `.ssh` (`0700`), and `authorized_keys` (`0600`, `S_ISREG`, `st_nlink == 1`) ownership and mode first via pinned parent (`O_DIRECTORY | O_NOFOLLOW`) and file descriptors; drop to `svc_user` for the writes wherever `$HOME/.ssh` is owned by `svc_user` (never writing as `root` into a service-account-owned directory); verify the successor blob is present; create a unique `0600` backup (`authorized_keys.bak.<epoch>.<rand>`) and replacement temp file via descriptor-relative `O_NOFOLLOW | O_EXCL` on the pinned `.ssh` `dir_fd`, `fsync`, and atomically swap via descriptor-relative rename (`src_dir_fd`/`dst_dir_fd`); and refuse without writing or renaming on any drift (symlinks, hardlinks, unexpected owner or mode, or parent/file inode changing between checks). Confirm the old key blob is absent from **every** effective file, and (when the UI still holds `old_key_id`'s private half) confirm via `POST /internal/ssh/verify-key` that a login attempt with `old_key_id` fails authentication (`auth_failed`) before setting `old_removed = true`; refuse with `rotation_removal_unverified` and guidance whenever removal cannot be proven.
     - **ESXi, Proxmox, and IPMI (§5):** Refused with a clear message and zero manual instructions (ESXi waits for a paired install + `auto-backup.sh` persistence + removal slice obeying the same §5 pinned-descriptor `authorized_keys` contract; Proxmox is API-only in v1; IPMI has no host SSH).
   - Updates `library.json` `deployments`: removes the host from `old_key_id`'s active deployments and confirms `new_key_id`'s deployment.

6. **Retire old key (`retiring` -> `retired`):**
   - Precondition: zero systems bind `old_key_id` via explicit `ssh.key_id`, `bindings`, or explicit/implicit legacy library paths (confirmed in both Admin and UI effective bindings), and every host in the rotation either has `old_removed == true` or was explicitly acknowledged as decommissioned/unreachable by the operator in the UI.
   - Local key: unlinks `<old_id>` private file, keeps `<old_id>.pub` and manifest tombstone (`state: "retired"`, `retired_at`, `rotated_to`), marks rotation complete.
   - External / secret-store key (every backend, confirmed Dec 21–22): sets `external_records[old_id].state = "retired"` (`retired_at`, `rotated_to`) immediately so bind, push, rotation, and active pickers reject it (`key_retired`, R3). Admin **never changes or deletes** secrets in any external store; Admin retires only its own record and displays `KeyStoreBackend.retire_notice(record)` naming the exact backend and secret name/path/UUID for the user or an external agent to retire.
   - Standalone `POST /api/admin/keys/{id}/retire` enforces the same effective-binding check (including legacy `ssh.key_path` and implicit defaults) and returns `409 key_in_use` naming every bound system when still referenced.

## 7. Failure modes and Admin-only recovery

Every failure leaves the system in a safe, inspectable state and gives the operator an Admin UI action to recover without hand-editing appliance files:

| Failure scenario | How it is detected | State invariant | Admin-only recovery |
| --- | --- | --- | --- |
| Admin restarts or auto-stops mid-generate or mid-import | `write_atomically` removes uncommitted `.tmp` files; `library.lock` closes on process exit. | Manifest and key pair are either both committed or neither exists. | Reload Keys card and retry generate/import. |
| Admin restarts mid-rotation | `rotations` entry persisted in `library.json` after each host and step (on Admin's exclusive K8s RWO PVC). | Completed hosts keep `installed`/`verified`/`old_removed` flags. | Reopen Keys card; click **Resume rotation** on the `Rotating` badge. |
| `library.json` missing or restored from pre-library backup | `KeyLibrary` detects missing manifest on load. | Existing files are never renamed or overwritten; read-only services adopt in memory. | Admin adopts files automatically on next load/write. |
| Older backup restored after a finished rotation (N1, D1, D3) | `ssh_keys` covers `key_library_state` (no target overlap); additive key-file union preserves live keys; manifest merges tombstones monotonically; `config.yaml` restore resolves `ssh.key_id` plus explicit and implicit legacy library paths against merged tombstones. | Live bound/newer rotated private keys are never deleted; tombstones never shrink; retired archive private keys are quarantined; restored rotations become `stale_after_restore`; `config.yaml` restore refuses `409 restore_would_rebind_retired_key` unless `preserve_live_key_bindings: true` (applied to both `key_id`-bound and legacy path-bound systems). | Review restore warnings; re-verify any `stale_after_restore` rotation before resuming; choose `preserve_live_key_bindings: true` when restoring an older or pre-migration `config.yaml` onto rotated hosts. |
| `library.json` corrupt JSON or invalid schema | Strict schema validation on load raises a structured warning. | Mutations fail closed (`library_manifest_corrupt`) instead of overwriting unknown state. | Restore from backup via Admin Backup/Restore, or trigger **Rebuild manifest from key files** (preserving tombstones from backup if available). |
| Local key filename fails legacy charset (B2) | Adoption scan checks `_NAME` regex. | File is never silently dropped or renamed. | Keys card lists the warning with an **Import as new id** action. |
| Local and external key share a name on upgrade (R1, N2) | Library load detects name overlap. | Preserves `#1906` resolution; marks local-path systems `collision` (never `migratable`). | Keys card shows collision warning with **Import as new id** (copies local key and rebinds atomically). |
| Private key replaced on disk (fingerprint drift) | `resolve_private` / `resolve_public` re-hashes key and compares to manifest. | Local connects and all pushes/installs/rotations fail closed (`key_fingerprint_changed`). | Keys card flags the key; generate/import replacement or run rotation. |
| External key overwritten in place under same id (B4) | External fingerprint differs from recorded deployments / `ssh.key_fingerprint`. | Treated as an incident, not rotation; pushes require explicit confirmation of new fingerprint. | Click **Install new public key on hosts** on the flagged key to push via `#1803` with one-time setup credentials. |
| Retired local or external `key_id` (R3) | `keys[id].state` or `external_records[id].state == "retired"` (projected to UI via `KEY_LIBRARY_METADATA_FILE` in K8s Profile 2), matched via explicit `key_id` or legacy library paths. | Refused by bind (including `allow_path_override: true`), push, rotation, restore, `resolve_private`, runtime SSH, and UI verify (`key_retired`), omitted from active pickers, and never falls back. | Edit bound system in System Setup to pick an active library key (and retire the old secret in the external store using Admin's displayed cleanup notice). |
| Active deployment outside bound systems' `required_ssh_hosts` | Rotation step 1 checks `deployments` against `required_ssh_hosts(system)` across `target_system_ids`. | Rotation refuses to start with `409 rotation_unreconciled_deployments`; push and UI verify stay strictly bounded to `required_ssh_hosts(system)`. | Re-attach the host to a bound saved system, or explicitly acknowledge the orphaned deployment row as decommissioned before starting rotation. |
| Read-only `config.yaml` (GitOps) or ConfigMap propagation lag (B5, R4) | Writability probe and UI effective-binding check on `/internal/ssh/verify-key`. | Admin updates `KEY_LIBRARY_BINDINGS_CONFIGMAP` / `KEY_LIBRARY_BINDINGS_FILE` with zero Git commits; step 5 stays hard-blocked until UI reports the successor binding. | Wait for kubelet refresh and click **Check config now** (or apply copy-ready YAML if bindings projection is unconfigured). |
| `secret-store` mode enabled without a working sync path (D4) | `KeyStoreBackend.check_sync_path` on startup and pre-generate (e.g. Compose with `bitwarden-sm`). | Generate and rotation step 1 refuse `409 key_store_sync_unconfigured` with zero upstream API calls; no orphaned secrets left pending forever. | Wire an external sync path (`KEY_LIBRARY_EXTERNAL_DIR` + UI `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR`) or switch `KEY_LIBRARY_MODE=local`. |
| Second secret-store write fails mid-create (e.g. Bitwarden SM public project succeeds, private project fails; #1802) | `KeyStoreBackend.create_keypair` catches the second-write error after recording the first write's identifier. | Because external secret stores are add-only (`can_delete = False`), Admin cannot remove the first entry, does not bind the key, and leaves no partial `pending_external` or local private key behind. | Admin returns the error and names the exact entry that was left (backend, project/path, secret name/UUID) so the person or an external agent can delete it before retrying. |
| Secret-store sync lag or ExternalSecret error (N5) | `pending_external` entry remains unmatched after expected `refreshInterval`. | Private key was never stored on Admin; old keys keep working. | Keys card shows wait window, fingerprint, copy-ready `kubectl annotate ... force-sync`, and **Refresh**. |
| Multi-host push fails on 1 of 3 hosts | Per-host preflight/bootstrap result. | Succeeding hosts keep installed key and write receipts; UI `write_capability` stays `partial` naming missing host. | Fix remediation shown in row (or click inline **Trust this host key**), then click **Retry this host**. |
| Step 5 requested before verify passes or without confirmation | Server-side gate in `KeyRotationService` (Admin UI and HTTP API). | Returns `409` (`rotation_verify_required`, `rotation_ui_binding_stale`, `rotation_stale_after_restore`, or `rotation_confirmation_required`) with `next_step`; old key stays untouched on every host. | Run step 3 verify (and confirm switch in step 4), then submit explicit confirmation naming both keys and hosts. |
| Non-default Linux `AuthorizedKeysFile` or unprovable removal (R2, N8) | `sshd -T -C user=<svc>,host=,addr=` unavailable, old blob in extra file, or old key still authenticates. | Step 5 refuses removal and never sets `old_removed = true` when removal cannot be proven. | Admin displays the detected file(s) or probe failure and remediation guidance. |
| Remote `authorized_keys` symlink, owner/mode, or parent-swap drift | Pinned-descriptor `O_NOFOLLOW\|O_EXCL` checks and `fstat` owner/mode/inode verification during install, push, or rotation removal (§5, §6). | Refuses immediately without writing or renaming; symlink targets and root-owned files stay untouched. | Inspect and fix `$HOME/.ssh` ownership, modes, or unexpected symlinks on the target host, then retry push or step 5. |
| Existing restricted SSH key options on appliance (`key_restricted`) | `_MERGE_KEYS` / `_LINUX_KEYS` emits `TNJ_KEY_RESTRICTED=1`. | No duplicate unrestricted copy is added. | Admin warns operator to pick another key or clear restrictions intentionally. |
| Bad symlink, hardlink, or private key in `KEY_LIBRARY_EXTERNAL_DIR` | Bounded reader + `_public_line` checks. | Bad entry skipped with explicit warning; managed keys keep operating. | Fix external mount/Secret and click **Refresh** on Keys card. |
| Debug bundle requested with secrets (N6) | `SSH_KEYS_KEY` excluded; summary emits `ssh_user` + list hosts and runs `scrub_payload`. | Zero private bytes and zero raw host/user values or map keys enter a debug archive. | Operators get safe, scrubbed `key_library` summary in `debug/state.json`. |

## 8. Alignment with MCP full-control tools (#1836)

MCP `full` scope controls this app only (its settings, backups, restarts, and locate lights) and never changes a storage system. Keeping key-library state transitions in `KeyLibrary` lets the allowed MCP tools wrap the exact same validated services without duplicating logic:

- Read tools (`list_ssh_keys`, `get_ssh_key_public`, `get_ssh_key_rotation_status`, and `verify_ssh_key_rotation_successor` for read-only step-3 successor verification) return structured metadata, fingerprints, `used_by`, and `deployments`, never private material or container paths.
- Single-step audited write tools (`generate_ssh_key`, `rename_ssh_key`, and `start_ssh_key_rotation`) stay inside this app or only add a new key to a configured external secret store. An agent may run step 1 via `start_ssh_key_rotation` to create (in `local` or `secret-store` mode) or select (in `external-only` mode) the successor key and open the rotation record, because that stays inside this app or only adds a key without touching any appliance.
- Two-step `plan -> apply` write tools (`plan_migrate_ssh_key_bindings` / `apply_migrate_ssh_key_bindings`, `plan_switch_ssh_key_rotation_bindings` / `apply_switch_ssh_key_rotation_bindings` for step-4 app-only binding switches, and `plan_retire_ssh_key` / `apply_retire_ssh_key` for step-6 or standalone retirement) stay inside this app. All write tools enforce the exact same lock, writability, mode, `check_sync_path`, `expected_fingerprint`, UI-verify/binding gate, explicit confirmation payload, and structured `409` refusal (`code`, `detail`, `next_step`) rails as Admin HTTP routes.
- Key push and appliance-side rotation steps (`install` and `remove-old`) are not MCP tools; people still do those steps in Admin.
- External secret stores are add-only: Admin may add new keys there and never changes or deletes anything already there. `plan_retire_ssh_key` / `apply_retire_ssh_key` retires only TNJ's own record (`external_records[id].state = "retired"`) and returns `retire_notice` (exact backend + secret name/path/UUID) so the user or an external agent can handle cleanup in the secret store directly.

## 9. Test plan and rollout order

### Test plan by tier

All new Python test modules must be classified in `scripts/dev_check.py` (`WINDOWS_PORTABLE_TEST_MODULES` or `WINDOWS_EXCLUSIONS`) and assigned to one shard in `scripts/run_test_shard.py`.

| Child | Tier 1 (Unit, contract, JS, fixture Playwright) | Tier 2 (Fake appliance / Compose) | Tier 3 (Live disposable appliances) |
| --- | --- | --- | --- |
| #1799 Store | `tests/test_key_library.py`: first-load adoption, two-tier charset (B2), generate, import (Ed25519, RSA PEM/OpenSSH, ECDSA, passphrase/oversize refused, 422 never echoes PEM), `library.lock` concurrency, creation-time `0640`/`0644` modes, symlink/hardlink refusal, fingerprint drift, local + external `retired` enforcement (R3), `#1906` collision precedence (`collision` never `migratable` + **Import as new id**, R1/N2), read-only refusal, route tests, planted-key negative test + `debug/state.json` `scrub_payload` test proving raw hosts and `ssh_user` never leak as values or dict keys (N6). `tests/test_system_backup.py`: `KEY_LIBRARY_STATE_KEY` in default config/full backups (zero external private keys), encrypted FULL backup round-trip with **both** `key_library_state` and `ssh_keys` selected proving `ssh_keys` covers `key_library_state` with zero `_record_target` collision (D1), pre-upgrade FULL backup restore without `key_library_state` (D1), restore-after-rotation preserving live rotated private key + quarantining retired archive key + `stale_after_restore` + refusing `config.yaml` rebind via `restore_would_rebind_retired_key` unless `preserve_live_key_bindings: true` (N1/D3), and rotating in the default writable-Compose profile then restoring a pre-migration backup (`ssh.key_path` or implicit `/run/ssh/id_truenas` default) proving preflight refuses without `preserve_live_key_bindings: true` and keeps the system on the successor key when enabled. | Compose nonroot + backup worker test proving `APP_GID` reads `0640` private keys and `library.json`. | Backup/restore round-trip on release candidate. |
| #1800 Binding and migration | `tests/test_config*.py` and `tests/test_admin_service.py`: load matrix (`key_id` only, `key_path` library vs external vs override, both, implicit default with and without `ssh.password` + distinct `/run/ssh` mount + external `id_truenas` non-adoption per B1, `SSH_KEY_PATH` env-only), `KEY_LIBRARY_BINDINGS_FILE` overlay precedence and bounded kubelet `..data` reader, unknown/retired local & external `key_id` and legacy `ssh.key_path`/implicit default refusal (`key_retired` on runtime SSH and `save_system` including `allow_path_override: true`, R3), colliding local/external path marked `collision` and skipped by `migrate-bindings` + atomic **Import as new id** rebind (R1), fingerprint policy, stat-keyed cache invalidation (N4), bind-to-library save, read-only config bindings publish + YAML fallback, `private_key_warnings`, setup package + backup restore acceptance. | Image-only upgrade smoke verifying existing `key_path` and implicit-default configs keep working unchanged on startup. | Upgrade check against existing multi-system config. |
| #1801 Pickers and Keys card | `tests/js/admin_keys.test.js` (picker state omitting retired local & external keys per R3, override auto-expand, create-then-select, external read-only & incident badges); `qa/admin-robot.spec.js` (asserts no visible path input in default flow); `qa/admin-draft-target-ownership.spec.js`; `qa/ui-states.json` + `qa/ui-coverage.spec.js`; server rejects `service_key_path`/`bootstrap_key_path` without `allow_path_override: true`; `tests/test_route_contracts.py` + `qa/ui-routes.json` + `qa/ui-read-reach.json`. | Fixture browser legs + Admin clean-room browser QA. | Manual visual sanity check at 1600/1920 px. |
| #1802 External keys and secret store | `tests/test_key_library.py`: `external.json` merge, mismatch/malformed/private-material refusals, kubelet `..data` bounded single-hop reader accepting timestamped child and rejecting traversal/multi-hop symlinks, `key-metadata.json` (`KEY_LIBRARY_METADATA_FILE`) projection read by UI without Admin's PVC (enforcing fingerprints and external `key_retired` tombstones, failing closed when configured and missing/malformed), in-place external change incident notice (B4), pluggable `KeyStoreBackend` registry (`mounted-dir`/Docker secrets observe-only, `k8s-secret` observe-only, `bitwarden-sm` two-project writer stub asserting create-only API calls, zero external update or delete calls, partial second-write failure naming the leftover first-write secret without calling external delete, zero private files on Admin disk, `retire_notice` output, `pending_external` -> synced transition, and `requires_sync_path` refusing `409 key_store_sync_unconfigured` with zero BWS API calls when sync dirs are missing per D4). `tests/test_container_contract.py` & `tests/test_ci_contract.py` for Compose mounts, K8s `deploy/kubernetes/` Secret/ESO + exclusive Admin RWO PVC + scheduler export path + Profile 3 RWX/single-pod rule + `KEY_LIBRARY_BINDINGS_CONFIGMAP` single-resource Role carrying `key-bindings.json` and `key-metadata.json` (`securityContext.fsGroup`/`supplementalGroups`, zero `group_add` in K8s manifests per D2), and `bitwarden-sdk` hashed lock (`no-build = true`). | Compose secrets overlay smoke; ESO `dataFrom.find` + `templateFrom` prototype render check against pinned ESO version. | K8s staging sync test with native K8s Secrets / ESO + Bitwarden SM. |
| #1803 Multi-host push | `tests/test_bootstrap_write_capability.py` (parity between `required_ssh_hosts` and `write_capability`, QuantaStor VIP exclusion, missing-host summary); `tests/test_key_push.py` (multi-host fan-out, concurrency cap, partial failure isolation, single-host retry, `expected_fingerprint` fail-closed for external keys, retired local/external key refused via `key_id` or `allow_path_override: true` `service_key_path`/`bootstrap_key_path` per R3, `key_only` mode acquires account `.lock` without publishing `"unverified"` so `write_capability` stays `available` per B3/R5, policy mode carries forward `saved_sudo_commands_for_system`, Linux/QuantaStor install and push execute writes as `svc_user` on pinned descriptors with `O_NOFOLLOW\|O_EXCL` and refuse symlinks, unexpected owner/mode, or parent swap without writing, `esxi`/`proxmox`/`ipmi` unsupported-platform refusal, zero credential persistence). | `qa/fake-appliance/` two-container HA pair where one node has password login disabled and the second succeeds, then single-host retry clears it; verify write capability stays `available`. | Multi-host / HA push against disposable appliances. |
| #1804 Rotation and retirement | `tests/test_key_rotation.py`: 6-step state machine, pre-rotation `409 rotation_unreconciled_deployments` refusal for active deployments outside saved systems' `required_ssh_hosts(system)` and explicit `decommissioned` acknowledgement, legacy path-bound systems (explicit `ssh.key_path` and implicit default) included in `target_system_ids`, cleared of redundant `ssh.key_path` on step-4 switch, reflected in UI `effective_binding`, and blocking retire with `409 key_in_use`, immutable key IDs (B4), `external-only` rotation branch selecting an externally provisioned successor by distinct `new_key_id` and confirmed fingerprint (refusing same/retired ID or fingerprint drift), waiting on the existing external reader, entering install/verify/switch/remove-old with zero `create_keypair` calls, and leaving the old store secret untouched with `retire_notice`, Admin restart resume, write-enabled system stays `available` (B3), UI verify dedicated internal listener + constant-time token + allowlist/rate-limit checks + `KEY_LIBRARY_METADATA_FILE` retirement enforcement (R6), step-4 binding switch on writable `config.yaml` and `KEY_LIBRARY_BINDINGS_CONFIGMAP` / `KEY_LIBRARY_BINDINGS_FILE`, step-5 anti-lockout rails (refuses `409` with `rotation_verify_required`, `rotation_ui_binding_stale`, `rotation_stale_after_restore`, `rotation_confirmation_required` and `next_step`; zero bypass flags), CORE/SCALE removal asserts `midclt` `user.update` and zero direct `authorized_keys` edits, Linux removal requires `sshd -T -C user=<svc>,host=,addr=` (refusing when unavailable or multi-file outside `.ssh/authorized_keys`), executes writes as `svc_user` with pinned parent/file descriptors and descriptor-relative `O_NOFOLLOW\|O_EXCL` backup/temp creation, includes security tests proving both a pre-placed backup symlink and a `$HOME/.ssh` parent swap (plus unexpected owner/mode or inode drift) are refused without writing, verifies old blob absent from every effective file and old-key login fails `auth_failed` (R2/N8), external retirement sets `external_records[id].state="retired"` and emits `retire_notice` without changing or deleting the external secret (R3), `esxi`/`proxmox`/`ipmi` refusal, retire-while-bound refusal. | `qa/fake-appliance/` full rotation E2E + injected verify failure + stale UI binding gate + pre-placed backup symlink and parent-swap refusal security tests; verify old key fails `auth_failed` after step 5. | Live rotation on disposable CORE and SCALE test appliances (`#1798`), confirming old key fails `auth_failed` and UI refresh continues uninterrupted. |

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

1. **PR 1 (#1799): Key library store and API.** Introduces `app/services/key_library.py`, `library.json` (including `bindings`) + `library.lock`, two-tier charset adoption, `/api/admin/keys*` (keeping `/api/admin/ssh-keys*` as deprecated aliases for one minor release without rejecting legacy client path fields yet), `KEY_LIBRARY_STATE_KEY` default backup group (`library.json` only, zero external private keys; covered by `SSH_KEYS_KEY` when both are selected per D1), additive union `SSH_KEYS_KEY` restore with monotonic tombstones, `stale_after_restore`, and `restore_would_rebind_retired_key` (D3), and hard private-key exclusion + `scrub_payload` for debug bundles. Zero UI changes yet.
2. **PR 2 (#1800): Key-id binding and migration.** Extends `ssh.key_id` + `ssh.key_fingerprint` to all library keys, adds `KEY_LIBRARY_BINDINGS_FILE` overlay support in `app/config.py::load_settings`, wires every SSH caller through `KeyLibrary` with stat-keyed caching, changes `SSHConfig.key_path` default to `""` with exact-inode legacy `id_truenas` compatibility, implements the runtime vs install fingerprint policy, and adds `POST /api/admin/keys/migrate-bindings` (writable config, Admin-owned bindings projection, and read-only YAML fallback).
3. **PR 3 (#1801): Admin Keys card and pickers everywhere.** Adds `admin_service/static/admin_keys.js`, Keys card, pickers across System Setup/Bootstrap/ESXi/QuantaStor, collapsed advanced path override, removes `/run/ssh/id_truenas` prefills, turns on server rejection of client-supplied `service_key_path`/`bootstrap_key_path` unless `allow_path_override: true`, and updates `qa/admin-robot.spec.js` and `qa/ui-states.json`.
4. **PR 4 (#1802): Pluggable external stores, secret-store creation, and K8s contract.** Adds `external.json`, kubelet `..data` bounded single-hop reader, `KEY_LIBRARY_MODE` (`local` / `external-only` / `secret-store`), pluggable `KeyStoreBackend` (`app/services/key_secret_store.py`) with `requires_sync_path` / `check_sync_path` (D4) shipping `mounted-dir` (Docker/Compose secrets), `k8s-secret` (native K8s Secrets + ESO sync), and `bitwarden-sm` (`bitwarden-sdk` hashed lock, create-only calls, `retire_notice`), `pending_external` sync UI with force-sync hints, in-place change incident notices, verified `deploy/kubernetes/` manifests (Secret/ESO, exclusive Admin RWO PVC + scheduler export path, Profile 3 RWX/single-pod option, `KEY_LIBRARY_BINDINGS_CONFIGMAP` single-resource Role publishing `key-bindings.json` + read-only `key-metadata.json` (`KEY_LIBRARY_METADATA_FILE`), `securityContext.fsGroup`/`supplementalGroups`), and one plain setup guide per supported external backend.
5. **PR 5 (#1803): Multi-host key push.** Promotes `required_ssh_hosts`, adds `KeyPushService` (key-only and policy-preserving modes, pinned-descriptor `svc_user` remote `authorized_keys` writes on Linux/QuantaStor, `expected_fingerprint` fail-closed, v1 platforms CORE/SCALE/Linux/QuantaStor) and push routes, per-host table with inline trust and single-host retry, and missing-host summaries in `write_capability()`.
6. **PR 6 (#1804): Guided key rotation and retirement.** Adds `KeyRotationService`, resumable 6-step workflow in `library.json` with immutable key IDs, authenticated UI verify + effective-binding endpoint (`POST /internal/ssh/verify-key`: Unix socket in Compose, dedicated internal listener in K8s), step-4 binding switch (writable `config.yaml` or `KEY_LIBRARY_BINDINGS_CONFIGMAP` / `KEY_LIBRARY_BINDINGS_FILE`), unbypassable step-5 verification + confirmation + structured `409` refusal rails, platform-specific old-key removal (CORE/SCALE middleware, Linux/QuantaStor `sshd -T -C` + pinned-descriptor `svc_user` `O_NOFOLLOW|O_EXCL` atomic exact-line replacement + failed old-key login proof), local retirement and user/agent-managed external retirement notices, and fake-appliance + live rotation tests.
7. **Follow-up (post-v1):** Remove deprecated `/api/admin/ssh-keys*` and legacy `service_key_name` aliases in 0.26.0; add post-v1 cloud secret-manager plugins behind `KeyStoreBackend` (each with its own plain setup page); add a paired ESXi install/`auto-backup.sh`/removal slice under the §5 pinned-descriptor `authorized_keys` contract; add a Proxmox SSH slice only if TNJ adds Proxmox SSH collection (§5).

## 10. Open questions

None. All design questions from Revisions 1-3 and Revision 9 are resolved in "Owner decisions (Dec 21–22)" above.
