from __future__ import annotations

import argparse
import atexit
import base64
import functools
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, NamedTuple, Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.atomic_write import write_atomically  # noqa: E402


APP_UID = 10001
APP_GID = 10001
BACKUP_UID = 1000
# The default docker-compose.yml runs enclosure-ui as root ("0:0") since #399;
# the optional overlay changes the UI writer to APP_UID:APP_GID. Keep the base
# expectation separate and bind each cycle to the validated rendered user.
UI_WRITER_UID = 0
UI_WRITER_GID = 0
BACKUP_GID = 1000
AUTH_USERNAME = "operator"
AUTH_PASSWORD = "synthetic-compose-matrix-passphrase"
IMAGE_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
SOURCE_COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
MINIMUM_AVAILABLE_MEMORY_MIB = 3072
MINIMUM_FREE_DISK_GIB = 5
MATRIX_CONTAINER_NAMES = {
    "truenas-jbod-ui",
    "truenas-jbod-history",
    "truenas-jbod-admin",
}
SYNTHETIC_BACKUP_PASSPHRASE = "synthetic-compose-matrix-backup-passphrase"
SCHEDULER_WAIT_SECONDS = 90
COMMAND_TIMEOUT_SECONDS = 300
DIAGNOSTIC_TIMEOUT_SECONDS = 30
CLEANUP_TIMEOUT_SECONDS = 90
MAPPING_WAIT_SECONDS = 30
SUCCESS_MARKER = (
    "compose_runtime_matrix=ok variants=8 ui_alias_cycles=5 "
    "ui_mapping_cycles=5 admin_setup_cycles=1 scheduler_disabled_cycles=1 "
    "scheduler_backup_cycles=1 ui_journal_read_cycles=2"
)


class Variant(NamedTuple):
    name: str
    profiles: tuple[str, ...]
    services: tuple[str, ...]
    ui_enabled: bool
    history_enabled: bool
    admin_enabled: bool
    admin_initial_setup: bool = False
    scheduler_enabled: bool = False
    scheduler_policy_enabled: bool = False
    nonroot: bool = False
    journal_read: bool = False


class Ports(NamedTuple):
    ui: int
    history: int
    admin: int


VARIANTS = (
    Variant("ui-only", (), ("enclosure-ui",), True, False, False, journal_read=True),
    Variant(
        "ui-history",
        ("history",),
        ("enclosure-ui", "enclosure-history"),
        True,
        True,
        False,
    ),
    Variant(
        "admin-only",
        ("admin",),
        ("enclosure-admin",),
        False,
        False,
        True,
        True,
    ),
    Variant(
        "ui-admin",
        ("admin",),
        ("enclosure-ui", "enclosure-admin"),
        True,
        False,
        True,
    ),
    Variant(
        "ui-history-admin",
        ("history", "admin"),
        ("enclosure-ui", "enclosure-history", "enclosure-admin"),
        True,
        True,
        True,
    ),
    Variant(
        "scheduler-disabled",
        ("backup-scheduler",),
        ("enclosure-backup-scheduler",),
        False,
        False,
        False,
        scheduler_enabled=True,
    ),
    Variant(
        "scheduler-enabled",
        ("admin", "backup-scheduler"),
        ("enclosure-admin", "enclosure-backup-scheduler"),
        False,
        False,
        True,
        scheduler_enabled=True,
        scheduler_policy_enabled=True,
    ),
    Variant("ui-nonroot", (), ("enclosure-ui",), True, False, False,
            nonroot=True, journal_read=True),
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the synthetic Docker Compose service-combination matrix."
    )
    parser.add_argument("--compose", type=Path, required=True)
    parser.add_argument("--config-fixture", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--scratch-root", type=Path, required=True)
    parser.add_argument("--ui-port", type=int, required=True)
    parser.add_argument("--history-port", type=int, required=True)
    parser.add_argument("--admin-port", type=int, required=True)
    parser.add_argument("--release-fixture-checks", action="store_true",
                        help="Run the offline restore browser checks and both perf harnesses on the fixture stack.")
    parser.add_argument("--ack", required=True)
    return parser.parse_args()


def validate_runtime_root(runtime_root: Path, scratch_root: Path) -> Path:
    scratch_metadata = scratch_root.stat(follow_symlinks=False)
    if scratch_root.is_symlink() or not stat.S_ISDIR(scratch_metadata.st_mode):
        raise ValueError("Scratch root must be a real directory.")
    if stat.S_IMODE(scratch_metadata.st_mode) & 0o077:
        raise ValueError("Scratch root must be private to its owner.")
    runner = scratch_root.resolve(strict=True)
    candidate = runtime_root.resolve(strict=False)
    if candidate == runner or runner not in candidate.parents:
        raise ValueError("Runtime root must be a strict child of the scratch root.")
    if candidate.parent != runner:
        raise ValueError("Runtime root must be a direct child of the scratch root.")
    if runtime_root.is_symlink():
        raise ValueError("Runtime root must not be a symlink.")
    if candidate.exists():
        metadata = candidate.stat(follow_symlinks=False)
        if not stat.S_ISDIR(metadata.st_mode):
            raise ValueError("Runtime root must be a directory.")
        if next(candidate.iterdir(), None) is not None:
            raise ValueError("Runtime root must be empty.")
    else:
        candidate.mkdir(mode=0o700, parents=False)
    return candidate


def _require_regular_file(path: Path, label: str) -> Path:
    resolved = path.resolve(strict=True)
    metadata = path.stat(follow_symlinks=False)
    if path.is_symlink() or not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"{label} must be a regular non-symlink file.")
    return resolved


def validate_ports(ui: int, history: int, admin: int) -> Ports:
    ports = Ports(ui, history, admin)
    if len(set(ports)) != len(ports):
        raise ValueError("QA ports must be distinct.")
    if any(port < 1024 or port > 65535 for port in ports):
        raise ValueError("QA ports must be unprivileged TCP ports from 1024 through 65535.")
    return ports


def validate_ports_available(ports: Sequence[int]) -> None:
    listeners: list[socket.socket] = []
    try:
        for port in ports:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listeners.append(listener)
            try:
                listener.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(f"QA port {port} is already in use.") from exc
    finally:
        for listener in listeners:
            listener.close()


def validate_available_memory(available_kib: int, *, minimum_mib: int) -> int:
    available_mib = available_kib // 1024
    if available_mib < minimum_mib:
        raise RuntimeError(
            f"Host has {available_mib} MiB available memory; "
            f"the matrix requires at least {minimum_mib} MiB."
        )
    return available_mib


def validate_free_disk(free_bytes: int, *, minimum_gib: int) -> int:
    free_gib = free_bytes // (1024**3)
    if free_gib < minimum_gib:
        raise RuntimeError(
            f"Host has {free_gib} GiB free disk; "
            f"the matrix requires at least {minimum_gib} GiB."
        )
    return free_gib


def _require_linux_docker_host(meminfo: Path = Path("/proc/meminfo")) -> None:
    if not meminfo.exists():
        raise SystemExit(
            "This tool runs on a Linux Docker host. It reads /proc/meminfo and drives Docker "
            "directly, neither of which is available here."
        )


def _read_available_memory_kib() -> int:
    for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1])
    raise RuntimeError("MemAvailable is missing from /proc/meminfo.")


@functools.cache
def _empty_docker_config() -> str:
    # An empty private directory is an empty Docker config. A file such as
    # /dev/null, or a path under an unreadable directory, makes some Docker CLI
    # builds drop the system compose plugin.
    path = tempfile.mkdtemp(prefix="tjui-matrix-docker-config-")
    atexit.register(shutil.rmtree, path, True)
    return path


def _child_environment() -> dict[str, str]:
    # Never inherit Compose interpolation, remote Docker contexts, credentials,
    # or user config. The owned --env-file is the sole interpolation input.
    return {"PATH": os.defpath, "HOME": "/nonexistent", "DOCKER_CONFIG": _empty_docker_config(),
            "DOCKER_HOST": "unix:///var/run/docker.sock"}


def _run(
    command: Sequence[str],
    *,
    capture_output: bool = False,
    check: bool = True,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    if timeout is None:
        timeout = COMMAND_TIMEOUT_SECONDS
    try:
        return subprocess.run(
            list(command),
            check=check,
            env=_child_environment(),
            capture_output=capture_output,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        # Commands and their output can contain local paths or credentials.
        raise RuntimeError(
            f"Matrix command exceeded its {timeout}-second deadline."
        ) from None


def _read_app_owned_json(path: Path) -> dict[str, object]:
    result = _run(
        ["sudo", "-n", "--", "cat", str(path)],
        capture_output=True,
    )
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict):
        raise RuntimeError(f"app-owned JSON file was not an object: {path.name}")
    return payload


def _read_app_owned_text(path: Path) -> str:
    return _run(
        ["sudo", "-n", "--", "cat", str(path)],
        capture_output=True,
    ).stdout


def _read_app_owned_metadata(path: Path) -> tuple[int, int, int, int]:
    output = _run(
        [
            "sudo",
            "-n",
            "--",
            "stat",
            "-c",
            "%u:%g:%f:%s",
            str(path),
        ],
        capture_output=True,
    ).stdout.strip()
    fields = output.split(":")
    if len(fields) != 4:
        raise RuntimeError(f"app-owned file metadata was invalid: {path.name}")
    try:
        return int(fields[0]), int(fields[1]), int(fields[2], 16), int(fields[3])
    except ValueError as exc:
        raise RuntimeError(f"app-owned file metadata was invalid: {path.name}") from exc


def _validate_container_names_available() -> None:
    names = set(
        _run(("docker", "ps", "-a", "--format", "{{.Names}}"), capture_output=True)
        .stdout.splitlines()
    )
    collisions = sorted(names & MATRIX_CONTAINER_NAMES)
    if collisions:
        raise RuntimeError(f"Reserved matrix container names already exist: {', '.join(collisions)}")


def validate_exact_image(image: str, source_commit: str) -> None:
    if not IMAGE_PATTERN.fullmatch(image):
        raise ValueError("Image must be an exact local sha256 image ID.")
    if not SOURCE_COMMIT_PATTERN.fullmatch(source_commit):
        raise ValueError("Source commit must be a full lowercase Git commit ID.")
    result = subprocess.run(
        [
            "docker",
            "image",
            "inspect",
            "--format",
            '{{.Id}}\n{{index .Config.Labels "org.opencontainers.image.revision"}}',
            image,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=30,
        check=False,
        env=_child_environment(),
    )
    if result.returncode != 0:
        raise RuntimeError("Exact matrix image is not present on the local Docker host.")
    fields = result.stdout.splitlines()
    if not fields or fields[0] != image:
        raise RuntimeError("Local matrix image did not resolve to the requested image ID.")
    if len(fields) != 2 or fields[1] != source_commit:
        raise ValueError("Local matrix image source revision did not match the requested commit.")


def _compose_prefix(root: Path, variant: Variant) -> list[str]:
    command = [
        "docker",
        "compose",
        "--project-name",
        f"tjui-matrix-{variant.name}",
        "--project-directory",
        str(root),
        "-f",
        str(root / "compose.yaml"),
    ]
    if variant.nonroot:
        command.extend(("-f", str(root / "nonroot.yaml")))
    command.extend(("--env-file", str(root / ".env")))
    return command


def _write_environment(
    root: Path,
    image: str,
    ports: Ports,
    *,
    variant: Variant | None = None,
) -> None:
    scheduler_policy_enabled = bool(variant and variant.scheduler_policy_enabled)
    config_backups_enabled = scheduler_policy_enabled or bool(variant and variant.journal_read)
    profiles = list(variant.profiles) if variant else []
    if variant and variant.journal_read and "backup-scheduler" not in profiles:
        profiles.append("backup-scheduler")  # validate its rendered model before the one-shot probe
    values = [
        f"COMPOSE_PROFILES={','.join(profiles)}",
        f"JBOD_UI_IMAGE={image}",
        f"APP_UID={APP_UID}",
        f"APP_GID={APP_GID}",
        f"BACKUP_UID={BACKUP_UID}",
        f"BACKUP_GID={BACKUP_GID}",
        f"APP_PORT={ports.ui}",
        "APP_BIND_ADDRESS=127.0.0.1",
        "RELEASE_CHECK_ENABLED=false",
        f"HISTORY_PORT={ports.history}",
        "HISTORY_BIND_ADDRESS=127.0.0.1",
        f"ADMIN_PORT={ports.admin}",
        "ADMIN_BIND_ADDRESS=127.0.0.1",
        "ADMIN_AUTO_STOP_SECONDS=0",
        "READ_UI_AUTH_MODE=basic",
        f"READ_UI_AUTH_USERNAME={AUTH_USERNAME}",
        f"READ_UI_AUTH_PASSWORD={AUTH_PASSWORD}",
        "ADMIN_AUTH_MODE=basic",
        f"ADMIN_AUTH_USERNAME={AUTH_USERNAME}",
        f"ADMIN_AUTH_PASSWORD={AUTH_PASSWORD}",
        f"APP_PUBLIC_ORIGIN=http://127.0.0.1:{ports.ui}",
        f"ADMIN_PUBLIC_ORIGIN=http://127.0.0.1:{ports.admin}",
        "METRICS_ENABLED=true",
        "SCHEDULED_BACKUP_ENABLED=false",
        f"BACKUP_CONFIG_ENABLED={'true' if config_backups_enabled else 'false'}",
        "BACKUP_FULL_ENABLED=false",
        # Replace any backups.targets from the config fixture: the matrix must
        # never ship to, or run retention against, real remote storage.
        "BACKUP_TARGETS_JSON=[]",
    ]
    if scheduler_policy_enabled:
        values.extend(
            (
                "BACKUP_CONFIG_DEBOUNCE_SECONDS=1",
                "BACKUP_CONFIG_MAX_DELAY_SECONDS=2",
                "BACKUP_CONFIG_LOCAL_KEEP=1",
                "BACKUP_ARCHIVE_PASSPHRASE_FILE=/run/backup-secrets/archive-passphrase",
            )
        )
    values.append("")
    environment = "\n".join(values)
    env_path = root / ".env"
    write_atomically(env_path, lambda handle: handle.write(environment), newline="\n", mode=0o600)


# Initial setup starts from a fresh install: no systems and no legacy
# single-system `truenas:` block. The smoke fixture has a legacy host, and the
# demo builder refuses to add a demo until that system is saved (#424).
INITIAL_SETUP_CONFIG = """app:
  release_check_enabled: false
  startup_warm_cache_enabled: false
  startup_warm_smart_enabled: false
"""


def _initial_setup_config(root: Path) -> Path:
    path = root / ".initial-setup-config.yaml"
    path.write_text(INITIAL_SETUP_CONFIG, encoding="utf-8")
    path.chmod(0o600)
    return path


def _prepare_variant_root(
    root: Path,
    *,
    variant: Variant,
    compose_path: Path,
    config_fixture: Path,
    image: str,
    ports: Ports,
) -> None:
    root.mkdir(mode=0o700)
    shutil.copyfile(compose_path, root / "compose.yaml")
    (root / "compose.yaml").chmod(0o600)
    if variant.nonroot:
        overlay = _require_regular_file(compose_path.with_name("docker-compose.nonroot.yml"), "Nonroot overlay")
        shutil.copyfile(overlay, root / "nonroot.yaml")
        (root / "nonroot.yaml").chmod(0o600)
    _write_environment(root, image, ports, variant=variant)
    _run(
        (
            "sudo",
            "install",
            "-d",
            "-m",
            "0770",
            "-o",
            str(APP_UID),
            "-g",
            str(APP_GID),
            str(root / "config"),
            str(root / "config" / "ssh"),
            str(root / "config" / "tls"),
            str(root / "data"),
            str(root / "history"),
            str(root / "history" / "backups"),
            str(root / "history" / "backups" / "long-term"),
            str(root / "logs"),
        )
    )
    _run(
        (
            "sudo",
            "install",
            "-d",
            "-m",
            "0700",
            "-o",
            str(BACKUP_UID),
            "-g",
            str(BACKUP_GID),
            str(root / "backups"),
            str(root / "config" / "backup-secrets"),
        )
    )
    _run(
        (
            "sudo",
            "install",
            "-d",
            "-m",
            "2750",
            "-o",
            str(BACKUP_UID),
            "-g",
            str(APP_GID),
            str(root / "backup-status"),
        )
    )
    _run(
        (
            "sudo",
            "install",
            "-d",
            "-m",
            "2770",
            "-o",
            str(BACKUP_UID),
            "-g",
            str(APP_GID),
            str(root / "backup-journal"),
            str(root / "backup-api"),
        )
    )
    if variant.ui_enabled:
        # The source is an extra process in the owned UI container, not a host
        # listener or a new service. Container teardown owns its cleanup.
        _run(("sudo", "install", "-m", "0640", "-o", str(APP_UID), "-g", str(APP_GID),
              str(ROOT / "tests/fixtures/compose-runtime-source.py"),
              str(root / "config/compose-runtime-source.py")))
        config_fixture = ROOT / "tests/fixtures/compose-runtime-config.yaml"
    _run(
        (
            "sudo",
            "install",
            "-m",
            "0640",
            "-o",
            str(APP_UID),
            "-g",
            str(APP_GID),
            str(_initial_setup_config(root) if variant.admin_initial_setup else config_fixture),
            str(root / "config" / "config.yaml"),
        )
    )
    if variant.scheduler_policy_enabled:
        source = root / ".synthetic-backup-passphrase"
        write_atomically(source, lambda handle: handle.write(SYNTHETIC_BACKUP_PASSPHRASE), mode=0o600)
        try:
            _run(
                (
                    "sudo",
                    "install",
                    "-m",
                    "0600",
                    "-o",
                    str(BACKUP_UID),
                    "-g",
                    str(BACKUP_GID),
                    str(source),
                    str(root / "config" / "backup-secrets" / "archive-passphrase"),
                )
            )
        finally:
            source.unlink(missing_ok=True)
    if variant.nonroot:
        # Only this fresh, absence-checked fixture is migrated. No writer has
        # started, and none may start until the inherited helper completes.
        _run(("sudo", "-n", "--", sys.executable,
              str(Path(__file__).with_name("prepare_nonroot_bind_mounts.py")), str(root),
              "--uid", str(APP_UID), "--gid", str(APP_GID), "--apply"))


def _authorization_header() -> str:
    token = base64.b64encode(f"{AUTH_USERNAME}:{AUTH_PASSWORD}".encode()).decode("ascii")
    return f"Basic {token}"


def _request(
    url: str,
    *,
    method: str = "GET",
    payload: object | None = None,
    authenticated: bool = False,
    origin: str | None = None,
) -> tuple[int, bytes]:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers: dict[str, str] = {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if authenticated:
        headers["Authorization"] = _authorization_header()
    if origin is not None:
        headers["Origin"] = origin
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        with exc:
            return int(exc.code), exc.read(4097)


# Only literal public categories/details are printable. Do not sanitize arbitrary
# server prose by truncation: even a short detail can contain a credential.
PUBLIC_HTTP_ERRORS = {
    "mapping_disk_unverifiable": (
        "The disk in this bay could not be checked right now. Nothing was saved. Reload and try again.",
        "The disk in this bay could not be checked right now. Nothing was cleared. Reload and try again.",
    ),
    "mapping_disk_changed": (
        "The disk in this bay changed. Reload to see it, then save again.",
        "The disk in this bay changed. Reload to see it, then clear again.",
    ),
    "mapping_revision_conflict": ("Mapping scope revision changed before this write.",),
    "mapping_scope_conflict": ("Conflicting mapping rows exist for the same physical slot.",),
    "mapping_import_bays_changed": ("Bays changed since the preview. Preview the import again.",),
    "mapping_import_digest_mismatch": ("Mapping import digest does not match the confirmed preview.",),
    "mapping_read_busy": ("The mappings were being changed while they were read. Try again.",),
    "mapping_durability_indeterminate": (
        "Mapping update was published, but it could not be confirmed that the mapping file "
        "still holds it or that it is durable. Nothing was rolled back. Reload before saving again.",
    ),
    "data_directory_unwritable": ("Could not save: the data folder is not writable by the app. See Troubleshooting.",),
    "storage_directory_unwritable": ("Could not save: the data folder is not writable by the app. See Troubleshooting.",),
    "data_directory_capacity_exhausted": ("Could not save: the data folder has insufficient capacity. See Troubleshooting.",),
    "mapping_writer_lock_unavailable": tuple(
        detail + " The mappings were not changed. See Troubleshooting: saving bay mappings."
        for detail in (
            "Could not save: another bay mapping save is in progress.",
            "Could not save: a file lock could not be taken on the storage holding the mapping file.",
            "Could not save: the mapping lock file could not be opened as a regular file.",
            "Could not save: the mapping lock file cannot be opened for writing.",
        )
    ),
}
PUBLIC_HTTP_DETAILS = {
    "Unable to resolve selected enclosure layout.",
    "Mapping bundle is invalid.",
    "The mapping import preview could not be prepared.",
    "Requested enclosure is not available for this system.",
    "The server is busy. Try again in a moment.",
    "No inventory snapshot is available yet: the first inventory read is still running. Try again in a moment.",
    "The inventory is still refreshing. Try again in a moment.",
    *(change + " The inventory is still refreshing, so reload the page in a moment to see it."
      for change in ("Saved the bay assignment.", "Cleared the bay assignment.", "The bay assignment was already clear.")),
    "Sign-in is not enabled on this server.",
    "Main UI authentication required.",
    "This request came from a different site and was blocked.",
    "Changes are disabled because the sign-in settings could not be read.",
    # These routes are pinned to bay zero in the maintained controller.
    "Slot 0 is not part of this enclosure.",
    "Slot 0 is outside the configured layout.",
}
MATRIX_HTTP_ROUTES = (
    "/", "/livez", "/healthz", "/api/inventory", "/api/history/status",
    "/api/sas-fabric/aliases", "/api/mappings/export", "/api/slots/0/mapping",
    "/api/admin/state", "/api/admin/system-setup/demo", "/api/admin/backups",
    "/api/admin/backups/run",
)


def _http_failure_context(url: str, method: str, body: bytes) -> str:
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        path = ""
    route = path if path in MATRIX_HTTP_ROUTES else "route omitted"
    if re.fullmatch(r"/api/admin/backups/[a-zA-Z0-9_-]{1,128}/verify", path):
        route = "/api/admin/backups/{id}/verify"
    verb = method if method in {"GET", "POST", "DELETE"} else "method omitted"
    context = f"{verb} {route}; body omitted"
    if len(body) > 4096:
        return context
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return context
    if not isinstance(payload, dict):
        return context
    error = payload.get("error")
    detail = payload.get("detail")
    if isinstance(error, str) and error in PUBLIC_HTTP_ERRORS:
        context = f"{verb} {route}; error={error}"
        if isinstance(detail, str) and detail in PUBLIC_HTTP_ERRORS[error]:
            context += f"; detail={detail}"
    elif isinstance(detail, str) and detail in PUBLIC_HTTP_DETAILS:
        context = f"{verb} {route}; detail={detail}"
    return context


class MatrixHTTPStatusError(RuntimeError):
    """An unexpected status with only allowlisted HTTP diagnostic context."""


def _require_status(
    url: str,
    expected: int,
    *,
    method: str = "GET",
    payload: object | None = None,
    authenticated: bool = False,
    origin: str | None = None,
) -> bytes:
    status, body = _request(
        url,
        method=method,
        payload=payload,
        authenticated=authenticated,
        origin=origin,
    )
    if status != expected:
        raise MatrixHTTPStatusError(
            f"Unexpected HTTP status for matrix route: expected {expected}, got {status}. "
            f"{_http_failure_context(url, method, body)}"
        )
    return body


def _json_object(raw: bytes, label: str) -> dict[str, object]:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{label} returned unreadable JSON.") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{label} did not return a JSON object.")
    return payload


def _scheduler_request(
    prefix: Sequence[str],
    method: str,
    path: str,
) -> dict[str, object]:
    script = (
        "import json,sys; "
        "from admin_service.services.backup_scheduler_client import BackupSchedulerClient; "
        "response=BackupSchedulerClient().request(sys.argv[1],sys.argv[2]); "
        "print(json.dumps({'status':response.status,'payload':response.payload},sort_keys=True))"
    )
    result = _run(
        (
            *prefix,
            "exec",
            "-T",
            "enclosure-backup-scheduler",
            "python",
            "-c",
            script,
            method,
            path,
        ),
        capture_output=True,
    )
    try:
        response = json.loads(result.stdout)
    except ValueError as exc:
        raise RuntimeError("Backup scheduler socket returned unreadable JSON.") from exc
    if not isinstance(response, dict):
        raise RuntimeError("Backup scheduler socket returned an invalid response.")
    return response


def _verify_scheduler_socket(prefix: Sequence[str]) -> None:
    response = _scheduler_request(prefix, "GET", "/internal/healthz")
    if response.get("status") != 200 or response.get("payload") != {"status": "ok"}:
        raise RuntimeError("Backup scheduler Unix-socket health check failed.")


def _verify_scheduler_disabled(prefix: Sequence[str]) -> None:
    _verify_scheduler_socket(prefix)
    response = _scheduler_request(prefix, "GET", "/internal/backups")
    library = response.get("payload")
    if response.get("status") != 200 or not isinstance(library, dict):
        raise RuntimeError("Disabled backup scheduler library check failed.")
    classes = library.get("classes")
    if not isinstance(classes, dict):
        raise RuntimeError("Disabled backup scheduler class policy is unavailable.")
    config = classes.get("config")
    full = classes.get("full")
    if (
        not isinstance(config, dict)
        or config.get("enabled") is not False
        or not isinstance(full, dict)
        or full.get("enabled") is not False
        or library.get("running") is not None
        or library.get("artifacts") != []
    ):
        raise RuntimeError("Disabled backup scheduler did not remain idle with both classes off.")


def _restart_scheduler(prefix: Sequence[str]) -> None:
    _run((*prefix, "restart", "enclosure-backup-scheduler"))
    _run(
        (
            *prefix,
            "up",
            "-d",
            "--no-deps",
            "--wait",
            "--wait-timeout",
            "90",
            "enclosure-backup-scheduler",
        )
    )


def _scheduler_admin_library(ports: Ports) -> dict[str, object]:
    return _json_object(
        _require_status(
            f"http://127.0.0.1:{ports.admin}/api/admin/backups",
            200,
            authenticated=True,
        ),
        "Backup scheduler library",
    )


def _completed_config_artifact(library: dict[str, object]) -> dict[str, object] | None:
    classes = library.get("classes")
    if not isinstance(classes, dict):
        raise RuntimeError("Backup scheduler class policy is unavailable.")
    config = classes.get("config")
    full = classes.get("full")
    if (
        not isinstance(config, dict)
        or config.get("enabled") is not True
        or not isinstance(full, dict)
        or full.get("enabled") is not False
    ):
        raise RuntimeError("Backup scheduler enabled-policy state did not match the matrix contract.")
    artifacts = library.get("artifacts")
    if not isinstance(artifacts, list):
        raise RuntimeError("Backup scheduler artifact list is unavailable.")
    if library.get("running") is not None:
        return None
    last_run = config.get("last_run")
    if isinstance(last_run, dict) and last_run.get("ok") is False:
        raise RuntimeError("Backup scheduler config backup failed.")
    if not artifacts:
        return None
    if len(artifacts) != 1 or not isinstance(artifacts[0], dict):
        raise RuntimeError("Backup scheduler created an unexpected artifact set.")
    artifact = artifacts[0]
    if (
        artifact.get("backup_class") != "config"
        or artifact.get("location") != "local"
        or artifact.get("verified") is not True
        or artifact.get("restorable") is not True
        or artifact.get("state") != "ok"
        or not isinstance(artifact.get("size"), int)
        or int(artifact["size"]) <= 0
        or not isinstance(artifact.get("id"), str)
        or not artifact["id"]
    ):
        raise RuntimeError("Backup scheduler config artifact failed readback validation.")
    if not isinstance(last_run, dict) or last_run.get("ok") is not True:
        raise RuntimeError("Backup scheduler success status is unavailable.")
    return artifact


def _verify_scheduler_enabled(ports: Ports, prefix: Sequence[str]) -> None:
    _verify_scheduler_socket(prefix)
    initial = _scheduler_admin_library(ports)
    classes = initial.get("classes")
    if (
        initial.get("available") is not True
        or initial.get("running") is not None
        or initial.get("artifacts") != []
        or not isinstance(classes, dict)
        or not isinstance(classes.get("config"), dict)
        or classes["config"].get("enabled") is not True
        or not isinstance(classes.get("full"), dict)
        or classes["full"].get("enabled") is not False
    ):
        raise RuntimeError("Backup scheduler did not start with the expected enabled policy.")

    base = f"http://127.0.0.1:{ports.admin}"
    started = _json_object(
        _require_status(
            f"{base}/api/admin/backups/run",
            202,
            method="POST",
            payload={"backup_class": "config"},
            authenticated=True,
            origin=base,
        ),
        "Backup scheduler run request",
    )
    if started.get("ok") is not True or started.get("state") != "started":
        raise RuntimeError("Backup scheduler did not accept the config backup request.")

    deadline = time.monotonic() + SCHEDULER_WAIT_SECONDS
    artifact: dict[str, object] | None = None
    while time.monotonic() < deadline:
        artifact = _completed_config_artifact(_scheduler_admin_library(ports))
        if artifact is not None:
            break
        time.sleep(1)
    if artifact is None:
        raise RuntimeError("Backup scheduler config backup did not finish before the deadline.")

    artifact_id = str(artifact["id"])
    verified = _json_object(
        _require_status(
            f"{base}/api/admin/backups/{artifact_id}/verify",
            200,
            method="POST",
            authenticated=True,
            origin=base,
        ),
        "Backup scheduler artifact verification",
    )
    if verified.get("ok") is not True:
        raise RuntimeError("Backup scheduler artifact verification failed.")

    _restart_scheduler(prefix)
    _verify_scheduler_socket(prefix)
    restored = _completed_config_artifact(_scheduler_admin_library(ports))
    if restored is None or restored.get("id") != artifact_id:
        raise RuntimeError("Backup scheduler restart readback did not retain the verified artifact.")


def _start_mapping_source(prefix: Sequence[str]) -> None:
    source = "/app/config/compose-runtime-source.py"
    _run((*prefix, "exec", "-d", "-T", "enclosure-ui", "python", source))
    _run((*prefix, "exec", "-T", "enclosure-ui", "python", source, "--check"))


def _wait_mapping_inventory(ports: Ports) -> None:
    # Health and a DDP handshake do not invalidate a cold failed-source cache.
    url = (f"http://127.0.0.1:{ports.ui}/api/inventory"
           "?system_id=matrix-live&enclosure_id=matrix-shelf&force=true")
    deadline = time.monotonic() + MAPPING_WAIT_SECONDS
    last_http_context = "No HTTP response was received."
    while time.monotonic() < deadline:
        try:
            body = _require_status(url, 200, authenticated=True)
            last_http_context = f"Last HTTP status 200. {_http_failure_context(url, 'GET', body)}"
            snapshot = _json_object(body, "Mapping inventory")
            sources = snapshot.get("sources")
            api = sources.get("api") if isinstance(sources, dict) else None
            slots = snapshot.get("slots")
            slot = next((item for item in slots if isinstance(item, dict) and item.get("slot") == 0), None) if isinstance(slots, list) else None
            if (snapshot.get("selected_system_id") == "matrix-live"
                    and snapshot.get("selected_enclosure_id") == "matrix-shelf"
                    and isinstance(api, dict) and api.get("ok") is True
                    and isinstance(slot, dict) and slot.get("state") == "empty"
                    and slot.get("present") is False and slot.get("identity_state") == "known"
                    and slot.get("presence_known") is not False):
                return
        except MatrixHTTPStatusError as exc:
            last_http_context = str(exc)
        except (RuntimeError, OSError):
            # Preserve the last safe HTTP context, never arbitrary exception prose.
            pass
        time.sleep(0.25)
    raise RuntimeError("Synthetic mapping inventory did not become ready before the deadline: "
                       "expected live API evidence, selected enclosure layout and known-empty bay. "
                       + last_http_context)


def _start_history(prefix: Sequence[str]) -> None:
    _run((*prefix, "up", "-d", "--no-deps", "--wait", "--wait-timeout", "90", "enclosure-history"))


def _restart_ui(prefix: Sequence[str], ports: Ports, *, history_enabled: bool = False) -> None:
    # The producer lives inside the UI container. Quiesce its inventory consumer
    # before killing it, and do not resume history on a failed readiness gate.
    if history_enabled:
        _run((*prefix, "stop", "--timeout", "15", "enclosure-history"))
    _run((*prefix, "restart", "enclosure-ui"))
    _start_mapping_source(prefix)
    _run(
        (
            *prefix,
            "up",
            "-d",
            "--no-deps",
            "--wait",
            "--wait-timeout",
            "90",
            "enclosure-ui",
        )
    )
    _wait_mapping_inventory(ports)
    _verify_ui(ports)
    if history_enabled:
        _start_history(prefix)


def _ui_writer_owner(model: dict[str, object], variant: Variant) -> tuple[int, int]:
    expected = (APP_UID, APP_GID) if variant.nonroot else (UI_WRITER_UID, UI_WRITER_GID)
    services = model.get("services")
    ui = services.get("enclosure-ui") if isinstance(services, dict) else None
    user = ui.get("user") if isinstance(ui, dict) else None
    if not isinstance(user, str) or user != f"{expected[0]}:{expected[1]}":
        raise RuntimeError("Compose UI writer identity contract mismatch.")
    uid, gid = user.split(":")
    return int(uid), int(gid)


def _require_ui_written_file(
    owner_uid: int, owner_gid: int, file_mode: int, kind: str,
    *, expected_owner: tuple[int, int] | None = None,
) -> None:
    expected = expected_owner if expected_owner is not None else (UI_WRITER_UID, UI_WRITER_GID)
    if (owner_uid, owner_gid) != expected or not stat.S_ISREG(file_mode):
        raise RuntimeError(
            f"{kind} persistence ownership failed: owner={owner_uid}:{owner_gid} "
            f"regular={stat.S_ISREG(file_mode)} expected={expected[0]}:{expected[1]}"
        )


def _verify_pencil_cycle(
    root: Path,
    variant: Variant,
    ports: Ports,
    prefix: Sequence[str],
    *, expected_owner: tuple[int, int] | None = None,
) -> None:
    url = f"http://127.0.0.1:{ports.ui}/api/sas-fabric/aliases"
    same_origin = f"http://127.0.0.1:{ports.ui}"
    object_id = f"matrix-{variant.name}"
    save_payload: dict[str, object] = {
        "object_id": object_id,
        "object_kind": "enclosure",
        "label": f"Matrix {variant.name}",
        "scope": "system",
    }
    status, _body = _request(url, method="POST", payload=save_payload, origin=same_origin)
    if status != 401:
        raise RuntimeError("anonymous pencil mutation unexpectedly succeeded")
    status, _body = _request(
        url,
        method="POST",
        payload=save_payload,
        authenticated=True,
        origin="https://cross-origin.invalid",
    )
    if status != 403:
        raise RuntimeError("cross-origin pencil mutation unexpectedly succeeded")
    response = json.loads(
        _require_status(
            url,
            200,
            method="POST",
            payload=save_payload,
            authenticated=True,
            origin=same_origin,
        )
    )
    if response.get("ok") is not True or response.get("alias", {}).get("label") != save_payload["label"]:
        raise RuntimeError("alias persistence response failed")

    alias_path = root / "data" / "sas_fabric_aliases.json"
    aliases = _read_app_owned_json(alias_path).get("sas_fabric_aliases")
    if not isinstance(aliases, dict) or len(aliases) != 1:
        raise RuntimeError("alias persistence readback failed")
    saved_alias = next(iter(aliases.values()))
    if saved_alias.get("object_id") != object_id or saved_alias.get("label") != save_payload["label"]:
        raise RuntimeError("alias persistence readback failed")
    owner_uid, owner_gid, file_mode, _size = _read_app_owned_metadata(alias_path)
    _require_ui_written_file(owner_uid, owner_gid, file_mode, "alias", expected_owner=expected_owner)

    _restart_ui(prefix, ports, history_enabled=variant.history_enabled)
    aliases = _read_app_owned_json(alias_path).get("sas_fabric_aliases")
    if not isinstance(aliases, dict) or len(aliases) != 1:
        raise RuntimeError("alias restart persistence readback failed")
    saved_alias = next(iter(aliases.values()))
    if saved_alias.get("object_id") != object_id or saved_alias.get("label") != save_payload["label"]:
        raise RuntimeError("alias restart persistence readback failed")

    clear_payload = dict(save_payload)
    clear_payload["label"] = None
    response = json.loads(
        _require_status(
            url,
            200,
            method="POST",
            payload=clear_payload,
            authenticated=True,
            origin=same_origin,
        )
    )
    if response.get("ok") is not True or response.get("cleared") is not True:
        raise RuntimeError("alias clear response failed")
    aliases = _read_app_owned_json(alias_path).get("sas_fabric_aliases")
    if aliases != {}:
        raise RuntimeError("alias clear readback failed")


def _verify_unread_mapping(base: str, *, system_id: str = "matrix-unread") -> None:
    query = urllib.parse.urlencode({"system_id": system_id})
    failure = json.loads(_require_status(f"{base}/api/inventory?{query}", 503, authenticated=True))
    if failure.get("error") != "inventory_discovery_unavailable" or failure.get("selected_system_id") != system_id:
        raise RuntimeError("Unread mapping source is unavailable; paired refusal check cannot run.")
    export_url = f"{base}/api/mappings/export?{query}"
    before = json.loads(_require_status(export_url, 200, authenticated=True))
    if before.get("system_id") != system_id or before.get("mappings") != []:
        raise RuntimeError("Unread mapping source does not match the empty fixture.")

    def refuse(revision: str) -> str:
        response = json.loads(_require_status(
            f"{base}/api/slots/0/mapping?{query}", 409, method="POST",
            payload={"expected_revision": revision, "notes": "Unread source must refuse",
                     "clear_identify_after_save": False}, authenticated=True, origin=base,
        ))
        current = response.get("current_revision")
        if (response.get("error") != "mapping_disk_unverifiable" or not isinstance(current, str)
                or not re.fullmatch(r"[0-9a-f]{64}", current)):
            raise RuntimeError("Unread mapping source refusal contract failed.")
        return current

    # Failed live inventory has no bays to take the editor revision from. Fetch it
    # from the specific refusal, then prove even that current revision cannot save.
    current = refuse("0" * 64)
    if refuse(current) != current:
        raise RuntimeError("Unread mapping revision changed during the refusal check.")
    after = json.loads(_require_status(export_url, 200, authenticated=True))
    if before.get("revision") != after.get("revision") or after.get("mappings") != []:
        raise RuntimeError("Unread mapping source refusal changed stored mappings.")


def _verify_mapping_cycle(
    root: Path,
    variant: Variant,
    ports: Ports,
    prefix: Sequence[str],
    *, expected_owner: tuple[int, int] | None = None,
) -> None:
    base = f"http://127.0.0.1:{ports.ui}"
    same_origin = base
    inventory = json.loads(
        _require_status(f"{base}/api/inventory", 200, authenticated=True)
    )
    system_id = inventory.get("selected_system_id")
    enclosure_id = inventory.get("selected_enclosure_id")
    # Mapping scope may omit an enclosure, but successful writes also require
    # live occupancy evidence. The dedicated producer supplies one empty bay.
    if (
        not isinstance(system_id, str)
        or not system_id
        or (enclosure_id is not None and (not isinstance(enclosure_id, str) or not enclosure_id))
    ):
        raise RuntimeError("physical mapping scope is unavailable")
    # Never silently drop the paired refusal when the default scope changes.
    _verify_unread_mapping(base)
    inventory_slots = inventory.get("slots")
    selected_slot = next(
        (
            item
            for item in inventory_slots
            if isinstance(item, dict) and item.get("slot") == 0
        ),
        None,
    ) if isinstance(inventory_slots, list) else None
    save_revision = (
        selected_slot.get("mapping_revision")
        if isinstance(selected_slot, dict)
        else None
    )
    if not isinstance(save_revision, str) or len(save_revision) != 64:
        raise RuntimeError("slot save revision is unavailable")
    scope = [("system_id", system_id)]
    if enclosure_id is not None:
        scope.append(("enclosure_id", enclosure_id))
    scope_query = urllib.parse.urlencode(scope)
    export_url = f"{base}/api/mappings/export?{scope_query}"
    initial = json.loads(_require_status(export_url, 200, authenticated=True))
    initial_revision = initial.get("revision")
    if not isinstance(initial_revision, str) or len(initial_revision) != 64:
        raise RuntimeError("initial mapping revision is unavailable")

    save_url = f"{base}/api/slots/0/mapping?{scope_query}"
    payload = {
        "expected_revision": save_revision,
        "notes": f"Matrix {variant.name}",
        "clear_identify_after_save": False,
    }
    response = json.loads(
        _require_status(
            save_url,
            200,
            method="POST",
            payload=payload,
            authenticated=True,
            origin=same_origin,
        )
    )
    if response.get("ok") is not True or response.get("mapping", {}).get("notes") != payload["notes"]:
        raise RuntimeError("mapping persistence response failed")
    snapshot = response.get("snapshot")
    slots = snapshot.get("slots") if isinstance(snapshot, dict) else None
    saved_slot = next(
        (
            item
            for item in slots
            if isinstance(item, dict) and item.get("slot") == 0
        ),
        None,
    ) if isinstance(slots, list) else None
    clear_revision = (
        saved_slot.get("mapping_clear_revision")
        if isinstance(saved_slot, dict)
        else None
    )
    if not isinstance(clear_revision, str) or len(clear_revision) != 64:
        raise RuntimeError("saved slot clear revision is unavailable")

    mapping_path = root / "data" / "slot_mappings.json"
    mappings = _read_app_owned_json(mapping_path).get("slot_mappings")
    if not isinstance(mappings, dict) or len(mappings) != 1:
        raise RuntimeError("mapping persistence readback failed")
    saved_mapping = next(iter(mappings.values()))
    if saved_mapping.get("slot") != 0 or saved_mapping.get("notes") != payload["notes"]:
        raise RuntimeError("mapping persistence readback failed")
    owner_uid, owner_gid, file_mode, _size = _read_app_owned_metadata(mapping_path)
    _require_ui_written_file(owner_uid, owner_gid, file_mode, "mapping", expected_owner=expected_owner)

    _restart_ui(prefix, ports, history_enabled=variant.history_enabled)
    mappings = _read_app_owned_json(mapping_path).get("slot_mappings")
    if not isinstance(mappings, dict) or len(mappings) != 1:
        raise RuntimeError("mapping restart persistence readback failed")
    saved_mapping = next(iter(mappings.values()))
    if saved_mapping.get("slot") != 0 or saved_mapping.get("notes") != payload["notes"]:
        raise RuntimeError("mapping restart persistence readback failed")

    clear_url = f"{save_url}&{urllib.parse.urlencode({'expected_revision': clear_revision})}"
    response = json.loads(
        _require_status(
            clear_url,
            200,
            method="DELETE",
            authenticated=True,
            origin=same_origin,
        )
    )
    if response.get("ok") is not True:
        raise RuntimeError("mapping clear response failed")
    mappings = _read_app_owned_json(mapping_path).get("slot_mappings")
    if mappings != {}:
        raise RuntimeError("mapping clear readback failed")


# Run only as the scheduler's inherited user/groups. No daemon, journal lock
# acquisition, credential read, backup job, or remote destination is invoked.
UI_JOURNAL_READ_PROBE = """import json, os, stat, sys
from pathlib import Path
owner_uid, app_gid = map(int, sys.argv[1:])
if (os.getuid(), os.getgid()) != (1000, 1000) or app_gid not in os.getgroups():
    raise RuntimeError('scheduler effective identity mismatch')
directory = Path('/app/backup-journal')
metadata = directory.stat(follow_symlinks=False)
if (not stat.S_ISDIR(metadata.st_mode) or (metadata.st_uid, metadata.st_gid) != (1000, app_gid)
        or stat.S_IMODE(metadata.st_mode) != 0o2770):
    raise RuntimeError('journal directory contract mismatch')
path = directory / 'config-changes.jsonl'
fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
with os.fdopen(fd, 'rb') as stream:
    metadata = os.fstat(stream.fileno())
    if (not stat.S_ISREG(metadata.st_mode) or (metadata.st_uid, metadata.st_gid) != (owner_uid, app_gid)
            or stat.S_IMODE(metadata.st_mode) != 0o660):
        raise RuntimeError('UI journal ownership/mode mismatch')
    raw = stream.read(1024 * 1024 + 1)
if not raw or len(raw) > 1024 * 1024 or not raw.endswith(b'\\n'):
    raise RuntimeError('UI journal size/framing mismatch')
actions = {record.get('action') for line in raw.splitlines()
           if isinstance(record := json.loads(line), dict) and record.get('type') == 'change'}
if not {'sas_alias.save', 'sas_alias.clear', 'mapping.save', 'mapping.clear'} <= actions:
    raise RuntimeError('UI journal mutation entries missing')
print('journal_read=ok')
"""


def _verify_ui_journal_read(prefix: Sequence[str], owner: tuple[int, int]) -> None:
    result = _run((*prefix, "run", "--rm", "--no-deps", "--pull", "never", "-T",
                   "--entrypoint", "python", "enclosure-backup-scheduler", "-c",
                   UI_JOURNAL_READ_PROBE, str(owner[0]), str(APP_GID)), capture_output=True)
    if result.stdout.strip() != "journal_read=ok":
        raise RuntimeError("Compose scheduler UI journal read contract mismatch.")


def _verify_ui(ports: Ports) -> None:
    base = f"http://127.0.0.1:{ports.ui}"
    _require_status(f"{base}/livez", 200)
    _require_status(f"{base}/healthz", 200)
    _require_status(base, 200)


def _verify_history(ports: Ports) -> None:
    history = f"http://127.0.0.1:{ports.history}"
    _require_status(f"{history}/livez", 200)
    _require_status(f"{history}/healthz", 200)
    _require_status(
        f"http://127.0.0.1:{ports.ui}/api/history/status",
        200,
        authenticated=True,
    )


def _verify_admin(ports: Ports) -> None:
    base = f"http://127.0.0.1:{ports.admin}"
    _require_status(f"{base}/livez", 200)
    _require_status(f"{base}/healthz", 200)
    _require_status(base, 401)
    _require_status(base, 200, authenticated=True)
    state = json.loads(_require_status(f"{base}/api/admin/state", 200, authenticated=True))
    if not isinstance(state.get("runtime"), dict):
        raise RuntimeError("admin runtime state is unavailable")


def _verify_admin_initial_setup(root: Path, prefix: Sequence[str], ports: Ports) -> None:
    base = f"http://127.0.0.1:{ports.admin}"
    response = json.loads(
        _require_status(
            f"{base}/api/admin/system-setup/demo",
            200,
            method="POST",
            payload={},
            authenticated=True,
            origin=base,
        )
    )
    if response.get("ok") is not True or response.get("system", {}).get("id") != "demo-builder-lab":
        raise RuntimeError("admin-only initial setup response failed")
    config_text = _read_app_owned_text(root / "config" / "config.yaml")
    profile_text = _read_app_owned_text(root / "config" / "profiles.yaml")
    if "demo-builder-lab" not in config_text or "demo-builder-lab-chassis" not in profile_text:
        raise RuntimeError("admin-only initial setup readback failed")

    _run((*prefix, "up", "-d", "--wait", "--wait-timeout", "90", "enclosure-ui"))
    running = set(
        _run((*prefix, "ps", "--services", "--filter", "status=running"), capture_output=True)
        .stdout.splitlines()
    )
    if running != {"enclosure-admin", "enclosure-ui"}:
        raise RuntimeError("admin-only handoff started an unexpected service set")
    _verify_ui(ports)


def _safe_diagnostics(prefix: Sequence[str]) -> None:
    failures = []
    for args in (("ps", "--all"), ("logs", "--no-color", "--timestamps", "--tail", "200")):
        try:
            result = _run((*prefix, *args), check=False, timeout=DIAGNOSTIC_TIMEOUT_SECONDS)
        except RuntimeError as exc:
            failures.append(f"{args[0]}: {exc}")
        except OSError:
            failures.append(f"{args[0]}: could not start command")
        else:
            if result.returncode:
                failures.append(f"{args[0]}: exit {result.returncode}")
    if failures:
        raise RuntimeError("; ".join(failures))


def _assert_compose_resources_removed(project: str) -> None:
    commands = [
        ["docker", "container", "ls", "--all", "--format", "{{.Names}}"],
        ["docker", "container", "ls", "--all", "--filter",
         f"label=com.docker.compose.project={project}", "--format", "{{.ID}}"],
        *(["docker", kind, "ls", "--filter", f"label=com.docker.compose.project={project}",
           "--format", "{{.Name}}"] for kind in ("network", "volume")),
    ]
    for index, command in enumerate(commands):
        result = subprocess.run(command, capture_output=True, text=True, timeout=30,
                                check=False, env=_child_environment())
        if result.returncode != 0:
            raise RuntimeError("Compose matrix cleanup readback is unavailable.")
        names = set(result.stdout.splitlines())
        remaining = names & MATRIX_CONTAINER_NAMES if index == 0 else names
        if remaining:
            raise RuntimeError("Compose matrix cleanup readback found a remaining resource.")


def _compose_project_name(prefix: Sequence[str]) -> str:
    for flag in ("--project-name", "-p"):
        if flag in prefix:
            index = prefix.index(flag)
            if index + 1 < len(prefix):
                return prefix[index + 1]
    raise RuntimeError("Compose matrix project name is unavailable.")


def _cleanup_after_run(step: Callable[[], None], description: str) -> bool:
    """Run a ``finally`` cleanup step without masking the failure that got us here.

    Returns True when the step succeeded. A cleanup failure is raised only when it is
    the first failure; when another exception is already propagating the cleanup
    failure is reported on stderr and suppressed so the original error survives.
    """
    active_exception = sys.exc_info()[0] is not None
    try:
        step()
    except BaseException as cleanup_error:
        if not active_exception:
            raise
        print(
            f"warning: {description} failed and was suppressed so the original "
            f"failure propagates: {cleanup_error!r}",
            file=sys.stderr,
        )
        return False
    return True


def _remove_runtime_root(runtime_root: Path, *, require_empty: bool = False) -> None:
    if require_empty and runtime_root.exists() and next(runtime_root.iterdir(), None) is not None:
        raise RuntimeError(f"Compose matrix recovery configuration retained at {runtime_root}")
    cleanup = _run(("sudo", "rm", "-rf", str(runtime_root)), check=False, timeout=CLEANUP_TIMEOUT_SECONDS)
    if cleanup.returncode != 0 or runtime_root.exists():
        raise RuntimeError("Compose matrix runtime-root cleanup failed.")


def _cleanup_variant(prefix: Sequence[str], root: Path) -> None:
    down_error: BaseException | None = None
    try:
        result = _run((*prefix, "down", "--volumes", "--remove-orphans"),
                      check=False, timeout=CLEANUP_TIMEOUT_SECONDS)
        if result.returncode != 0:
            raise RuntimeError("Compose matrix variant cleanup failed.")
    except BaseException as error:
        down_error = error
    try:
        _assert_compose_resources_removed(_compose_project_name(prefix))
    except BaseException:
        if down_error is not None:
            raise down_error
        raise
    if down_error is not None:
        raise down_error
    _remove_runtime_root(root)


def _verify_rendered_contract(
    prefix: Sequence[str], root: Path, image: str, ports: Ports,
) -> dict[str, object]:
    model = json.loads(_run((*prefix, "config", "--format", "json"), capture_output=True).stdout)
    services = model.get("services")
    if not isinstance(services, dict) or not services:
        raise RuntimeError("Compose rendered contract has no services.")
    port_map = {"enclosure-ui": (ports.ui, 8000), "enclosure-history": (ports.history, 8001),
                "enclosure-admin": (ports.admin, 8002), "enclosure-backup-scheduler": None}
    bind_paths = {"/app/" + name: root / name for name in (
        "config", "data", "logs", "history", "backups", "backup-status", "backup-journal", "backup-api")}
    bind_paths.update({"/run/ssh": root / "config/ssh",
                       "/run/backup-secrets": root / "config/backup-secrets",
                       "/run/writer-fence": root / "writer-fence"})
    project = _compose_project_name(prefix)
    for name, service in services.items():
        if name not in port_map or not isinstance(service, dict) or service.get("image") != image:
            raise RuntimeError("Compose rendered image/service contract mismatch.")
        if any(service.get(key) for key in ("build", "privileged", "devices", "volumes_from",
                                            "network_mode", "pid", "ipc", "env_file", "extends")):
            raise RuntimeError("Compose rendered isolation contract mismatch.")
        if name == "enclosure-backup-scheduler":
            if (service.get("user") != f"{BACKUP_UID}:{BACKUP_GID}"
                    or set(map(str, service.get("group_add") or [])) != {str(APP_GID)}):
                raise RuntimeError("Compose rendered scheduler identity/group contract mismatch.")
        expected_port = port_map[name]
        bindings = service.get("ports", [])
        if expected_port is None:
            valid_ports = bindings == []
        else:
            valid_ports = len(bindings) == 1 and all(
                isinstance(binding, dict) and binding.get("host_ip") == "127.0.0.1"
                and str(binding.get("published")) == str(expected_port[0])
                and binding.get("target") == expected_port[1] and binding.get("protocol", "tcp") == "tcp"
                for binding in bindings
            )
        if not valid_ports:
            raise RuntimeError("Compose rendered loopback binding contract mismatch.")
        for mount in service.get("volumes", []):
            target = mount.get("target")
            source = mount.get("source")
            if mount.get("type") == "bind":
                allowed = bind_paths.get(target)
                if name == "enclosure-admin" and target == "/var/run/docker.sock":
                    allowed = Path("/var/run/docker.sock")
                if allowed is None or source != str(allowed):
                    raise RuntimeError("Compose rendered isolated mount contract mismatch.")
                if allowed != Path("/var/run/docker.sock") and Path(source).resolve() != allowed.absolute():
                    raise RuntimeError("Compose rendered mount contract crosses a symlink.")
            elif mount.get("type") == "volume":
                declaration = model.get("volumes", {}).get(source, {})
                if (name != "enclosure-admin" or target != "/app/host-prep"
                        or source != "host-prep-staging" or declaration.get("external")
                        or declaration.get("driver", "local") != "local"
                        or declaration.get("driver_opts")
                        or declaration.get("name") != f"{project}_host-prep-staging"):
                    raise RuntimeError("Compose rendered isolated volume contract mismatch.")
            else:
                raise RuntimeError("Compose rendered mount type contract mismatch.")
        environment = service.get("environment", {})
        if name in {"enclosure-ui", "enclosure-admin", "enclosure-backup-scheduler"}:
            if environment.get("BACKUP_TARGETS_JSON") != "[]" or environment.get("BACKUP_FULL_ENABLED") != "false":
                raise RuntimeError("Compose rendered backup destination contract mismatch.")
        for key, value in environment.items():
            if value and key != "METRICS_PATH" and key.endswith(("_DIR", "_PATH", "_FILE")):
                if not isinstance(value, str) or not value.startswith(("/app/", "/run/backup-secrets/")) or ".." in Path(value).parts:
                    raise RuntimeError("Compose rendered destination path contract mismatch.")
        auth_prefixes = ("ADMIN", "READ_UI") if name in {"enclosure-ui", "enclosure-admin"} else ()
        for auth in auth_prefixes:
            if any(environment.get(f"{auth}_AUTH_{key}") != value for key, value in (
                ("MODE", "basic"), ("USERNAME", AUTH_USERNAME), ("PASSWORD", AUTH_PASSWORD),
            )):
                raise RuntimeError("Compose rendered authentication contract mismatch.")
    for network in model.get("networks", {}).values():
        if network.get("external") or network.get("driver", "bridge") != "bridge" or network.get("driver_opts"):
            raise RuntimeError("Compose rendered network contract mismatch.")
    return model


def _verify_runtime_contract(
    prefix: Sequence[str], model: dict[str, object], services: Sequence[str], source_commit: str,
) -> None:
    project = _compose_project_name(prefix)
    ids = _run(["docker", "container", "ls", "--all", "--filter",
                f"label=com.docker.compose.project={project}", "--format", "{{.ID}}"],
               capture_output=True).stdout.splitlines()
    if not ids:
        raise RuntimeError("Compose runtime container contract is empty.")
    records = json.loads(_run(["docker", "container", "inspect", *ids], capture_output=True).stdout)
    observed = set()
    for record in records:
        labels = record.get("Config", {}).get("Labels", {}) or {}
        name = labels.get("com.docker.compose.service")
        if (name not in services or name in observed or labels.get("com.docker.compose.project") != project
                or labels.get("org.opencontainers.image.revision") != source_commit
                or record.get("State", {}).get("Running") is not True):
            raise RuntimeError("Compose runtime identity/revision contract mismatch.")
        observed.add(name)
        expected = model["services"][name]
        if record.get("Image") != expected["image"]:
            raise RuntimeError("Compose runtime image contract mismatch.")
        if record.get("Config", {}).get("User") != expected.get("user"):
            raise RuntimeError("Compose runtime user contract mismatch.")
        host = record.get("HostConfig", {})
        if bool(host.get("ReadonlyRootfs")) != bool(expected.get("read_only")):
            raise RuntimeError("Compose runtime read-only contract mismatch.")
        for rendered, runtime in (("cap_drop", "CapDrop"), ("group_add", "GroupAdd")):
            if set(map(str, host.get(runtime) or [])) != set(map(str, expected.get(rendered) or [])):
                raise RuntimeError("Compose runtime hardening/group contract mismatch.")
        if "no-new-privileges:true" in expected.get("security_opt", []):
            if "no-new-privileges:true" not in (host.get("SecurityOpt") or []):
                raise RuntimeError("Compose runtime no-new-privileges contract mismatch.")
        if "/tmp" in expected.get("tmpfs", []) and "/tmp" not in (host.get("Tmpfs") or {}):
            raise RuntimeError("Compose runtime tmpfs contract mismatch.")
        expected_ports = {
            f"{port['target']}/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port["published"])}]
            for port in expected.get("ports", [])
        }
        for bindings in (record.get("HostConfig", {}).get("PortBindings"), record.get("NetworkSettings", {}).get("Ports")):
            # Docker includes exposed but unpublished image ports as null.
            if {key: value for key, value in (bindings or {}).items() if value} != expected_ports:
                raise RuntimeError("Compose runtime loopback binding contract mismatch.")
        if record.get("HostConfig", {}).get("NetworkMode") in {"host", "none"}:
            raise RuntimeError("Compose runtime network contract mismatch.")
        environment = {}
        for entry in record.get("Config", {}).get("Env", []):
            key, separator, value = entry.partition("=")
            if not separator or key in environment:
                raise RuntimeError("Compose runtime environment contract is ambiguous.")
            environment[key] = value
        if any(environment.get(key) != str(value) for key, value in expected.get("environment", {}).items()):
            raise RuntimeError("Compose runtime environment contract mismatch.")
        expected_mounts = {}
        for mount in expected.get("volumes", []):
            source = mount["source"]
            if mount["type"] == "volume":
                source = model["volumes"][source]["name"]
            expected_mounts[mount["target"]] = (mount["type"], source, not mount.get("read_only", False))
        actual_mounts = {}
        for mount in record.get("Mounts", []):
            if mount.get("Type") == "tmpfs" and mount.get("Destination") in expected.get("tmpfs", []):
                continue
            destination = mount.get("Destination")
            if destination in actual_mounts:
                raise RuntimeError("Compose runtime mount contract is ambiguous.")
            actual_mounts[destination] = (mount.get("Type"), mount.get("Name") if mount.get("Type") == "volume" else mount.get("Source"), mount.get("RW"))
        if actual_mounts != expected_mounts:
            raise RuntimeError("Compose runtime isolated mount contract mismatch.")
    if observed != set(services):
        raise RuntimeError("Compose runtime service set contract mismatch.")


def _run_release_fixture_checks(root: Path, ports: Ports) -> None:
    # Reuse the restore drill's exact offline spec selection and private output
    # handling, not its backup, import, live-browser or appliance transports.
    from scripts.run_private_qa_restore import QaRestoreError, _run_browser_and_perf

    with tempfile.TemporaryDirectory(dir=root, prefix="fixture-checks-") as directory:
        try:
            _run_browser_and_perf(ROOT, ports, AUTH_USERNAME, AUTH_PASSWORD, Path(directory),
                                  live_read_only=False, fixture_app_perf=True)
        except QaRestoreError as exc:
            for failed in exc.failed_tests:
                print(f"fixture_browser_failure: {failed}", file=sys.stderr, flush=True)
            raise


def _run_variant(
    runtime_root: Path,
    variant: Variant,
    *,
    compose_path: Path,
    config_fixture: Path,
    image: str,
    ports: Ports,
    source_commit: str,
    release_fixture_checks: bool = False,
) -> None:
    root = runtime_root / variant.name
    prefix = _compose_prefix(root, variant)
    # Refuse an existing project before acquiring any teardown authority.
    _assert_compose_resources_removed(_compose_project_name(prefix))
    _prepare_variant_root(
        root,
        variant=variant,
        compose_path=compose_path,
        config_fixture=config_fixture,
        image=image,
        ports=ports,
    )
    try:
        model = _verify_rendered_contract(prefix, root, image, ports)
        owner = _ui_writer_owner(model, variant) if variant.ui_enabled else None
        if variant.nonroot:
            ui = model["services"]["enclosure-ui"]
            if (ui.get("read_only") is not True or ui.get("cap_drop") != ["ALL"]
                    or "/tmp" not in ui.get("tmpfs", [])
                    or "no-new-privileges:true" not in ui.get("security_opt", [])):
                raise RuntimeError("Compose nonroot hardening contract mismatch.")
        up = [*prefix, "up", "-d", "--wait", "--wait-timeout", "90"]
        if variant.admin_initial_setup:
            up.append("--no-deps")
        # Do not start history's inventory reader before the container-local
        # producer and the application's forced discovery are both ready.
        startup_services = tuple(service for service in variant.services
                                 if not (variant.ui_enabled and service == "enclosure-history"))
        up.extend(startup_services)
        _run(up)
        _verify_runtime_contract(prefix, model, startup_services, source_commit)
        if variant.ui_enabled:
            _start_mapping_source(prefix)
            _wait_mapping_inventory(ports)
            if variant.history_enabled:
                _start_history(prefix)
        running = set(
            _run((*prefix, "ps", "--services", "--filter", "status=running"), capture_output=True)
            .stdout.splitlines()
        )
        if running != set(variant.services):
            raise RuntimeError(f"{variant.name} started an unexpected service set")
        _verify_runtime_contract(prefix, model, variant.services, source_commit)
        if variant.ui_enabled:
            if owner is None:
                raise RuntimeError("Compose UI writer identity contract is missing.")
            _verify_ui(ports)
            _verify_pencil_cycle(root, variant, ports, prefix, expected_owner=owner)
            _verify_mapping_cycle(root, variant, ports, prefix, expected_owner=owner)
            if variant.journal_read:
                _verify_ui_journal_read(prefix, owner)
        if variant.history_enabled:
            _verify_history(ports)
        if variant.admin_enabled:
            _verify_admin(ports)
        if variant.admin_initial_setup:
            _verify_admin_initial_setup(root, prefix, ports)
        if variant.scheduler_enabled:
            if variant.scheduler_policy_enabled:
                _verify_scheduler_enabled(ports, prefix)
            else:
                _verify_scheduler_disabled(prefix)
        final_services = (*variant.services, "enclosure-ui") if variant.admin_initial_setup else variant.services
        _verify_runtime_contract(prefix, model, final_services, source_commit)
        if release_fixture_checks and variant.name == "ui-history-admin":
            _run_release_fixture_checks(root, ports)
            print("release_fixture_checks=ok offline_browser=pass app_perf=pass history_perf=pass", flush=True)
        print(
            json.dumps(
                {
                    "admin_initial_setup": variant.admin_initial_setup,
                    "alias_cycle": variant.ui_enabled,
                    "mapping_cycle": variant.ui_enabled,
                    "nonroot": variant.nonroot,
                    "ui_writer": list(owner) if owner is not None else None,
                    "ui_journal_read": variant.journal_read,
                    "scheduler": variant.scheduler_enabled,
                    "scheduler_backup": variant.scheduler_policy_enabled,
                    "services": list(variant.services),
                    "status": "pass",
                    "variant": variant.name,
                },
                sort_keys=True,
            )
        )
    except BaseException:
        _cleanup_after_run(lambda: _safe_diagnostics(prefix), "compose matrix diagnostics")
        raise
    finally:
        _cleanup_after_run(
            lambda: _cleanup_variant(prefix, root),
            "compose matrix variant cleanup",
        )


def main() -> int:
    args = parse_args()
    _require_linux_docker_host()
    if args.ack != "I_APPROVE_DISPOSABLE_COMPOSE_QA":
        raise RuntimeError("Explicit disposable-QA acknowledgement is required.")
    validate_exact_image(args.image, args.source_commit)
    ports = validate_ports(args.ui_port, args.history_port, args.admin_port)
    validate_ports_available(ports)
    validate_available_memory(
        _read_available_memory_kib(),
        minimum_mib=MINIMUM_AVAILABLE_MEMORY_MIB,
    )
    validate_free_disk(
        shutil.disk_usage(args.scratch_root.resolve(strict=True)).free,
        minimum_gib=MINIMUM_FREE_DISK_GIB,
    )
    _validate_container_names_available()
    compose_path = _require_regular_file(args.compose, "Compose source")
    config_fixture = _require_regular_file(args.config_fixture, "Config fixture")
    runtime_root = validate_runtime_root(args.runtime_root, args.scratch_root)
    try:
        for variant in VARIANTS:
            _run_variant(
                runtime_root,
                variant,
                compose_path=compose_path,
                config_fixture=config_fixture,
                image=args.image,
                ports=ports,
                source_commit=args.source_commit,
                release_fixture_checks=args.release_fixture_checks,
            )
    finally:
        _cleanup_after_run(
            lambda: _remove_runtime_root(runtime_root, require_empty=True),
            "compose matrix runtime-root cleanup",
        )
    print(SUCCESS_MARKER)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
