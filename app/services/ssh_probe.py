from __future__ import annotations

import asyncio
import contextvars
import errno
import functools
import ipaddress
import logging
import os
import re
import shlex
import socket
import stat
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import TracebackType
from threading import local as ThreadLocal
from typing import Any, Literal
from weakref import WeakValueDictionary

import paramiko
from paramiko.common import MSG_CHANNEL_CLOSE, OPEN_FAILED_RESOURCE_SHORTAGE
from paramiko.transport import Transport

from app.config import AppConfig, SSHConfig
from app.log_limiter import RepeatedLogLimiter
from app.services.atomic_write import temporary_path_for
from app.services.bootstrap_grants import normalize_ssh_host
from app.services.core_expander_counters import SMP_MAX_OUTPUT_BYTES_PER_COMMAND, mask_smp_identity, smp_output_key
from app.services.external_ssh_keys import open_platform_key
from app.services.smartctl_status import (
    SMARTCTL_FAILING_MASK,
    SmartctlSudoFailure,
    smartctl_device_path,
    smartctl_exit_failed,
    smartctl_exit_flags,
    smartctl_reports_failing,
    smartctl_sudo_refusal,
)

logger = logging.getLogger(__name__)

# Background refreshes repeat the same commands every few seconds (#1171).
# A failing command logs when first seen and whenever its exit status changes;
# identical repeats are counted and summarized at most this often.
SSH_COMMAND_FAILURE_REPEAT_SECONDS = 900.0
SSH_COMMAND_FAILURE_LOG = RepeatedLogLimiter(repeat_interval_seconds=SSH_COMMAND_FAILURE_REPEAT_SECONDS)
# JSON and text polls can alternate advisory bits for the same device. Share
# their interval even across a clean read, separately from failing-drive warnings.
SMARTCTL_ADVISORY_LOG = RepeatedLogLimiter(repeat_interval_seconds=SSH_COMMAND_FAILURE_REPEAT_SECONDS)
SMARTCTL_STATUS_LOG = RepeatedLogLimiter(repeat_interval_seconds=None)
CHANNEL_LIMIT_LOG = RepeatedLogLimiter(repeat_interval_seconds=None)
SSH_LOG_LIMITERS = (SSH_COMMAND_FAILURE_LOG, SMARTCTL_ADVISORY_LOG, SMARTCTL_STATUS_LOG, CHANNEL_LIMIT_LOG)

_PARAMIKO_CHANNEL_OPEN_FAILED = re.compile(r"^Secsh channel \d+ open FAILED: ")


class _DemoteChannelOpenFailure(logging.Filter):
    """Lower paramiko's per-channel open refusal from ERROR to DEBUG.

    Paramiko logs every refused channel open from its transport thread before
    the caller sees the exception. Every exec here handles that exception: a
    planned session lowers its channel limit and retries (logged once per
    change), and a command that still cannot open a channel logs a warning
    with the server's reason. The per-channel ERROR is therefore duplicate
    noise; it stays available at DEBUG.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno > logging.DEBUG and _PARAMIKO_CHANNEL_OPEN_FAILED.match(str(record.msg)):
            record.levelno = logging.DEBUG
            record.levelname = logging.getLevelName(logging.DEBUG)
            return logging.getLogger(record.name).isEnabledFor(logging.DEBUG)
        return True


def _install_paramiko_channel_filter() -> None:
    transport_logger = logging.getLogger("paramiko.transport")
    if not any(isinstance(existing, _DemoteChannelOpenFailure) for existing in transport_logger.filters):
        transport_logger.addFilter(_DemoteChannelOpenFailure())


_install_paramiko_channel_filter()
# Paramiko includes raw malformed lines and unknown key types in INFO messages.
logging.getLogger("paramiko.hostkeys").addFilter(lambda record: record.levelno > logging.INFO)

# Bound each command's combined stdout/stderr before it can enter synchronous
# parser paths. Four MiB still covers the largest supported SES page.
MAX_SSH_OUTPUT_BYTES = 4 * 1024 * 1024
# OpenSSH can process several new opens before freeing the sessions whose
# CLOSE packets arrived alongside them. Leave room under MaxSessions=10;
# _ChannelGate still backs off on servers with a smaller limit.
MAX_PARALLEL_CHANNELS_PER_CONNECTION = 6
CHANNEL_CLOSE_WAIT_SECONDS = 0.25
# Bounded pauses when a server still counting recently closed sessions refuses
# the only active channel open on this connection.
CHANNEL_CLOSE_RETRY_DELAYS = (0.05, 0.1, 0.15)
# Default channel concurrency for a single read-only planned SSH session
# (inventory probes, SES/SMP discovery, and single-bay SMART enrichment).
# Conservative relative to OpenSSH's default MaxSessions=10; _ChannelGate
# still lowers the limit automatically when a server refuses extra channels.
DEFAULT_PLANNED_PARALLEL_CHANNELS = 4
# FreeBSD's mpr(4) and mps(4) drivers take one MPTIOCTL_PASS_THRU at a time per
# controller and answer EBUSY to the next, and mprutil and mpsutil send every
# read through it. Serialize those reads across sessions to the same target.
_CONTROLLER_PASSTHRU_PROGRAM_RE = re.compile(r"(?<![\w.-])(?:mprutil|mpsutil)(?![\w.-])")
_CONTROLLER_PASSTHRU_LOCKS: WeakValueDictionary[tuple[str, int], threading.Lock] = WeakValueDictionary()
_CONTROLLER_PASSTHRU_LOCKS_GUARD = threading.Lock()
# Admin and the main UI are separate processes, so the lock above cannot keep
# them apart. Repeat only this exact read when the controller was busy.
_CONTROLLER_SHOW_RE = re.compile(r"(?:sudo (?:-n )?)?(?:/[\w./-]+/)?(?:mprutil|mpsutil)(?: -u \d+)? show \w+")
CONTROLLER_BUSY_RETRY_SECONDS = (0.25, 0.75)


def _controller_lock_key(host: str, port: int) -> tuple[str, int]:
    """One key for every spelling of a host: case, URL form, trailing dot, IPv6 zeros."""
    name = SSHConnectionBudget.host_key(host)
    try:
        name = str(ipaddress.ip_address(name))
    except ValueError:
        pass  # A host name.
    return name, port


def _controller_was_busy(result: SSHCommandResult) -> bool:
    return (not result.ok and result.local_failure is None and "device busy" in result.stderr.lower()
            and _CONTROLLER_SHOW_RE.fullmatch(result.command) is not None)

# How long the app keeps a finished connection open for the next SSH call to the
# same host. A refresh makes several SSH calls, and the browser refreshes every
# 30 s by default; outliving that interval lets them all share one login, which
# stays under sshd MaxStartups and IPS "SSH scan" rules (five connections in two
# minutes).
SSH_CONNECTION_IDLE_SECONDS = 90.0
# A connection that keeps being reused is still replaced after this long, so a
# changed host key or credential is checked again by a fresh login within minutes.
SSH_CONNECTION_MAX_AGE_SECONDS = 300.0


class _ChannelGate:
    """Bound the channels open at once on one connection, lowering it on refusal."""

    def __init__(self, limit: int, *, had_close: bool = False) -> None:
        self.limit = max(1, limit)
        self.active = 0
        self._stopped = False
        self.awaits_close = True
        self._had_close = had_close
        self._drain_refusals = 0
        self._pause_until = 0.0
        self._condition = threading.Condition()

    def acquire(self, cancellation: _WorkerCancellation) -> None:
        with self._condition:
            cancellation.check()
            while not self._stopped:
                remaining = self._pause_until - time.monotonic()
                if self.active < self.limit and remaining <= 0:
                    self.active += 1
                    return
                wait = 0.05 if self.active >= self.limit else min(0.05, remaining)
                self._condition.wait(wait)
                cancellation.check()
            raise RuntimeError("SSH channel cleanup was not confirmed; session stopped.")

    def stop(self) -> None:
        with self._condition:
            self._stopped = True
            self._condition.notify_all()

    @property
    def stopped(self) -> bool:
        return self._stopped

    def release(self) -> None:
        with self._condition:
            self.active -= 1
            if not self._stopped:
                self._had_close = True
                self._drain_refusals = 0
            self._condition.notify_all()

    def refused(self) -> bool:
        """Give back a slot whose channel open the server refused.

        Returns True when other channels are open, so the refusal is a
        per-connection session limit: the limit drops to the channels that did
        open and the caller retries once one closes. When this was the only
        channel, pause briefly and retry only if an earlier channel already
        closed on this connection (the server may still be reaping it);
        otherwise return False so a permanent refusal fails without looping.
        """
        with self._condition:
            self.active -= 1
            others = self.active
            if others >= 1:
                self.limit = min(self.limit, others)
                self._condition.notify_all()
                return True
            if self._had_close and self._drain_refusals < len(CHANNEL_CLOSE_RETRY_DELAYS):
                self.limit = 1
                delay = CHANNEL_CLOSE_RETRY_DELAYS[self._drain_refusals]
                self._drain_refusals += 1
                self._pause_until = max(self._pause_until, time.monotonic() + delay)
                self._condition.notify_all()
                return True
            self._condition.notify_all()
            return False

SENSITIVE_OPTION_NAMES = {
    "--api-key",
    "--apikey",
    "--cookie",
    "--oauth2-bearer",
    "--pass",
    "--password",
    "--proxy-user",
    "--secret",
    "--server",
    "--token",
}
AMBIGUOUS_CREDENTIAL_OPTION_NAMES = {"--user", "-b", "-u"}
HTTP_CREDENTIAL_CLIENTS = {"curl", "http", "httpie", "https", "wget"}
SENSITIVE_KEY_NAMES = {
    "api_key",
    "apikey",
    "pass",
    "passwd",
    "password",
    "secret",
    "token",
}
AUTH_SCHEMES = {"basic", "bearer", "digest", "negotiate", "token"}
INLINE_SECRET_RE = re.compile(
    r"(?i)\b(?P<key>api[_-]?key|pass(?:wd|word)?|secret|token)=(?P<value>[^\s'\";]+)"
)
SERVER_SPEC_RE = re.compile(r"(?i)(?P<prefix>--server=)(?P<value>[^\s'\"]+)")
CREDENTIAL_HEADER_RE = re.compile(
    r"(?is)(?P<prefix>\b(?:authorization|proxy-authorization|x-api-key|x-auth-token)\s*:\s*)"
    r"(?:(?P<scheme>basic|bearer|digest|negotiate|token)\s+)?(?P<value>.+)$"
)
COOKIE_HEADER_RE = re.compile(
    r"(?is)(?P<prefix>\b(?:cookie|set-cookie)\s*:\s*)(?P<value>.+)$"
)
HEADER_NAME_ONLY_RE = re.compile(
    r"(?i)(?:^|=)(?P<name>authorization|proxy-authorization|x-api-key|x-auth-token|cookie|set-cookie):$"
)
URL_USERINFO_RE = re.compile(
    r"(?i)(?P<prefix>\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)(?P<value>[^@\s/]+)(?=@)"
)
UNPARSED_SENSITIVE_OPTION_RE = re.compile(
    r"(?i)(?P<prefix>(?:--api-key|--apikey|--cookie|--oauth2-bearer|--pass|--password|"
    r"--proxy-user|--secret|--token)(?:=|\s+)[\"']?)(?P<value>[^\s\"';]+)"
)
UNPARSED_AMBIGUOUS_OPTION_RE = re.compile(
    r"(?i)(?P<prefix>(?:--user|-b|-u)(?:=|\s+)[\"']?)(?P<value>[^\s\"';]+)"
)
_KNOWN_HOSTS_LOCKS: dict[str, threading.Lock] = {}
_KNOWN_HOSTS_LOCKS_GUARD = threading.Lock()


def _known_hosts_lock(path_value: str) -> threading.Lock:
    normalized_path = str(Path(path_value).resolve())
    with _KNOWN_HOSTS_LOCKS_GUARD:
        lock = _KNOWN_HOSTS_LOCKS.get(normalized_path)
        if lock is None:
            lock = threading.Lock()
            _KNOWN_HOSTS_LOCKS[normalized_path] = lock
        return lock


def _redact_credential_header(match: re.Match[str]) -> str:
    scheme = match.group("scheme")
    scheme_prefix = f"{scheme} " if scheme else ""
    return f"{match.group('prefix')}{scheme_prefix}***"


def _redact_embedded_credentials(value: str) -> str:
    value = URL_USERINFO_RE.sub(lambda match: f"{match.group('prefix')}***", value)
    value = COOKIE_HEADER_RE.sub(lambda match: f"{match.group('prefix')}***", value)
    return CREDENTIAL_HEADER_RE.sub(_redact_credential_header, value)


# Fixed failure categories. A local category is set by this process from the
# exception type, its errno, or the code path that refused; an executed
# command's category comes from its exit status and stderr only. Remote text
# never selects a local category and is never copied into one.
SSH_INTERNAL_ERROR_REASON = "internal_error"
SSH_COMMAND_FAILURE_REASON = "ssh_command_failed"
_KEY_FILE_LOAD_FRAMES = frozenset(
    {
        (__name__, "_platform_key_file"),
        ("paramiko.client", "_key_from_filepath"),
        ("paramiko.pkey", "from_private_key_file"),
        ("paramiko.pkey", "_read_private_key_file"),
        ("paramiko.pkey", "from_path"),
    }
)
_UNKNOWN_HOST_KEY_FRAMES = frozenset({("paramiko.client", "missing_host_key")})
_FAILURE_LOG_FRAME_LIMIT = 20
_FRAME_FILE_NAME_RE = re.compile(r"[A-Za-z0-9_.<>-]{1,80}")
_FRAME_FUNCTION_NAME_RE = re.compile(r"[A-Za-z0-9_.<>]{1,80}")
SSH_DISABLED_MESSAGE = "SSH fallback is disabled."
SSH_DESTINATION_REFUSAL_MESSAGE = "SSH target is not an operator-approved destination for this credential authority."
SSH_RESULT_MISSING_MESSAGE = "SSH command result missing."
SSH_INTERNAL_ERROR_SENTENCE = "The read stopped on an internal error in this service; the service log has the details."
# This service's own sentence for a local failure category. It is chosen by
# the category alone; result text never selects or supplies it.
SSH_LOCAL_FAILURE_SENTENCES: dict[str, str] = {
    "destination_not_approved": SSH_DESTINATION_REFUSAL_MESSAGE,
    "result_missing": SSH_RESULT_MISSING_MESSAGE,
    "ssh_disabled": SSH_DISABLED_MESSAGE,
    SSH_INTERNAL_ERROR_REASON: SSH_INTERNAL_ERROR_SENTENCE,
}


@dataclass(frozen=True, slots=True)
class SSHLocalFailure:
    """Why this process produced a failed result without a remote exit status."""

    reason: str
    exception_type: str | None = None
    errno: int | None = None
    retry_after: datetime | None = None
    during_command: bool = False


def _raised_in(exc: BaseException, frames: frozenset[tuple[str, str]]) -> bool:
    traceback_entry = exc.__traceback__
    while traceback_entry is not None:
        frame = traceback_entry.tb_frame
        if (frame.f_globals.get("__name__"), frame.f_code.co_name) in frames:
            return True
        traceback_entry = traceback_entry.tb_next
    return False


_BANNER_READ_FRAMES = frozenset({("paramiko.transport", "_check_banner")})


class _LoginMethodDisabled(paramiko.AuthenticationException):
    pass


def _pin_name(host: str, port: int) -> str:
    return host if port == 22 else f"[{host}]:{port}"


def _pin_matches(alias: str, name: str, spelling: str) -> bool:
    if not alias.startswith("|1|"):
        return alias.isascii() and alias.lower() == name
    # OpenSSH hashes the exact bytes, including brackets and port.
    return any(paramiko.HostKeys.hash_host(candidate, alias) == alias for candidate in {name, spelling})


def _load_endpoint_pins(pins: paramiko.HostKeys, name: str, spelling: str):
    # Keep canonical pins. Separately salted aliases may each supply a
    # different algorithm; as in Paramiko, the first key of each type wins.
    algorithms = set(pins.lookup(name) or ())
    for alias in pins.keys():
        if alias != name and _pin_matches(alias, name, spelling):
            for algorithm, key in pins.lookup(alias).items():
                if algorithm not in algorithms:
                    pins.add(name, algorithm, key)
                    algorithms.add(algorithm)
    return pins.lookup(name)


class TrustGroupReadError(PermissionError):
    """Replacing the trust file would cost its original group read access."""


class HostKeyReview(paramiko.SSHException):
    """A refused handshake, never a source of credentials or remote text."""

    def __init__(self, name: str, key: paramiko.PKey, previous: paramiko.PKey | None = None):
        super().__init__("SSH host key needs verification")
        self.name, self.key, self.previous = name, key, previous

    def fingerprints(self) -> dict[str, str | None]:
        return {"key_type": self.key.get_name(), "fingerprint": self.key.fingerprint,
                "previous_fingerprint": self.previous.fingerprint if self.previous else None}


class _ReviewUnknownKey(paramiko.RejectPolicy):
    def missing_host_key(self, client, hostname, key):
        raise HostKeyReview(hostname, key)


class _NoLoginClient(paramiko.SSHClient):
    def _auth(self, *args, **kwargs):
        # A match means the operator's review is stale. Never try authentication.
        raise paramiko.SSHException("Host key already trusted")


_MAX_TRUST_BYTES = 4 * 1024 * 1024
# os.replace shares rename's dir_fd support but is not itself in supports_dir_fd.
_TRUST_DIR_FD = (os.name == "posix" and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
                 and {os.open, os.rename, os.unlink, os.stat} <= os.supports_dir_fd)
_TRUST_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)


@contextmanager
def _trust_directory(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not _TRUST_DIR_FD:
        yield None, path
        return
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | _TRUST_FLAGS)
    try:
        yield directory, Path(path.name)
    finally:
        os.close(directory)


@contextmanager
def _trust_snapshot(directory, target):
    # Keep the first inode open through commit, so its number cannot be reused.
    if directory is None and target.is_symlink():
        raise ValueError("Invalid trust file")
    try:
        fd = os.open(target, os.O_RDONLY | _TRUST_FLAGS | getattr(os, "O_NONBLOCK", 0), dir_fd=directory)
    except FileNotFoundError:
        yield None, b""
        return
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Invalid trust file")
        with open(fd, "rb", closefd=False) as stream:
            data = stream.read(_MAX_TRUST_BYTES + 1)
        if len(data) > _MAX_TRUST_BYTES:
            raise ValueError("Trust file too large")
        if directory is not None:
            yield info, data
            return
    finally:
        os.close(fd)
    # Windows cannot replace a file with an ordinary open handle.
    yield info, data


def _snapshot_pins(data: bytes, pins: paramiko.HostKeys) -> None:
    # HostKeys.load reopens a pathname. Parse the admitted bytes instead,
    # retaining Paramiko's first match for each alias and key algorithm.
    seen = set()
    for number, line in enumerate(data.decode().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            entry = paramiko.hostkeys.HostKeyEntry.from_line(line, number)
        except paramiko.SSHException:
            continue
        if entry is not None:
            for alias in entry.hostnames:
                pair = (alias, entry.key.get_name())
                if pair not in seen:
                    pins.add(*pair, entry.key)
                    seen.add(pair)


def _set_trust_permissions(fd, staged, existing, directory):
    if existing is None:
        # Compose Admin runs as root even when the UI runs as the app user.
        if os.geteuid() == 0:
            parent = os.fstat(directory) if directory is not None else staged
            uid = int(os.getenv("APP_UID") or parent.st_uid)
            gid = int(os.getenv("APP_GID") or parent.st_gid)
            if uid < 0 or gid < 0:
                raise ValueError("Invalid trust file owner")
            os.fchown(fd, uid, gid)
        os.fchmod(fd, 0o644)
        return
    mode = stat.S_IMODE(existing.st_mode)
    owner = existing.st_uid, existing.st_gid
    if (staged.st_uid, staged.st_gid) != owner:
        try:
            os.fchown(fd, *owner)
        except PermissionError:
            if os.geteuid() == 0 or existing.st_uid != os.geteuid() or staged.st_uid != existing.st_uid:
                raise
            if mode & stat.S_IRGRP and not mode & stat.S_IROTH:
                raise TrustGroupReadError from None
            # Do not transfer the old group's privileges to a different group.
            mode &= 0o707 | ((mode & 0o007) << 3)
    os.fchmod(fd, mode)


def _publish_pins(directory, target, existing, before, updated):
    if len(updated) > _MAX_TRUST_BYTES:
        raise ValueError("Trust file too large")
    stage = temporary_path_for(target)
    create = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _TRUST_FLAGS
    fd = os.open(stage, create, 0o600, dir_fd=directory)
    staged = None
    try:
        try:
            staged = os.fstat(fd)
            stream = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            stream.write(updated)
            stream.flush()
            os.fsync(fd)
            with _trust_snapshot(directory, target) as (current, data):
                if ((existing is None) != (current is None) or data != before
                        or (existing is not None and (
                            not os.path.samestat(existing, current) or existing.st_mode != current.st_mode
                            or existing.st_uid != current.st_uid or existing.st_gid != current.st_gid))):
                    raise ValueError("Trust file changed during verification")
            if os.name == "posix":
                _set_trust_permissions(fd, staged, existing, directory)
        if not os.path.samestat(staged, os.lstat(stage, dir_fd=directory)):
            raise ValueError("Trust staging file changed")
        os.replace(stage, target, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        try:
            if staged is not None and os.path.samestat(staged, os.lstat(stage, dir_fd=directory)):
                os.unlink(stage, dir_fd=directory)
        except OSError:
            pass
        raise
    if directory is not None:
        os.fsync(directory)
    with _trust_snapshot(directory, target) as (saved, data):
        if saved is None or not os.path.samestat(staged, saved) or data != updated:
            raise ValueError("Could not verify saved pin")
        return data


def _updated_pins(text: str, review: HostKeyReview, spelling: str) -> str:
    # Replace this endpoint only. Preserve comments, other aliases and ports.
    retained = []
    found_previous = False
    hashed = any(line.lstrip().startswith("|1|") for line in text.splitlines())
    pin_name = paramiko.HostKeys.hash_host(review.name) if hashed else review.name
    for line in text.splitlines(keepends=True):
        fields = line.split(None, 2)
        if not fields or fields[0].startswith("#"):
            retained.append(line)
            continue
        aliases = fields[0].split(",")
        keep = [alias for alias in aliases if not _pin_matches(alias, review.name, spelling)]
        if len(keep) == len(aliases):
            retained.append(line)
            continue
        if not review.previous or len(fields) != 3:
            raise ValueError("Pin changed")
        if fields[1] == review.previous.get_name() and fields[2].split()[0] == review.previous.get_base64():
            found_previous = True
        if keep:
            retained.append(line.replace(fields[0], ",".join(keep), 1))
    if review.previous and not found_previous:
        raise ValueError("Pin changed")
    prefix = "".join(retained)
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    return prefix + f"{pin_name} {review.key.get_name()} {review.key.get_base64()}\n"


class _BootstrapClient(paramiko.SSHClient):
    # SSHClient.connect checks the host key before calling _auth. Keep this
    # check and the subsequent commands on that same verified transport.
    def _auth(self, username, password, pkey, key_filenames, allow_agent, look_for_keys, passphrase):
        try:
            self.get_transport().auth_none(username)
        except paramiko.BadAuthenticationType as exc:
            methods = exc.allowed_types
        else:
            # An anonymous login cannot verify the submitted credentials.
            raise paramiko.AuthenticationException()
        if key_filenames and "publickey" not in methods:
            if not password:
                raise _LoginMethodDisabled()
            key_filenames = []
        if key_filenames:
            if "password" not in methods:
                passphrase, password = password, None
        elif "password" not in methods:
            if "keyboard-interactive" in methods:
                # Use the existing prompt handler without first offering password auth.
                raise paramiko.BadAuthenticationType("", methods)
            raise _LoginMethodDisabled()
        return super()._auth(username, password, pkey, key_filenames, allow_agent, look_for_keys, passphrase)


def _finish_channel_close(channel: paramiko.Channel, message: paramiko.Message) -> None:
    # Paramiko sets closed on *local* close, and unlinks the channel before
    # sending its reply on peer-first close. Wait for the whole handler.
    paramiko.Channel._handle_close(channel, message)
    if (confirmed := getattr(channel, "close_confirmed", None)) is not None:
        confirmed.set()


class _ProbeTransport(Transport):
    _channel_handler_table = {**Transport._channel_handler_table, MSG_CHANNEL_CLOSE: _finish_channel_close}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._worker = ThreadLocal()
        # Don't let Nagle hold CLOSE replies until the next batch of OPENs.
        if getattr(self.sock, "family", None) in (socket.AF_INET, socket.AF_INET6):
            try:
                self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                logger.debug("SSH TCP_NODELAY unavailable")

    def open_session(self, *args, **kwargs):
        try:
            channel = super().open_session(*args, **kwargs)
        except paramiko.SSHException as exc:
            # Paramiko keeps one reason per connection. Of two opens refused at the same
            # moment, the second gets this text instead: still a refusal to retry (#2134).
            if str(exc) != "Unable to open channel." or not self.is_active():
                raise
            raise paramiko.ChannelException(OPEN_FAILED_RESOURCE_SHORTAGE, str(exc)) from exc
        if hasattr(self._worker, "planned_channel"):
            channel.close_confirmed = threading.Event()
            self._worker.planned_channel = channel
        return channel

    def _log(self, level: int, msg: str | list[str], *args: object) -> None:
        # Transport.run logs the summary and formatted traceback separately,
        # while handling the exception and before waking the connect caller.
        # That caller already logs one warning for this failed probe batch.
        if level == logging.ERROR:
            exc = sys.exc_info()[1]
            if (
                isinstance(exc, paramiko.SSHException)
                and isinstance(exc.__context__, (TimeoutError, EOFError))
                and _raised_in(exc, _BANNER_READ_FRAMES)
            ):
                return
        super()._log(level, msg, *args)


def _socket_error_reason(error_number: int | None) -> str:
    if error_number == errno.ECONNREFUSED:
        return "connection_refused"
    if error_number in (errno.EHOSTUNREACH, errno.ENETUNREACH):
        return "host_unreachable"
    if error_number == errno.ETIMEDOUT:
        return "timeout"
    return "ssh_transport_failed"


def classify_ssh_exception(exc: BaseException) -> SSHLocalFailure:
    """Map a local SSH exception to a fixed category by type, errno and origin frame."""

    if isinstance(exc, _ConnectionDeferred):
        return SSHLocalFailure("connection_budget", retry_after=exc.retry_after)
    type_name = type(exc).__name__
    error_number = exc.errno if isinstance(exc, OSError) and isinstance(exc.errno, int) else None
    expected_type = isinstance(exc, (OSError, EOFError, paramiko.SSHException))
    if isinstance(exc, (OSError, ValueError, paramiko.SSHException)) and _raised_in(exc, _KEY_FILE_LOAD_FRAMES):
        # Raised while this process read the configured private key file.
        if isinstance(exc, OSError):
            reason = "key_file_missing" if error_number in (errno.ENOENT, errno.ENOTDIR) else "key_file_unreadable"
        else:
            reason = "key_file_invalid"
    elif not expected_type:
        reason = SSH_INTERNAL_ERROR_REASON
    elif isinstance(exc, paramiko.BadHostKeyException) or (
        isinstance(exc, paramiko.SSHException) and _raised_in(exc, _UNKNOWN_HOST_KEY_FRAMES)
    ):
        reason = "host_key_rejected"
    elif isinstance(exc, _LoginMethodDisabled):
        reason = "auth_method_disabled"
    elif isinstance(exc, paramiko.AuthenticationException):
        reason = "auth_failed"
    elif isinstance(exc, paramiko.ChannelException):
        reason = "channel_refused"
    elif isinstance(exc, paramiko.ssh_exception.NoValidConnectionsError):
        error_numbers = {
            error.errno for error in exc.errors.values() if isinstance(getattr(error, "errno", None), int)
        }
        error_number = next(iter(error_numbers)) if len(error_numbers) == 1 else None
        reason = _socket_error_reason(error_number)
    elif isinstance(exc, socket.gaierror):
        reason = "dns_failed"
    elif isinstance(exc, TimeoutError):
        reason = "timeout"
    elif isinstance(exc, OSError):
        reason = _socket_error_reason(error_number)
    else:
        reason = "protocol_error"
    return SSHLocalFailure(reason=reason, exception_type=type_name, errno=error_number)


def classify_ssh_command_failure(*, exit_code: int | None, stderr: str = "") -> str:
    """Category of a command that ran remotely: its exit status and stderr only."""

    detail = (stderr or "").lower()
    if exit_code == 127 or "command not found" in detail:
        return "command_not_found"
    if "password is required" in detail:
        return "sudo_password_required"
    if "permission denied" in detail or "not allowed to execute" in detail:
        return "permission_denied"
    if "device busy" in detail:
        return "device_busy"
    return SSH_COMMAND_FAILURE_REASON


def ssh_failure_reason(result: SSHCommandResult) -> str:
    """The fixed category of a failed result: local when this process set one."""

    local_failure = getattr(result, "local_failure", None)
    if isinstance(local_failure, SSHLocalFailure):
        return local_failure.reason
    if smartctl_device_path(result.command) is not None:
        # A disk can report permission errors too. Only the runner classifies sudo.
        return result.smartctl_sudo_failure or classify_ssh_command_failure(exit_code=result.exit_code)
    return classify_ssh_command_failure(exit_code=result.exit_code, stderr=result.stderr)


def ssh_failure_public_summary(result: SSHCommandResult, *, explain_local: bool = False) -> str:
    reason = ssh_failure_reason(result)
    exit_status = result.exit_code if result.exit_code is not None else "unknown"
    sentence = SSH_LOCAL_FAILURE_SENTENCES.get(reason) if explain_local else None
    return f"{reason}; exit {exit_status}" + (f" {sentence}" if sentence else "")


def ssh_exception_result(operation: str, exc: Exception) -> SSHCommandResult:
    """A raised SSH operation has no exit status. Log facts, never exception text."""
    failure = classify_ssh_exception(exc)
    _log_local_failure("SSH %s failed: {detail}", (operation,), failure, exc)
    return SSHCommandResult(command="", ok=False, local_failure=failure)


def _frame_fact(value: object, pattern: re.Pattern[str], placeholder: str) -> str:
    text = value if isinstance(value, str) else ""
    return text if pattern.fullmatch(text) else placeholder


def format_value_safe_frames(tb: TracebackType | None) -> str:
    """The innermost frames as ``base name:line in function``, one per line.

    At most ``_FAILURE_LOG_FRAME_LIMIT`` frames; no directory, no source text,
    no locals. A name outside the short allowed form becomes a placeholder.
    """

    frames = list(traceback.walk_tb(tb))[-_FAILURE_LOG_FRAME_LIMIT:]
    lines: list[str] = []
    for frame, line_number in frames:
        code = frame.f_code
        file_name = _frame_fact(
            code.co_filename.replace("\\", "/").rsplit("/", 1)[-1], _FRAME_FILE_NAME_RE, "<file>"
        )
        function_name = _frame_fact(code.co_name, _FRAME_FUNCTION_NAME_RE, "<function>")
        lines.append(f"  {file_name}:{int(line_number or 0)} in {function_name}")
    return "\n".join(lines)


def _log_local_failure(template: str, args: tuple[object, ...], failure: SSHLocalFailure, exc: BaseException) -> None:
    """Log a local SSH failure with value-safe facts, never the exception message."""

    if isinstance(exc, _ConnectionDeferred):
        logger.info("SSH connect deferred: reason=connection_budget retry_after=%s", exc.retry_after.isoformat())
        return
    if failure.reason == SSH_INTERNAL_ERROR_REASON:
        logger.error(
            template.replace("{detail}", "reason=%s type=%s") + "\nStack (exception message omitted):\n%s",
            *args,
            failure.reason,
            failure.exception_type,
            format_value_safe_frames(exc.__traceback__),
        )
        return
    logger.warning(
        template.replace("{detail}", "reason=%s type=%s errno=%s"),
        *args,
        failure.reason,
        failure.exception_type,
        "-" if failure.errno is None else failure.errno,
    )


def _uses_http_credential_options(tokens: list[str]) -> bool:
    return any(token.rsplit("/", 1)[-1].lower() in HTTP_CREDENTIAL_CLIENTS for token in tokens)


def _ambiguous_option_value_is_sensitive(value: str, *, http_client: bool) -> bool:
    return http_client or ":" in value


def redact_ssh_command(command: str) -> str:
    """Mask inline credentials while leaving command shape useful for logs.

    Expander SAS addresses in the CORE counter-read marker are shortened too.
    """

    command = mask_smp_identity(command)
    try:
        tokens = shlex.split(command)
    except ValueError:
        return _redact_unparsed_command(command)

    redacted: list[str] = []
    redact_next_option: str | None = None
    redact_next_header: str | None = None
    http_client = _uses_http_credential_options(tokens)
    for raw_token in tokens:
        token = _redact_embedded_credentials(raw_token)
        lowered_token = token.lower()
        if redact_next_option:
            if redact_next_option == "--server":
                redacted.append(_redact_server_spec(token))
            elif redact_next_option in AMBIGUOUS_CREDENTIAL_OPTION_NAMES and not _ambiguous_option_value_is_sensitive(
                token, http_client=http_client
            ):
                redacted.append(token)
            else:
                redacted.append("***")
            redact_next_option = None
            continue
        if redact_next_header == "auth-value":
            redacted.append("***")
            redact_next_header = None
            continue
        if redact_next_header:
            if redact_next_header == "auth" and lowered_token in AUTH_SCHEMES:
                redacted.append(token)
                redact_next_header = "auth-value"
            else:
                redacted.append("***")
                redact_next_header = None
            continue

        option_name, separator, option_value = token.partition("=")
        lowered_name = option_name.lower()
        if lowered_name == "--server" and not separator:
            redacted.append(token)
            redact_next_option = lowered_name
            continue
        if lowered_name == "--server" and separator:
            redacted.append(f"{option_name}={_redact_server_spec(option_value)}")
            continue
        if lowered_name in SENSITIVE_OPTION_NAMES and separator:
            redacted.append(f"{option_name}=***")
            continue
        if lowered_name in SENSITIVE_OPTION_NAMES:
            redacted.append(token)
            redact_next_option = lowered_name
            continue
        if lowered_name in AMBIGUOUS_CREDENTIAL_OPTION_NAMES and separator:
            redacted.append(
                f"{option_name}=***"
                if _ambiguous_option_value_is_sensitive(option_value, http_client=http_client)
                else token
            )
            continue
        if lowered_name in AMBIGUOUS_CREDENTIAL_OPTION_NAMES:
            redacted.append(token)
            redact_next_option = lowered_name
            continue

        header_name = HEADER_NAME_ONLY_RE.search(token)
        if header_name:
            redacted.append(token)
            redact_next_header = "cookie" if "cookie" in header_name.group("name").lower() else "auth"
            continue

        key, key_separator, value = token.partition("=")
        if key_separator and key.lower().replace("-", "_") in SENSITIVE_KEY_NAMES:
            redacted.append(f"{key}=***")
        else:
            redacted.append(token)

    return shlex.join(redacted)


def _redact_server_spec(value: str) -> str:
    parts = value.split(",", 2)
    if len(parts) >= 3:
        return f"{parts[0]},{parts[1]},***"
    return "***"


def _redact_unparsed_command(command: str) -> str:
    redacted = _redact_embedded_credentials(command)
    redacted = SERVER_SPEC_RE.sub(
        lambda match: f"{match.group('prefix')}{_redact_server_spec(match.group('value'))}",
        redacted,
    )
    redacted = UNPARSED_SENSITIVE_OPTION_RE.sub(lambda match: f"{match.group('prefix')}***", redacted)
    redacted = INLINE_SECRET_RE.sub(lambda match: f"{match.group('key')}=***", redacted)
    http_client = bool(
        re.search(
            r"(?i)(?:^|\s)(?:[^\s/]+/)*(?:curl|http|httpie|https|wget)(?=\s|$)",
            command,
        )
    )

    def redact_ambiguous(match: re.Match[str]) -> str:
        if _ambiguous_option_value_is_sensitive(match.group("value"), http_client=http_client):
            return f"{match.group('prefix')}***"
        return match.group(0)

    return UNPARSED_AMBIGUOUS_OPTION_RE.sub(redact_ambiguous, redacted)


class AutoPinHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """Trust on first use, then persist the observed host key."""

    def __init__(self, known_hosts_path: str, spelling: str | None = None) -> None:
        self.known_hosts_path = known_hosts_path
        self.spelling = spelling

    def missing_host_key(
        self,
        client: paramiko.SSHClient,
        hostname: str,
        key: paramiko.PKey,
    ) -> None:
        with _known_hosts_lock(self.known_hosts_path):
            # Each concurrent client loaded the file before connecting. Reload
            # inside the path lock so saving this new key cannot overwrite a key
            # pinned by another host session in the meantime.
            client.load_host_keys(self.known_hosts_path)
            host_keys = client.get_host_keys()
            # #737: a competing first use may have pinned this host since the
            # handshake started. Never replace or add beside that pin; the same
            # key needs no write, and any other key is a host key mismatch.
            spelling = self.spelling or hostname
            hostname = hostname.lower()
            pinned = _load_endpoint_pins(host_keys, hostname, spelling)
            if pinned:
                if pinned.get(key.get_name()) == key:
                    return
                expected = pinned.get(key.get_name()) or next(iter(pinned.values()))
                raise paramiko.BadHostKeyException(hostname, key, expected)
            hashed = any(alias.startswith("|1|") for alias in host_keys.keys())
            host_keys.add(paramiko.HostKeys.hash_host(hostname) if hashed else hostname, key.get_name(), key)
            client.save_host_keys(self.known_hosts_path)
        logger.info(
            "Pinned new SSH host key for %s (%s) in %s",
            hostname,
            key.get_name(),
            self.known_hosts_path,
        )


@dataclass(slots=True)
class SSHCommandResult:
    command: str
    ok: bool
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    # Set only by local code: the result did not come from a remote exit.
    local_failure: SSHLocalFailure | None = None
    # A refusal from the remote sudo process, with a real remote exit status.
    smartctl_sudo_failure: SmartctlSudoFailure | None = None


CommandPlanner = Callable[[list[SSHCommandResult]], Iterable[str]]


def _exit_counts(results: Iterable[SSHCommandResult]) -> tuple[int, int]:
    """A nonzero remote exit (including SMART data) is not a transport failure."""
    remote_nonzero = no_remote_exit = 0
    for result in results:
        if result.local_failure is not None or result.exit_code is None or result.exit_code < 0:
            no_remote_exit += 1
        elif result.exit_code != 0:
            remote_nonzero += 1
    return remote_nonzero, no_remote_exit


class _WorkerCancellation:
    """One invocation owns its clients until all synchronous workers stop."""

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self._lock = threading.Lock()
        self._clients: set[paramiko.SSHClient] = set()

    def check(self) -> None:
        if self.cancelled.is_set():
            raise asyncio.CancelledError()

    def register(self, client: paramiko.SSHClient) -> None:
        with self._lock:
            cancelled = self.cancelled.is_set()
            if not cancelled:
                self._clients.add(client)
        if cancelled:
            client.close()
            self.check()

    def discard(self, client: paramiko.SSHClient) -> None:
        with self._lock:
            self._clients.discard(client)

    def interrupt(self) -> None:
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client.close()
            except Exception:
                # The owning worker still runs its finally and must be drained.
                logger.warning("SSH cancellation transport close failed", exc_info=False)


class _CommandDeadline:
    """Interrupt even Paramiko's exec acknowledgement and input-send waits."""

    def __init__(self, client: paramiko.SSHClient, seconds: float) -> None:
        self.until = time.monotonic() + seconds
        self.expired = threading.Event()
        self._lock = threading.Lock()
        # SSHClient.close() detaches the transport; later commands in the same
        # batch need the inactive transport to report a connection failure.
        self._target: paramiko.Transport | paramiko.Channel | None = client.get_transport()
        self._timer = threading.Timer(max(0, seconds), self._expire)
        self._timer.start()

    def _expire(self) -> None:
        with self._lock:
            self.expired.set()
            target = self._target
        try:
            if target is not None:
                target.close()
        except Exception:
            logger.warning("SSH deadline close failed", exc_info=False)

    def channel(self, channel: paramiko.Channel) -> None:
        with self._lock:
            self._target = channel
        self.check()

    def check(self) -> None:
        if self.expired.is_set() or time.monotonic() >= self.until:
            raise TimeoutError("SSH command timed out.")

    def close(self) -> None:
        self._timer.cancel()
        self._timer.join()


@contextmanager
def ssh_deadline(client: paramiko.SSHClient, seconds: float):
    """Close the connection when the work inside takes longer. It then raises TimeoutError."""
    deadline = _CommandDeadline(client, seconds)
    try:
        yield
    except Exception:
        deadline.check()
        raise
    finally:
        deadline.close()


class _ConnectionDeferred(Exception):
    def __init__(self, retry_seconds: float) -> None:
        super().__init__("SSH connection budget exhausted; retry later.")
        self.retry_after = datetime.now(timezone.utc) + timedelta(seconds=retry_seconds)


SSHWork = Literal["optional", "refresh", "locate"]
# _run_owned copies the caller's context into the worker. No priority state
# lives on the shared probe while a locate and a refresh run concurrently.
_work: contextvars.ContextVar[SSHWork] = contextvars.ContextVar("ssh_work", default="optional")


@contextmanager
def ssh_work(kind: SSHWork):
    token = _work.set(kind)
    try:
        yield
    finally:
        _work.reset(token)


class SSHConnectionBudget:
    """One rolling history per inventory registry, including its replacement generations."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._starts: dict[str, deque[tuple[float, SSHWork]]] = {}
        # Only the inventory event loop touches the read locks and pauses.
        # Never share a logged-in client or command results across systems.
        self._reads: WeakValueDictionary[tuple[str, int], asyncio.Lock] = WeakValueDictionary()
        self.optional_until: dict[tuple[str, int], datetime] = {}
        self.refresh_pauses: dict[tuple[str, int], tuple[int, datetime]] = {}

    @staticmethod
    def host_key(host: str) -> str:
        return (normalize_ssh_host(host) or host.strip().lower()).rstrip(".")

    def read_lock(self, host: str, port: int) -> asyncio.Lock:
        return self._reads.setdefault((self.host_key(host), port), asyncio.Lock())

    def pause(self, endpoint: tuple[str, int], now: datetime, optional_seconds: int) -> int:
        # Keep failure history between scheduled attempts, not indefinitely
        # after an endpoint disappears from the configuration.
        for old in [key for key, deadline in self.optional_until.items() if deadline <= now]:
            del self.optional_until[old]
        for old in [key for key, (_, deadline) in self.refresh_pauses.items() if deadline + timedelta(hours=1) <= now]:
            del self.refresh_pauses[old]
        self.optional_until[endpoint] = now + timedelta(seconds=optional_seconds)
        previous, _ = self.refresh_pauses.get(endpoint, (0, now))
        seconds = {0: 60, 60: 120}.get(previous, 300)
        self.refresh_pauses[endpoint] = (seconds, now + timedelta(seconds=seconds))
        return seconds

    def reserve(self, host: str, limit: int) -> None:
        key = self.host_key(host)
        with self._lock:
            now = time.monotonic()
            # Forget removed hosts, but never evict a still-charged attempt.
            expired = [name for name, starts in self._starts.items() if starts[-1][0] <= now - 120]
            for name in expired:
                del self._starts[name]
            starts = self._starts.setdefault(key, deque())
            while starts and starts[0][0] <= now - 120:
                starts.popleft()
            # Leave a slot for each priority not yet represented in the
            # rolling window. Count backwards to find the first expiry that
            # makes room, including when a reload lowered the limit.
            kind = _work.get()
            missing = {"refresh", "locate"} - {kind}
            for count, (started, role) in enumerate(reversed(starts), start=2):
                missing.discard(role)
                if count + len(missing) > limit:
                    raise _ConnectionDeferred(started + 120 - now)
            starts.append((now, kind))
            used = len(starts)
        logger.debug("SSH connect admitted: work=%s used=%d limit=%d window_seconds=120", kind, used, limit)


def ssh_connect_options(app: AppConfig) -> dict[str, Any]:
    """The operator's connection limits as ``SSHProbe`` arguments."""
    return {
        "connect_limit": app.ssh_connect_limit_per_120s,
        "syn_retries": app.ssh_syn_retries,
        "connect_wait": app.ssh_connect_wait_seconds,
    }


class SSHProbe:
    def __init__(
        self, config: SSHConfig, *, idle_seconds: float = 0.0,
        budget: SSHConnectionBudget | None = None, connect_limit: int = 4, syn_retries: int = 2,
        connect_wait: float | None = None,
    ) -> None:
        """``idle_seconds`` > 0 keeps one finished connection for the next call.

        Only one caller uses a connection at a time: a call that finds the spare
        connection in use opens its own, as before. A connection is kept only
        when its call finished cleanly, its transport is still up and it is
        younger than ``SSH_CONNECTION_MAX_AGE_SECONDS``; it is closed once it has
        sat unused for ``idle_seconds``.
        """
        self.config = config
        self.idle_seconds = idle_seconds
        self.budget = budget
        self.connect_limit = connect_limit
        self.syn_retries = syn_retries
        self.connect_wait = connect_wait
        self._idle: tuple[paramiko.SSHClient, threading.Timer] | None = None
        self._idle_lock = threading.Lock()
        self._opened_at: dict[int, float] = {}

    def _take_idle_client(self) -> paramiko.SSHClient | None:
        with self._idle_lock:
            idle, self._idle = self._idle, None
        if idle is None:
            return None
        client, timer = idle
        timer.cancel()
        if self._reusable(client):
            return client
        self._close(client)
        return None

    def _reusable(self, client: paramiko.SSHClient) -> bool:
        """Still connected and young enough; checked both when kept and when handed out."""
        transport = client.get_transport()
        age = time.monotonic() - self._opened_at.get(id(client), float("-inf"))
        return transport is not None and transport.is_active() and age < SSH_CONNECTION_MAX_AGE_SECONDS

    def _keep_idle(self, client: paramiko.SSHClient, cancellation: _WorkerCancellation) -> bool:
        if self.idle_seconds <= 0 or cancellation.cancelled.is_set() or not self._reusable(client):
            return False
        timer = threading.Timer(self.idle_seconds, self._expire_idle, args=(client,))
        timer.daemon = True
        with self._idle_lock:
            if self._idle is not None:
                return False
            self._idle = (client, timer)
            timer.start()
        return True

    def _close(self, client: paramiko.SSHClient) -> None:
        self._opened_at.pop(id(client), None)
        client.close()

    def _expire_idle(self, client: paramiko.SSHClient) -> None:
        with self._idle_lock:
            if self._idle is None or self._idle[0] is not client:
                return
            self._idle = None
        self._close(client)

    def close_idle(self) -> None:
        """Close the kept connection now, if there is one."""
        client = self._take_idle_client()
        if client is not None:
            self._close(client)

    def _lease_client(self, cancellation: _WorkerCancellation) -> tuple[paramiko.SSHClient, bool]:
        """Return the kept connection, or a new one, and whether it was reused."""
        cancellation.check()
        client = self._take_idle_client()
        if client is not None:
            try:
                cancellation.register(client)
            except BaseException:
                self._close(client)
                raise
            return client, True
        client = self._client(_cancel=cancellation)
        if self.idle_seconds > 0:
            self._opened_at[id(client)] = time.monotonic()
        return client, False

    def _return_client(self, client: paramiko.SSHClient, cancellation: _WorkerCancellation, *, reusable: bool) -> None:
        cancellation.discard(client)
        if not (reusable and self._keep_idle(client, cancellation)):
            self._close(client)

    def open_client(self) -> paramiko.SSHClient:
        if not self.config.enabled:
            raise ValueError("SSH fallback is disabled.")
        return self._client()

    def run_on_client(self, client: paramiko.SSHClient, command: str, timeout_seconds: float) -> SSHCommandResult:
        """One command on a connection the caller owns, bounded in elapsed time and output size.

        A result with ``local_failure`` means the command's own result was never read.
        """
        return self._run_single_command(client, command, timeout_seconds=timeout_seconds)

    async def run_commands(
        self,
        commands: Iterable[str] | None = None,
        *,
        stdin_data: str | None = None,
    ) -> list[SSHCommandResult]:
        if not self.config.enabled:
            if commands is None:
                return []
            return [
                self._failure_result(command, SSH_DISABLED_MESSAGE, SSHLocalFailure("ssh_disabled"))
                for command in commands
            ]
        command_list = self._command_list(commands)
        if not command_list:
            return []
        return await self._run_owned(self._run_commands_sync, command_list, stdin_data)

    async def run_planned_commands(
        self,
        planner: CommandPlanner,
        *,
        initial_commands: Iterable[str] | None = None,
        max_parallel_channels: int | None = None,
    ) -> list[SSHCommandResult]:
        if not self.config.enabled:
            return []
        return await self._run_owned(
            self._run_planned_commands_sync,
            planner,
            initial_commands,
            max_parallel_channels=max_parallel_channels,
        )

    async def run_planned_command_groups(
        self,
        groups: list[tuple[CommandPlanner, list[str]]],
        *,
        max_parallel_channels: int = MAX_PARALLEL_CHANNELS_PER_CONNECTION,
    ) -> list[list[SSHCommandResult]]:
        """Run several independent command plans over one connection.

        Each group behaves exactly like :meth:`run_planned_commands` would on its
        own, but all groups share one handshake and host-key check, and up to
        ``max_parallel_channels`` of them run their commands at the same time on
        separate channels. Results come back in group order.
        """
        if not self.config.enabled:
            return [[] for _ in groups]
        return await self._run_owned(self._run_planned_command_groups_sync, groups, max_parallel_channels)

    async def _run_owned(self, function, *args, **kwargs):
        cancellation = _WorkerCancellation()
        context = contextvars.copy_context()
        loop = asyncio.get_running_loop()
        # An executor Future, not a Task: asyncio.run shutdown cancels Tasks,
        # including a to_thread Task, before the underlying thread has stopped.
        worker = loop.run_in_executor(
            None, context.run, functools.partial(function, *args, _cancel=cancellation, **kwargs),
        )
        interrupted = None
        interrupt_executor = None
        cancelled = None
        pending = {worker}
        while pending:
            try:
                _done, pending = await asyncio.wait(pending)
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
                    cancellation.cancelled.set()
                    # The default executor may be full of blocked SSH calls.
                    # Its cleanup cannot queue behind those same calls.
                    interrupt_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ssh-interrupt")
                    interrupted = loop.run_in_executor(interrupt_executor, cancellation.interrupt)
                    pending.add(interrupted)
                # Each wait removes its callbacks on cancellation. Never cancel
                # the worker or leave shield callbacks with unobserved errors.
        if interrupt_executor is not None:
            interrupt_executor.shutdown(wait=True)
        if cancelled is not None:
            for future in (worker, interrupted):
                if future is not None and not future.cancelled():
                    future.exception()
            raise cancelled
        return worker.result()

    @contextmanager
    def _owned_client(self, cancellation: _WorkerCancellation):
        client, reused = self._lease_client(cancellation)
        reusable = False
        try:
            cancellation.register(client)
            cancellation.check()
            yield client, reused
            reusable = True
        finally:
            self._return_client(client, cancellation, reusable=reusable)

    def open_session(self, *, locate: bool = False) -> SSHSession:
        """Locate sessions borrow the spare; long disk-sync sessions stay separate."""
        return SSHSession(self, locate=locate)

    async def run_command(
        self,
        command: str,
        *,
        timeout_seconds: float | None = None,
    ) -> SSHCommandResult:
        if not self.config.enabled:
            return SSHCommandResult(
                command=command,
                ok=False,
                stderr=SSH_DISABLED_MESSAGE,
                exit_code=1,
                local_failure=SSHLocalFailure("ssh_disabled"),
            )
        return await self._run_owned(
            self._run_command_sync,
            command,
            timeout_seconds=timeout_seconds,
        )

    def run_command_sync(
        self,
        command: str,
        *,
        stdin_data: str | None = None,
        timeout_seconds: float | None = None,
    ) -> SSHCommandResult:
        if not self.config.enabled:
            return SSHCommandResult(
                command=command,
                ok=False,
                stderr=SSH_DISABLED_MESSAGE,
                exit_code=1,
                local_failure=SSHLocalFailure("ssh_disabled"),
            )
        return self._run_command_sync(command, stdin_data=stdin_data, timeout_seconds=timeout_seconds)

    def _run_exclusive(
        self,
        command: str,
        cancellation: _WorkerCancellation | None,
        run: Callable[[float | None], SSHCommandResult],
        timeout_seconds: float | None = None,
    ) -> SSHCommandResult:
        """Run a command; let controller reads on one target run one at a time.

        The target lock is taken before any channel slot and held through
        channel close. ``timeout_seconds`` covers the wait for the lock too;
        ``run`` gets what is left of it.
        """
        if _CONTROLLER_PASSTHRU_PROGRAM_RE.search(command) is None:
            return run(timeout_seconds)
        cancellation = cancellation or _WorkerCancellation()
        cancellation.check()
        until = float("inf") if timeout_seconds is None else time.monotonic() + timeout_seconds

        def remaining() -> float | None:
            return None if timeout_seconds is None else max(0.0, until - time.monotonic())

        key = _controller_lock_key(self.config.host, self.config.port)
        with _CONTROLLER_PASSTHRU_LOCKS_GUARD:
            lock = _CONTROLLER_PASSTHRU_LOCKS.setdefault(key, threading.Lock())
        while not lock.acquire(timeout=min(0.05, max(0.0, until - time.monotonic()))):
            cancellation.check()
            if time.monotonic() >= until:
                logger.warning("SSH command timed out behind another controller read on %s", self.config.host)
                return self._failure_result(
                    command, "SSH command timed out.", SSHLocalFailure("timeout", during_command=True),
                )
        try:
            result = run(remaining())
            for pause in CONTROLLER_BUSY_RETRY_SECONDS:
                if not _controller_was_busy(result) or time.monotonic() + pause >= until:
                    break
                cancellation.cancelled.wait(pause)
                cancellation.check()
                result = run(remaining())
            return result
        finally:
            lock.release()

    def _run_on_client(
        self, client: paramiko.SSHClient, command: str, stdin_data: str | None,
        cancellation: _WorkerCancellation | None, timeout_seconds: float | None,
    ) -> SSHCommandResult:
        return self._run_single_command(
            client, command, stdin_data=stdin_data, timeout_seconds=timeout_seconds, _cancel=cancellation,
        )

    def _run_commands_sync(
        self,
        commands: Iterable[str] | None = None,
        stdin_data: str | None = None,
        *,
        _cancel: _WorkerCancellation | None = None,
    ) -> list[SSHCommandResult]:
        _cancel = _cancel or _WorkerCancellation()
        command_list = self._command_list(commands)
        if not command_list:
            return []

        results: list[SSHCommandResult] = []
        started = time.perf_counter()
        reused = False
        try:
            with self._owned_client(_cancel) as (client, reused):
                for command in command_list:
                    _cancel.check()
                    results.append(self._run_exclusive(command, _cancel, functools.partial(
                        self._run_on_client, client, command, stdin_data, _cancel,
                    )))
        except Exception as exc:
            error_message = str(exc) or exc.__class__.__name__
            failure = classify_ssh_exception(exc)
            _log_local_failure(
                "SSH command batch failed for %s@%s: {detail}",
                (self.config.user, self.config.host),
                failure,
                exc,
            )
            results.extend(
                self._failure_result(command, error_message, failure)
                for command in command_list[len(results) :]
            )
            return results

        logger.info(
            "SSH command batch completed for %s@%s: connections=%s commands=%s remote_nonzero=%s no_remote_exit=%s duration=%.3fs",
            self.config.user,
            self.config.host,
            0 if reused else 1,
            len(results),
            *_exit_counts(results),
            time.perf_counter() - started,
        )
        return results

    def _run_planned_commands_sync(
        self,
        planner: CommandPlanner,
        initial_commands: Iterable[str] | None = None,
        *,
        max_parallel_channels: int | None = None,
        _cancel: _WorkerCancellation | None = None,
    ) -> list[SSHCommandResult]:
        channels = DEFAULT_PLANNED_PARALLEL_CHANNELS if max_parallel_channels is None else max_parallel_channels
        return self._run_planned_command_groups_sync(
            [(planner, self._command_list(initial_commands))],
            channels,
            _cancel=_cancel,
        )[0]

    def _run_planned_command_groups_sync(
        self,
        groups: list[tuple[CommandPlanner, list[str]]],
        max_parallel_channels: int = MAX_PARALLEL_CHANNELS_PER_CONNECTION,
        *,
        _cancel: _WorkerCancellation | None = None,
    ) -> list[list[SSHCommandResult]]:
        _cancel = _cancel or _WorkerCancellation()
        outcomes: list[list[SSHCommandResult]] = [[] for _ in groups]
        pending: list[tuple[int, list[str], set[str]]] = []
        for index, (planner, initial_commands) in enumerate(groups):
            _cancel.check()
            seen_commands: set[str] = set()
            first_commands = self._new_commands(self._command_list(initial_commands), seen_commands)
            if not first_commands:
                first_commands = self._new_commands(planner([]), seen_commands)
            if first_commands:
                pending.append((index, first_commands, seen_commands))
        if not pending:
            return outcomes

        started = time.perf_counter()
        try:
            client, reused = self._lease_client(_cancel)
        except Exception as exc:
            error_message = str(exc) or exc.__class__.__name__
            failure = classify_ssh_exception(exc)
            _log_local_failure(
                "SSH planned command session failed for %s@%s: {detail}",
                (self.config.user, self.config.host),
                failure,
                exc,
            )
            for index, first_commands, _seen in pending:
                outcomes[index] = [
                    self._failure_result(command, error_message, failure) for command in first_commands
                ]
            return outcomes

        batch_counts: list[int] = [0] * len(groups)
        channel_limit = max(1, int(max_parallel_channels))
        single_group = len(pending) == 1
        width = channel_limit if single_group else max(1, min(channel_limit, len(pending)))
        gate = _ChannelGate(width, had_close=reused)
        refusals = [0]
        logged_width = [1 if single_group else width]
        root_error: list[Exception | None] = [None]
        root_error_lock = threading.Lock()

        def run_one(command: str) -> SSHCommandResult:
            return self._run_exclusive(command, _cancel, lambda _timeout: run_channel(command))

        def run_channel(command: str) -> SSHCommandResult:
            while True:
                gate.acquire(_cancel)
                try:
                    _cancel.check()
                    result = self._run_single_command(client, command, gate=gate, _cancel=_cancel)
                except paramiko.ChannelException as exc:
                    refusals[0] += 1
                    if gate.refused():
                        logger.debug(
                            "SSH server %s refused a session channel; running at most %s at once",
                            self.config.host,
                            gate.limit,
                        )
                        continue
                    error_message = str(exc) or exc.__class__.__name__
                    failure = classify_ssh_exception(exc)
                    _log_local_failure(
                        "SSH command could not open an SSH channel on %s@%s: %s ({detail})",
                        (self.config.user, self.config.host, redact_ssh_command(command)),
                        failure,
                        exc,
                    )
                    return self._failure_result(command, error_message, failure)
                except BaseException as exc:
                    # An exception escaping command cleanup is not proof of a
                    # closed channel. Stop reuse before releasing its slot.
                    if isinstance(exc, Exception):
                        with root_error_lock:
                            if root_error[0] is None:
                                root_error[0] = exc
                    gate.stop()
                    gate.release()
                    raise
                gate.release()
                return result

        def drive(index: int, first_commands: list[str], seen_commands: set[str]) -> None:
            planner = groups[index][0]
            results = outcomes[index]
            pending_commands = first_commands
            session_error: Exception | None = None
            failed_pending_commands: list[str] = []
            try:
                while pending_commands:
                    _cancel.check()
                    batch_counts[index] += 1
                    if single_group and channel_limit > 1 and len(pending_commands) > 1:
                        batch_width = min(channel_limit, len(pending_commands))
                        logged_width[0] = max(logged_width[0], batch_width)
                        batch_results: list[SSHCommandResult | None] = [None] * len(pending_commands)
                        cancelled_error: asyncio.CancelledError | None = None
                        with ThreadPoolExecutor(max_workers=batch_width, thread_name_prefix="ssh-channel") as executor:
                            # Controller reads wait for each other. Start the rest first,
                            # so that no channel thread only waits for the controller.
                            order = sorted(
                                range(len(pending_commands)),
                                key=lambda item: _CONTROLLER_PASSTHRU_PROGRAM_RE.search(pending_commands[item]) is not None,
                            )
                            futures = {item: executor.submit(run_one, pending_commands[item]) for item in order}
                            for position, future in sorted(futures.items()):
                                try:
                                    batch_results[position] = future.result()
                                except asyncio.CancelledError as exc:
                                    if cancelled_error is None:
                                        cancelled_error = exc
                                except Exception as exc:  # noqa: BLE001 - preserve partial batch results.
                                    if session_error is None:
                                        session_error = exc
                        if cancelled_error is not None:
                            raise cancelled_error
                        if session_error is not None:
                            effective_error = root_error[0] or session_error
                            error_message = str(effective_error) or effective_error.__class__.__name__
                            failure = classify_ssh_exception(effective_error)
                            _log_local_failure(
                                "SSH planned command session interrupted for %s@%s: {detail}",
                                (self.config.user, self.config.host),
                                failure,
                                effective_error,
                            )
                            for position, command in enumerate(pending_commands):
                                completed = batch_results[position]
                                if completed is not None:
                                    results.append(completed)
                                else:
                                    results.append(self._failure_result(command, error_message, failure))
                            session_error = None
                            pending_commands = []
                            break
                        results.extend(result for result in batch_results if result is not None)
                        _cancel.check()
                        pending_commands = self._new_commands(planner(list(results)), seen_commands)
                        continue
                    for position, command in enumerate(pending_commands):
                        try:
                            results.append(run_one(command))
                        except Exception as exc:  # noqa: BLE001 - preserve partial batch results.
                            session_error = exc
                            failed_pending_commands = pending_commands[position:]
                            pending_commands = []
                            break
                    else:
                        _cancel.check()
                        pending_commands = self._new_commands(planner(list(results)), seen_commands)
                        continue
                    break
            except Exception as exc:  # noqa: BLE001 - preserve partial session results.
                if session_error is None:
                    session_error = exc
            if session_error is not None:
                error_message = str(session_error) or session_error.__class__.__name__
                failure = classify_ssh_exception(session_error)
                _log_local_failure(
                    "SSH planned command session interrupted for %s@%s: {detail}",
                    (self.config.user, self.config.host),
                    failure,
                    session_error,
                )
                results.extend(
                    self._failure_result(command, error_message, failure) for command in failed_pending_commands
                )

        reusable = False
        try:
            _cancel.register(client)
            _cancel.check()
            if single_group or width == 1:
                for item in pending:
                    _cancel.check()
                    drive(*item)
            else:
                with ThreadPoolExecutor(max_workers=width, thread_name_prefix="ssh-channel") as executor:
                    for future in [executor.submit(drive, *item) for item in pending]:
                        future.result()
            # A stopped gate means a channel's cleanup was never confirmed.
            reusable = not gate.stopped
        finally:
            self._return_client(client, _cancel, reusable=reusable)
            if refusals[0]:
                self._log_channel_limit(logged_width[0], gate.limit, refusals[0])

        results_count = sum(len(outcomes[index]) for index, _commands, _seen in pending)
        logger.info(
            "SSH planned command session completed for %s@%s: connections=%s plans=%s batches=%s commands=%s remote_nonzero=%s no_remote_exit=%s duration=%.3fs",
            self.config.user,
            self.config.host,
            0 if reused else 1,
            len(pending),
            sum(batch_counts),
            results_count,
            *_exit_counts(result for group in outcomes for result in group),
            time.perf_counter() - started,
        )
        return outcomes

    def _log_channel_limit(self, width: int, limit: int, refusals: int) -> None:
        # One line per change of the limit this host's sessions settle on, not
        # one per refused channel; each session starts at full width again.
        summary = CHANNEL_LIMIT_LOG.admit((self.config.host, self.config.port), (width, limit))
        if summary is None:
            return
        logger.info(
            "SSH server %s refused %s session channel(s); running at most %s of %s at once%s",
            self.config.host,
            refusals,
            limit,
            width,
            summary.suffix(),
        )

    def _forget_logged_exit(self, device_path: str | None, safe_command: str) -> None:
        # A clean exit ends the logged condition: the next failure, or the next
        # failing SMART status on this device path (perhaps a replaced disk),
        # logs again instead of counting as a repeat of the old one.
        SSH_COMMAND_FAILURE_LOG.forget((self.config.host, self.config.port, safe_command))
        if device_path is not None:
            SMARTCTL_STATUS_LOG.forget((self.config.host, self.config.port, device_path))

    def _log_nonzero_exit(
        self,
        result: SSHCommandResult,
        safe_command: str,
        device_path: str | None,
    ) -> None:
        exit_code = result.exit_code
        if device_path is not None and exit_code is not None and not smartctl_exit_failed(exit_code):
            # smartctl read the device; the set bits are SMART data that the
            # SMART result keeps (smartctl_exit_status/smartctl_status_flags).
            key = (self.config.host, self.config.port, device_path)
            failing = smartctl_reports_failing(exit_code)
            if failing:
                summary = SMARTCTL_STATUS_LOG.admit(key, exit_code & SMARTCTL_FAILING_MASK)
            else:
                SMARTCTL_STATUS_LOG.forget(key)
                summary = SMARTCTL_ADVISORY_LOG.admit(key)
            if summary is None:
                return
            logger.log(
                logging.WARNING if failing else logging.INFO,
                "smartctl reported SMART status for %s on %s: exit=%s (%s)%s",
                device_path,
                self.config.host,
                exit_code,
                ", ".join(smartctl_exit_flags(exit_code)),
                summary.suffix("SMART status report"),
            )
            return
        summary = SSH_COMMAND_FAILURE_LOG.admit((self.config.host, self.config.port, safe_command), exit_code)
        if summary is not None:
            reason = ssh_failure_reason(result)
            logger.warning(
                "SSH command failed: %s (exit=%s reason=%s)%s",
                safe_command,
                exit_code,
                reason,
                summary.suffix(),
            )

    def _run_command_sync(
        self,
        command: str,
        *,
        stdin_data: str | None = None,
        timeout_seconds: float | None = None,
        _cancel: _WorkerCancellation | None = None,
    ) -> SSHCommandResult:
        _cancel = _cancel or _WorkerCancellation()
        try:
            with self._owned_client(_cancel) as (client, _reused):
                return self._run_exclusive(
                    command,
                    _cancel,
                    functools.partial(self._run_on_client, client, command, stdin_data, _cancel),
                    timeout_seconds,
                )
        except Exception as exc:
            error_message = str(exc) or exc.__class__.__name__
            failure = classify_ssh_exception(exc)
            _log_local_failure(
                "SSH command failed to start for %s@%s: {detail}",
                (self.config.user, self.config.host),
                failure,
                exc,
            )
            return self._failure_result(command, error_message, failure)

    @contextmanager
    def bootstrap_session(self):
        # Do not reconnect between preflight and the mutating command.
        with self._client(bootstrap=True) as client:
            yield functools.partial(self._run_single_command, client)

    def _connect_socket(self, host: str, cancellation: _WorkerCancellation | None) -> socket.socket:
        # Paramiko normally tries several resolved addresses inside one connect().
        # Charge each actual TCP attempt, preserving its address order, fallback
        # errnos and timeouts. Paramiko still checks the configured host name.
        errors = {}
        for family, kind, proto, _, address in socket.getaddrinfo(host, self.config.port, type=socket.SOCK_STREAM):
            sock = socket.socket(family, kind, proto)
            try:
                timeout = self.config.timeout_seconds + 1
                connect_timeout = timeout
                # Admin has no budget. Trusting a key must not give up sooner
                # than the setup check that showed it.
                if self.budget is not None and sys.platform == "linux" and hasattr(socket, "TCP_SYNCNT"):
                    # Recent kernels can add linear SYN retries to TCP_SYNCNT.
                    # Also bound connect itself, not SSH negotiation or reads.
                    connect_timeout = min(timeout, self.connect_wait or self.syn_retries + 0.5)
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_SYNCNT, self.syn_retries)
                    except OSError:
                        logger.debug("SSH TCP_SYNCNT unavailable; using connect deadline")
                sock.settimeout(connect_timeout)
                if cancellation is not None:
                    cancellation.check()
                if self.budget is not None:
                    self.budget.reserve(host, self.connect_limit)
                sock.connect(address)
                sock.settimeout(timeout)
                return sock
            except BaseException as exc:
                sock.close()
                if not isinstance(exc, OSError) or exc.errno not in (errno.ECONNREFUSED, errno.EHOSTUNREACH):
                    raise
                errors[address] = exc
        if not errors:
            raise socket.gaierror("SSH host has no stream address.")
        raise paramiko.ssh_exception.NoValidConnectionsError(errors)

    def trust_host_key(self, fingerprint: str, previous: str | None) -> None:
        path = Path(self.config.known_hosts_path or "")
        host = normalize_ssh_host(self.config.host)
        if not host or not path.name or not self.config.strict_host_key_checking:
            raise ValueError("Invalid SSH trust target")
        name = _pin_name(host, self.config.port)
        lock = _known_hosts_lock(str(path))
        with (_trust_directory(path) as (directory, target),
              _trust_snapshot(directory, target) as (existing, before)):
            try:
                with self._client(bootstrap=True, observe_only=True, trust_snapshot=before):
                    raise ValueError("Expected a host key refusal")
            except HostKeyReview as review:
                if (review.name != name or review.key.fingerprint != fingerprint
                        or review.fingerprints()["previous_fingerprint"] != previous):
                    raise ValueError("Host key changed during verification") from None
                with lock:
                    updated = _updated_pins(before.decode(), review, self._configured_pin_name()).encode()
                    saved = _publish_pins(directory, target, existing, before, updated)
                    pins = paramiko.HostKeys()
                    _snapshot_pins(saved, pins)
                    if not pins.check(name, review.key):
                        raise ValueError("Could not verify saved pin")

    def _configured_pin_name(self) -> str:
        # Only a spelling of the same endpoint may participate in hash matching.
        raw = self.config.host.strip().split("://", 1)[-1].rstrip("/").strip("[]")
        host = normalize_ssh_host(self.config.host)
        return _pin_name(raw if raw.lower() == host else host or self.config.host, self.config.port)

    def _platform_key_file(self, name: str) -> int:
        try:
            return open_platform_key(name)
        except (OSError, ValueError):
            raise FileNotFoundError(errno.ENOENT, f"Platform SSH key {name!r} is unavailable.") from None

    def _client(self, *, _cancel: _WorkerCancellation | None = None, bootstrap: bool = False,
                observe_only: bool = False, trust_snapshot: bytes | None = None):
        client = _NoLoginClient() if observe_only else _BootstrapClient() if bootstrap else paramiko.SSHClient()
        sock = None
        if _cancel is not None:
            _cancel.register(client)
        key_fd = None
        try:
            key_path = self.config.key_path
            if self.config.key_id:
                # Paramiko reopens its filename during authentication. Keep that
                # read on the admitted inode even if the mount changes mid-dial.
                key_fd = self._platform_key_file(self.config.key_id)
                key_path = f"/proc/self/fd/{key_fd}"
            if self.config.strict_host_key_checking:
                if trust_snapshot is not None:
                    _snapshot_pins(trust_snapshot, client.get_host_keys())
                elif self.config.known_hosts_path:
                    known_hosts_path = Path(self.config.known_hosts_path)
                    if known_hosts_path.is_file():
                        client.load_host_keys(str(known_hosts_path))
                client.set_missing_host_key_policy(_ReviewUnknownKey() if bootstrap else paramiko.RejectPolicy())
            else:
                if self.config.known_hosts_path:
                    known_hosts_path = self._prepare_known_hosts_path(self.config.known_hosts_path)
                    client.load_host_keys(known_hosts_path)
                    client.set_missing_host_key_policy(AutoPinHostKeyPolicy(known_hosts_path, self._configured_pin_name()))
                else:
                    client.set_missing_host_key_policy(paramiko.RejectPolicy())

            connect_host = normalize_ssh_host(self.config.host) or self.config.host
            if trust_snapshot is not None or (self.config.known_hosts_path and Path(self.config.known_hosts_path).is_file()):
                _load_endpoint_pins(client.get_host_keys(), _pin_name(connect_host, self.config.port),
                                    self._configured_pin_name())

            connect_kwargs = {
                "hostname": connect_host,
                "port": self.config.port,
                "username": self.config.user,
                "key_filename": key_path or None,
                "password": self.config.password or None,
                "look_for_keys": False,
                "allow_agent": False,
                # Give Paramiko's banner reader time to report its own timeout.
                "timeout": self.config.timeout_seconds + 1,
                "banner_timeout": self.config.timeout_seconds,
                "auth_timeout": self.config.timeout_seconds,
                "transport_factory": _ProbeTransport,
            }

            try:
                # Host-key preparation can block after registration. Refuse a
                # new connection phase if cancellation was observed meanwhile.
                if _cancel is not None:
                    _cancel.check()
                # Admin key review also needs the bounded TCP dial, even when
                # the probe does not belong to an inventory registry.
                if observe_only or (self.budget is not None and not bootstrap):
                    sock = self._connect_socket(connect_host, _cancel)
                    connect_kwargs["sock"] = sock
                    if _cancel is not None:
                        _cancel.check()
                client.connect(**connect_kwargs)
            except paramiko.BadHostKeyException as exc:
                if bootstrap:
                    # Paramiko passes a bare hostname on mismatch, unlike first use.
                    name = _pin_name(connect_host, self.config.port)
                    raise HostKeyReview(name, exc.key, exc.expected_key) from None
                raise
            except paramiko.BadAuthenticationType as exc:
                if _cancel is not None:
                    _cancel.check()
                if not self._try_keyboard_interactive(client, exc, _cancel=_cancel):
                    raise
        except BaseException:
            # A failed connect can leave a live transport thread and socket
            # behind; close before propagating so repeated failures can't
            # accumulate threads/FDs. A cancellation before the handshake can
            # also leave a socket not yet owned by Paramiko.
            for resource in (client, sock):
                if resource is not None:
                    try:
                        resource.close()
                    except Exception:
                        logger.warning("SSH connection cleanup failed", exc_info=False)
            if _cancel is not None:
                _cancel.discard(client)
            raise
        finally:
            if key_fd is not None:
                os.close(key_fd)
        return client

    @staticmethod
    def _prepare_known_hosts_path(path_value: str) -> str:
        path = Path(path_value)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.touch()
        return str(path)

    def _try_keyboard_interactive(
        self,
        client: paramiko.SSHClient,
        exc: paramiko.BadAuthenticationType,
        *,
        _cancel: _WorkerCancellation | None = None,
    ) -> bool:
        allowed_types = getattr(exc, "allowed_types", []) or []
        if not self.config.password or "keyboard-interactive" not in allowed_types:
            return False

        transport = client.get_transport()
        if transport is None:
            return False

        def handler(title: str, instructions: str, prompts: list[tuple[str, bool]]) -> list[str]:
            responses: list[str] = []
            for prompt, _show_input in prompts:
                if "password" in prompt.lower():
                    responses.append(self.config.password)
                else:
                    responses.append("")
            return responses

        logger.debug(
            "Falling back to keyboard-interactive SSH auth for %s@%s",
            self.config.user,
            self.config.host,
        )
        if _cancel is not None:
            _cancel.check()
        transport.auth_interactive(self.config.user, handler)
        return transport.is_authenticated()

    def _run_single_command(
        self,
        client: paramiko.SSHClient,
        command: str,
        *,
        stdin_data: str | None = None,
        timeout_seconds: float | None = None,
        gate: _ChannelGate | None = None,
        _cancel: _WorkerCancellation | None = None,
    ) -> SSHCommandResult:
        safe_command = redact_ssh_command(command)
        logger.debug("Running SSH command: %s", safe_command)
        effective_command, sudo_password = self._prepare_command(command)
        device_path = smartctl_device_path(command)
        sudo_smartctl = device_path is not None and command.startswith("sudo -n ")
        if sudo_smartctl:
            # Set sudo's locale outside sudo; its command and sudoers grant stay unchanged.
            effective_command = f"env LC_ALL=C {effective_command}"
        if stdin_data is not None and sudo_password:
            return self._failure_result(
                command,
                "SSH command input cannot be combined with sudo password input.",
                SSHLocalFailure("input_not_supported"),
            )
        _cancel = _cancel or _WorkerCancellation()
        _cancel.check()
        command_timeout = self.config.timeout_seconds if timeout_seconds is None else timeout_seconds
        deadline = _CommandDeadline(client, command_timeout)
        streams = ()
        channel = None
        # Even a refused exec can leave an open session without returning streams.
        transport = client.get_transport() if gate is not None else None
        if isinstance(transport, _ProbeTransport):
            transport._worker.planned_channel = None
        try:
            deadline.check()
            stdin, stdout, _stderr = streams = client.exec_command(effective_command, timeout=command_timeout)
            channel = stdout.channel
            deadline.channel(channel)
            _cancel.check()
            command_input = f"{sudo_password}\n" if sudo_password else stdin_data
            if command_input is not None:
                stdin.write(command_input)
                stdin.flush()
                stdin.channel.shutdown_write()
            else:
                stdin.close()
            output_bytes = bytearray()
            error_bytes = bytearray()
            # Expander counter reads run as many small chunk commands per
            # refresh; each gets a small cap so their total stays bounded.
            output_limit = MAX_SSH_OUTPUT_BYTES
            if smp_output_key(command):
                output_limit = min(output_limit, SMP_MAX_OUTPUT_BYTES_PER_COMMAND)
            while True:
                _cancel.check()
                deadline.check()
                received = False
                for ready, receive, buffer in (
                    (channel.recv_ready, channel.recv, output_bytes),
                    (channel.recv_stderr_ready, channel.recv_stderr, error_bytes),
                ):
                    if ready():
                        remaining = output_limit - len(output_bytes) - len(error_bytes)
                        buffer.extend(receive(min(32768, remaining + 1)))
                        received = True
                        if len(output_bytes) + len(error_bytes) > output_limit:
                            return self._failure_result(
                                command,
                                f"SSH command output exceeded the {output_limit}-byte limit.",
                                SSHLocalFailure("output_limit_exceeded"),
                            )
                # Exit status can precede the last data/EOF. Conversely, EOF
                # without status must keep the original deadline, not wait().
                if (channel.eof_received or channel.closed) and channel.exit_status_ready():
                    if not channel.recv_ready() and not channel.recv_stderr_ready():
                        _cancel.check()
                        deadline.check()
                        exit_code = channel.recv_exit_status()
                        break
                if not received:
                    _cancel.cancelled.wait(min(0.01, max(0, deadline.until - time.monotonic())))
            if exit_code < 0:
                raise ConnectionResetError("SSH connection closed before the command returned an exit status.")
            output = output_bytes.decode("utf-8", errors="replace")
            error = error_bytes.decode("utf-8", errors="replace")
            result = SSHCommandResult(
                command=command, ok=exit_code == 0, stdout=output, stderr=error, exit_code=exit_code,
                smartctl_sudo_failure=smartctl_sudo_refusal(exit_code, output, error) if sudo_smartctl else None,
            )
            if result.ok:
                self._forget_logged_exit(device_path, safe_command)
            else:
                self._log_nonzero_exit(result, safe_command, device_path)
            return result
        except Exception as exc:
            _cancel.check()
            effective_error = (
                TimeoutError("SSH command timed out.")
                if deadline.expired.is_set() or time.monotonic() >= deadline.until
                else exc
            )
            if gate is not None and isinstance(effective_error, paramiko.ChannelException):
                raise
            error_message = str(effective_error) or effective_error.__class__.__name__
            failure = replace(classify_ssh_exception(effective_error), during_command=True)
            _log_local_failure(
                "SSH command execution failed for %s@%s: {detail}",
                (self.config.user, self.config.host),
                failure,
                effective_error,
            )
            return self._failure_result(command, error_message, failure)
        finally:
            # Cancel and join the watchdog before reuse: no late timer may
            # close the next command's connection. Channel closure precedes
            # the caller's gate release, including output-cap and error paths.
            deadline.close()
            try:
                if isinstance(transport, _ProbeTransport):
                    channel = transport._worker.planned_channel
                    del transport._worker.planned_channel
                if channel is not None:
                    channel.close()
                    confirmed = getattr(channel, "close_confirmed", None)
                    if gate is not None and gate.awaits_close and confirmed is not None and not _cancel.cancelled.is_set():
                        # A server that closes slowly must not cost reads: go on without
                        # waiting. A refused open still shrinks the gate and is retried.
                        if not confirmed.wait(CHANNEL_CLOSE_WAIT_SECONDS):
                            gate.awaits_close = False
            finally:
                for stream in streams:
                    try:
                        stream.close()
                    except Exception:
                        logger.warning("SSH command stream close failed", exc_info=False)
                # The error that ended the command keeps this frame alive, often in a
                # reference cycle. Paramiko's BufferedFile.__del__ flushes even a closed
                # file, so if the cycle collector frees its buffer first it prints
                # "I/O operation on closed file" (paramiko#2153). Free them now instead.
                stdin = stdout = _stderr = stream = streams = effective_error = None

    @staticmethod
    def _failure_result(command: str, error_message: str, failure: SSHLocalFailure) -> SSHCommandResult:
        return SSHCommandResult(
            command=command,
            ok=False,
            stderr=error_message,
            exit_code=255,
            local_failure=failure,
        )

    def _command_list(self, commands: Iterable[str] | None = None) -> list[str]:
        return list(self.config.commands if commands is None else commands)

    @staticmethod
    def _new_commands(commands: Iterable[str], seen_commands: set[str]) -> list[str]:
        selected: list[str] = []
        for command in commands:
            if command in seen_commands:
                continue
            seen_commands.add(command)
            selected.append(command)
        return selected

    def _prepare_command(self, command: str) -> tuple[str, str | None]:
        sudo_password = self.config.sudo_password or None
        if not sudo_password:
            return command, None

        try:
            tokens = shlex.split(command)
        except ValueError:
            return command, None

        if not tokens or tokens[0] != "sudo":
            return command, None

        remainder = tokens[1:]
        while remainder and remainder[0].startswith("-"):
            remainder.pop(0)

        if not remainder:
            return command, None

        effective = shlex.join(["sudo", "-S", "-p", "", *remainder])
        return effective, sudo_password


class SSHSession:
    """Run a series of commands over one connection, opened on first use.

    The connection comes from :meth:`SSHProbe._client`, so it is checked against
    the same host-key policy as every other connection. A connection that has
    dropped is reopened, and checked again, on the next command. Async callers
    use :meth:`run_command_owned` and :meth:`close_owned` to retain ownership
    through cancellation. Synchronous callers close from their worker thread.
    """

    def __init__(self, probe: SSHProbe, *, locate: bool = False) -> None:
        self._probe = probe
        self._locate = locate
        # Set only while every command is a read. One that fails on a kept
        # connection, which can look alive after the host dropped it, is then
        # read again once on another connection. A write is never repeated.
        self.reads_only = False
        self._reused = False
        self._borrowed = False  # A disk sync had to take the kept connection.
        self._clean = True
        self._client: paramiko.SSHClient | None = None
        self._lock = threading.Lock()
        self.connections = 0

    async def run_command_owned(self, command: str, *, timeout_seconds: float | None = None) -> SSHCommandResult:
        try:
            return await self._probe._run_owned(self.run_command, command, timeout_seconds=timeout_seconds)
        except asyncio.CancelledError as cancelled:
            self._clean = False
            # _run_owned has drained both the command and its interrupt helper.
            # Finish session teardown before the caller releases its host lock,
            # including cancellation racing with a successful worker return.
            try:
                await self.close_owned()
            finally:
                raise cancelled

    async def close_owned(self) -> None:
        # Cleanup must run even if cancellation arrives before its worker starts.
        await self._probe._run_owned(lambda *, _cancel: self.close())

    def run_command(
        self, command: str, *, timeout_seconds: float | None = None,
        _cancel: _WorkerCancellation | None = None,
    ) -> SSHCommandResult:
        with self._lock:
            try:
                result = self._run_command_locked(command, timeout_seconds, _cancel)
                failure = result.local_failure
                if self.reads_only and self._reused and failure is not None and failure.during_command:
                    logger.info("Kept SSH connection to %s failed (%s); reading again on another one",
                                self._probe.config.host, failure.reason)
                    self._drop_client()
                    result = self._run_command_locked(command, timeout_seconds, _cancel)
                return result
            finally:
                if self._borrowed:
                    # Give the background reads their connection back between commands.
                    self._borrowed = False
                    client, self._client = self._client, None
                    if client is not None:
                        self._probe._return_client(client, _cancel or _WorkerCancellation(), reusable=self._clean)

    def _run_command_locked(
        self, command: str, timeout_seconds: float | None, _cancel: _WorkerCancellation | None,
    ) -> SSHCommandResult:
        if _cancel is not None:
            _cancel.check()
        try:
            client = self._connected_client(_cancel=_cancel)
        except Exception as exc:
            if _cancel is not None:
                _cancel.check()
            error_message = str(exc) or exc.__class__.__name__
            failure = classify_ssh_exception(exc)
            _log_local_failure(
                "SSH command failed to start for %s@%s: {detail}",
                (self._probe.config.user, self._probe.config.host),
                failure,
                exc,
            )
            return self._probe._failure_result(command, error_message, failure)
        try:
            if _cancel is not None:
                _cancel.register(client)
                _cancel.check()
            result = self._probe._run_exclusive(
                command, _cancel,
                functools.partial(self._probe._run_on_client, client, command, None, _cancel),
                timeout_seconds,
            )
            if result.local_failure is not None:
                self._clean = False
            return result
        except BaseException:
            self._clean = False
            raise
        finally:
            if _cancel is not None:
                _cancel.discard(client)

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
        if client is not None:
            if self._locate:
                self._probe._return_client(client, _WorkerCancellation(), reusable=self._clean)
            else:
                self._probe._close(client)

    def _connected_client(self, *, _cancel: _WorkerCancellation | None = None) -> paramiko.SSHClient:
        client = self._client
        transport = client.get_transport() if client is not None else None
        if client is not None and transport is not None and transport.is_active():
            return client
        self._drop_client()
        if self._locate:
            with ssh_work("locate"):
                client, reused = self._probe._lease_client(_cancel or _WorkerCancellation())
        else:
            reused = False
            try:
                client = self._probe._client() if _cancel is None else self._probe._client(_cancel=_cancel)
            except _ConnectionDeferred:
                # Background reads used up the connection limit. Somebody asked
                # for this sync, so run it on the connection those reads kept.
                spare = self._probe._take_idle_client()
                if spare is None:
                    raise
                client, reused = spare, True
                self._borrowed = True
        self._client = client
        self._reused = reused
        self._clean = True
        if not reused:
            self.connections += 1
        return client

    def _drop_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            self._probe._close(client)
