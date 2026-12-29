from __future__ import annotations

import argparse
import contextlib
import errno
import os
import signal
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

APP_RECURSIVE_ROOTS = ("data", "history", "logs")
APP_CONFIG_FILE_PATHS = ("config.yaml", "runtime-overrides.yaml", "profiles.yaml", "storage-ca.pem")
APP_CONFIG_DIR_PATHS = ("ssh", "tls")
APP_CONFIG_PATHS = ("config.yaml", "runtime-overrides.yaml", "profiles.yaml", "storage-ca.pem", "ssh", "tls")
# Keep in sync with the ./writer-fence:/run/writer-fence:ro Compose mounts and
# app/writer_fence.py (CONTRIBUTING.md "Things that must move together").
WRITER_FENCE_NAME = "writer-fence"
WRITER_FENCE_MODE = 0o750
APP_DIR_MODE = 0o770
APP_FILE_MODE = 0o660
SSH_FILE_MODE = 0o640
MAX_ENTRIES = 100_000
MAX_TREE_DEPTH = 256
DESCRIPTOR_RESERVE = 64
_OPEN_SUPPORTS_DIR_FD = os.open in os.supports_dir_fd
_STAT_SUPPORTS_DIR_FD = os.stat in os.supports_dir_fd
_STAT_SUPPORTS_NOFOLLOW = os.stat in os.supports_follow_symlinks


class OwnershipEntries(list[tuple[Path, os.stat_result]]):
    def __init__(
        self,
        root: Path,
        root_metadata: os.stat_result,
        entries: list[tuple[Path, os.stat_result]],
    ) -> None:
        super().__init__(entries)
        self.root = root
        self.root_metadata = root_metadata


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Preflight or apply bounded non-root bind-mount ownership on a POSIX deployment host.",
        epilog=(
            "Default is read-only preflight. Run on the deployment host with POSIX ownership and descriptor support; "
            "--apply requires root. --apply takes the deployment writer fence (ROOT/writer-fence) exclusively for "
            "the whole inventory and change, and refuses to start while any container or host job holds it. "
            "Containers started from this release's Compose files hold it for their whole life, and one started "
            "during --apply waits until it finishes. Stop every writer that does not hold the fence (an older "
            "Compose file without the writer-fence mount, an --entrypoint override, or a host job not run under "
            "flock --shared ROOT/writer-fence) and keep it stopped until --apply finishes. The hard-link and "
            "descriptor checks are point-in-time: an unfenced process that creates hard links or renames files "
            "during the run can still steer a mode or ownership change onto an excluded file."
        ),
    )
    parser.add_argument("root", type=Path, help="Deployment directory containing config, data, history and logs, e.g. /srv/enclosure.")
    parser.add_argument("--uid", type=int, default=10001, help="Target numeric user ID, e.g. 10001 (default: 10001).")
    parser.add_argument("--gid", type=int, default=10001, help="Target numeric group ID, e.g. 10001 (default: 10001).")
    parser.add_argument("--apply", action="store_true", help="As root, apply ownership and modes (0770 for directories, 0640 for files under config/ssh, 0660 for other files) after a complete safe preflight.")
    return parser.parse_args()


def _require_descriptor_support() -> None:
    required_flags = ("O_CLOEXEC", "O_DIRECTORY", "O_NOFOLLOW")
    if any(not hasattr(os, name) for name in required_flags):
        raise RuntimeError("descriptor-bound ownership migration is unsupported on this platform")
    if not _OPEN_SUPPORTS_DIR_FD or not _STAT_SUPPORTS_DIR_FD:
        raise RuntimeError("descriptor-relative ownership migration is unsupported on this platform")
    if not _STAT_SUPPORTS_NOFOLLOW:
        raise RuntimeError("no-follow ownership inspection is unsupported on this platform")


def _same_inode(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def _validate_entry(
    path: Path,
    metadata: os.stat_result,
    *,
    directory_only: bool = False,
    check_stale: bool = True,
) -> None:
    if stat.S_ISLNK(metadata.st_mode):
        raise ValueError(f"refusing symlink runtime entry: {path}")
    if directory_only:
        if not stat.S_ISDIR(metadata.st_mode):
            raise ValueError(f"runtime root is not a directory: {path}")
    elif not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
        raise ValueError(f"refusing non-file runtime entry: {path}")
    # Ownership and modes belong to the inode, including aliases outside this tree.
    if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink > 1:
        raise ValueError(f"refusing multiply-linked regular file: {path}")
    if check_stale and (
        path.name.endswith((".restore", ".tmp"))
        or (path.name.startswith(".") and ".restore-" in path.name)
    ):
        raise ValueError(f"stale replacement artifact: {path}")


def _entry_flags(metadata: os.stat_result) -> int:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    if stat.S_ISDIR(metadata.st_mode):
        flags |= os.O_DIRECTORY
    return flags


def _close_descriptor(descriptor: int) -> None:
    try:
        os.close(descriptor)
    except Exception as close_error:
        raise RuntimeError("runtime descriptor cleanup failed") from close_error


def _bind_child(
    parent_descriptor: int,
    name: str,
    path: Path,
    *,
    expected: os.stat_result | None = None,
    directory_only: bool = False,
    check_stale: bool = True,
) -> tuple[int, os.stat_result]:
    inspected = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    _validate_entry(
        path,
        inspected,
        directory_only=directory_only,
        check_stale=check_stale,
    )
    if expected is not None and not _same_inode(inspected, expected):
        raise ValueError(f"runtime entry changed before descriptor binding: {path}")

    try:
        descriptor = os.open(name, _entry_flags(inspected), dir_fd=parent_descriptor)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            try:
                current = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
            except OSError:
                current = None
            if current is not None and stat.S_ISLNK(current.st_mode):
                raise ValueError(f"refusing symlink runtime entry: {path}") from exc
            if current is None or not _same_inode(current, inspected):
                raise ValueError(f"runtime entry changed during descriptor binding: {path}") from exc
        raise
    try:
        opened = os.fstat(descriptor)
        _validate_entry(
            path, opened, directory_only=directory_only, check_stale=check_stale
        )
        if not _same_inode(opened, inspected):
            raise ValueError(f"runtime entry changed during descriptor binding: {path}")
        if expected is not None and not _same_inode(opened, expected):
            raise ValueError(f"runtime entry changed during ownership migration: {path}")
        if (
            check_stale
            and path.name.startswith(".history-replacement-")
            and stat.S_ISDIR(opened.st_mode)
        ):
            with os.scandir(descriptor) as directory:
                if next(directory, None) is not None:
                    raise ValueError(f"stale replacement artifact: {path}")
    except BaseException:
        _close_descriptor(descriptor)
        raise
    return descriptor, opened


def _open_approved_root(root: Path) -> tuple[Path, int, os.stat_result]:
    _require_descriptor_support()
    unresolved_root = Path(root)
    if ".." in unresolved_root.parts:
        raise ValueError(f"refusing parent traversal in deployment root: {root}")
    absolute_root = Path(os.path.abspath(os.fspath(unresolved_root)))
    descriptor = os.open("/", os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW)
    current_path = Path("/")
    try:
        for component in absolute_root.parts[1:]:
            current_path /= component
            next_descriptor, _ = _bind_child(
                descriptor,
                component,
                current_path,
                directory_only=True,
                check_stale=False,
            )
            previous_descriptor = descriptor
            descriptor = next_descriptor
            _close_descriptor(previous_descriptor)
        root_metadata = os.fstat(descriptor)
        if not stat.S_ISDIR(root_metadata.st_mode):
            raise ValueError(f"runtime root is not a directory: {absolute_root}")
    except BaseException:
        _close_descriptor(descriptor)
        raise
    return absolute_root, descriptor, root_metadata


def _append_entry(
    entries: list[tuple[Path, os.stat_result]],
    seen: set[Path],
    path: Path,
    metadata: os.stat_result,
) -> None:
    if path in seen:
        return
    entries.append((path, metadata))
    seen.add(path)
    if len(entries) > MAX_ENTRIES:
        raise ValueError("runtime ownership preflight exceeded its bounded entry limit")


def _open_tree_directory(
    root_descriptor: int,
    runtime_root: Path,
    root_metadata: os.stat_result,
    chain: tuple[tuple[str, os.stat_result], ...],
) -> tuple[int, os.stat_result, bool]:
    descriptor = root_descriptor
    descriptor_owned = False
    current_path = runtime_root
    current_metadata = os.fstat(descriptor)
    if not _same_inode(current_metadata, root_metadata):
        raise ValueError(f"runtime entry changed during ownership migration: {runtime_root}")
    try:
        for name, expected in chain:
            current_path /= name
            next_descriptor, current_metadata = _bind_child(
                descriptor,
                name,
                current_path,
                expected=expected,
                directory_only=True,
            )
            previous_descriptor = descriptor
            previous_owned = descriptor_owned
            descriptor = next_descriptor
            descriptor_owned = True
            if previous_owned:
                _close_descriptor(previous_descriptor)
    except BaseException:
        if descriptor_owned:
            _close_descriptor(descriptor)
        raise
    return descriptor, current_metadata, descriptor_owned


def _append_tree(
    entries: list[tuple[Path, os.stat_result]],
    seen: set[Path],
    runtime_root: Path,
    root_descriptor: int,
    root_metadata: os.stat_result,
) -> None:
    if not stat.S_ISDIR(root_metadata.st_mode):
        raise ValueError(f"runtime root is not a directory: {runtime_root}")

    pending: list[
        tuple[
            Path,
            os.stat_result,
            tuple[tuple[str, os.stat_result], ...] | None,
        ]
    ] = [(runtime_root, root_metadata, ())]
    while pending:
        current_path, expected, chain = pending.pop()
        if chain is None:
            _append_entry(entries, seen, current_path, expected)
            continue
        if len(chain) > MAX_TREE_DEPTH:
            raise ValueError("runtime ownership preflight exceeded its bounded depth limit")

        descriptor, metadata, descriptor_owned = _open_tree_directory(
            root_descriptor,
            runtime_root,
            root_metadata,
            chain,
        )
        try:
            _append_entry(entries, seen, current_path, metadata)
            with os.scandir(descriptor) as directory:
                names = sorted((entry.name for entry in directory), reverse=True)
            for name in names:
                candidate = current_path / name
                child_descriptor, child_metadata = _bind_child(descriptor, name, candidate)
                try:
                    if len(entries) + len(pending) + 1 > MAX_ENTRIES:
                        raise ValueError("runtime ownership preflight exceeded its bounded entry limit")
                    if stat.S_ISDIR(child_metadata.st_mode):
                        child_chain = chain + ((name, child_metadata),)
                        if len(child_chain) > MAX_TREE_DEPTH:
                            raise ValueError(
                                "runtime ownership preflight exceeded its bounded depth limit"
                            )
                        pending.append((candidate, child_metadata, child_chain))
                    else:
                        pending.append((candidate, child_metadata, None))
                finally:
                    _close_descriptor(child_descriptor)
        finally:
            if descriptor_owned:
                _close_descriptor(descriptor)


def _bind_optional_child(
    parent_descriptor: int,
    name: str,
    path: Path,
) -> tuple[int, os.stat_result] | None:
    try:
        inspected = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return None
    _validate_entry(path, inspected)
    return _bind_child(
        parent_descriptor,
        name,
        path,
        expected=inspected,
    )


def inventory(root: Path) -> OwnershipEntries:
    absolute_root, root_descriptor, root_metadata = _open_approved_root(root)
    entries: list[tuple[Path, os.stat_result]] = []
    seen: set[Path] = set()
    try:
        config_root = absolute_root / "config"
        config_bound = _bind_optional_child(root_descriptor, "config", config_root)
        if config_bound is not None:
            config_descriptor, config_metadata = config_bound
            try:
                if not stat.S_ISDIR(config_metadata.st_mode):
                    raise ValueError(f"runtime root is not a directory: {config_root}")
                _append_entry(entries, seen, config_root, config_metadata)
                for name in APP_CONFIG_PATHS:
                    candidate = config_root / name
                    candidate_bound = _bind_optional_child(config_descriptor, name, candidate)
                    if candidate_bound is None:
                        continue
                    candidate_descriptor, candidate_metadata = candidate_bound
                    try:
                        if name in APP_CONFIG_DIR_PATHS:
                            if not stat.S_ISDIR(candidate_metadata.st_mode):
                                raise ValueError(f"config directory is not a directory: {candidate}")
                            _append_tree(
                                entries,
                                seen,
                                candidate,
                                candidate_descriptor,
                                candidate_metadata,
                            )
                        else:
                            if not stat.S_ISREG(candidate_metadata.st_mode):
                                raise ValueError(f"config artifact is not a regular file: {candidate}")
                            _append_entry(entries, seen, candidate, candidate_metadata)
                    finally:
                        _close_descriptor(candidate_descriptor)
            finally:
                _close_descriptor(config_descriptor)

        for name in APP_RECURSIVE_ROOTS:
            runtime_root = absolute_root / name
            runtime_bound = _bind_optional_child(root_descriptor, name, runtime_root)
            if runtime_bound is None:
                continue
            runtime_descriptor, runtime_metadata = runtime_bound
            try:
                _append_tree(
                    entries,
                    seen,
                    runtime_root,
                    runtime_descriptor,
                    runtime_metadata,
                )
            finally:
                _close_descriptor(runtime_descriptor)
    finally:
        _close_descriptor(root_descriptor)
    return OwnershipEntries(absolute_root, root_metadata, entries)


def _target_mode(relative: Path, metadata: os.stat_result) -> int:
    if stat.S_ISDIR(metadata.st_mode):
        return APP_DIR_MODE
    if relative.parts[:2] == ("config", "ssh"):
        return SSH_FILE_MODE
    return APP_FILE_MODE


def _would_stop(sig: int) -> bool:
    # A background shell or nohup may have deliberately ignored a signal.
    return signal.getsignal(sig) in (signal.SIG_DFL, signal.default_int_handler)


def _restore_changed(
    changed: list[tuple[int, Path, os.stat_result]],
) -> list[tuple[Path, Exception]]:
    rollback_failures: list[tuple[Path, Exception]] = []
    previous_handler = None
    in_main_thread = threading.current_thread() is threading.main_thread()
    if in_main_thread and _would_stop(signal.SIGINT):
        previous_handler = signal.signal(signal.SIGINT, lambda _signum, _frame: None)
    try:
        for descriptor, path, metadata in reversed(changed):
            try:
                os.fchown(descriptor, metadata.st_uid, metadata.st_gid)
                os.fchmod(descriptor, stat.S_IMODE(metadata.st_mode))
            except Exception as exc:  # pragma: no cover - catastrophic host failure
                rollback_failures.append((path, exc))
    finally:
        if previous_handler is not None:
            signal.signal(signal.SIGINT, previous_handler)
    return rollback_failures


def _close_opened_descriptors(opened: list[tuple[int, Path, os.stat_result]]) -> None:
    close_failures: list[Exception] = []
    for descriptor, _, _ in reversed(opened):
        try:
            os.close(descriptor)
        except Exception as exc:
            close_failures.append(exc)
    if close_failures:
        raise RuntimeError("runtime descriptor cleanup failed") from close_failures[0]


def apply_ownership(
    entries: OwnershipEntries,
    *,
    uid: int,
    gid: int,
    check_interrupt: Callable[[], None] | None = None,
) -> None:
    import resource

    if not isinstance(entries, OwnershipEntries):
        raise TypeError("ownership entries must come from descriptor-bound inventory")
    descriptor_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    required_descriptors = len(entries) + 1
    if descriptor_limit != resource.RLIM_INFINITY and required_descriptors > max(
        descriptor_limit - DESCRIPTOR_RESERVE,
        0,
    ):
        raise ValueError("runtime ownership apply exceeds the available descriptor budget")

    root, root_descriptor, current_root_metadata = _open_approved_root(entries.root)
    if not _same_inode(current_root_metadata, entries.root_metadata):
        _close_descriptor(root_descriptor)
        raise ValueError(f"deployment root changed during ownership migration: {root}")

    opened: list[tuple[int, Path, os.stat_result]] = [
        (root_descriptor, root, current_root_metadata)
    ]
    descriptors_by_relative_path = {Path(): root_descriptor}
    changed: list[tuple[int, Path, os.stat_result]] = []
    try:
        for path, expected in entries:
            relative = path.relative_to(root)
            if not relative.parts or relative.parts[0] not in {
                "config",
                *APP_RECURSIVE_ROOTS,
            }:
                raise ValueError(f"runtime entry is outside approved roots: {path}")
            try:
                parent_descriptor = descriptors_by_relative_path[relative.parent]
            except KeyError as exc:
                raise ValueError(f"runtime entry parent was not descriptor-bound: {path}") from exc
            descriptor, metadata = _bind_child(
                parent_descriptor,
                relative.name,
                path,
                expected=expected,
            )
            opened.append((descriptor, path, metadata))
            if stat.S_ISDIR(metadata.st_mode):
                descriptors_by_relative_path[relative] = descriptor

        for descriptor, path, metadata in opened[1:]:
            current = os.fstat(descriptor)
            _validate_entry(path, current)
            if not _same_inode(current, metadata):
                raise ValueError(f"runtime descriptor changed before ownership migration: {path}")

        try:
            if check_interrupt:
                check_interrupt()
            for descriptor, path, metadata in opened[1:]:
                desired_mode = _target_mode(path.relative_to(root), metadata)
                if (
                    metadata.st_uid == uid
                    and metadata.st_gid == gid
                    and stat.S_IMODE(metadata.st_mode) == desired_mode
                ):
                    continue
                changed.append((descriptor, path, metadata))
                os.fchown(descriptor, uid, gid)
                os.fchmod(descriptor, desired_mode)
                if check_interrupt:
                    check_interrupt()
        except BaseException as apply_error:
            rollback_failures = _restore_changed(changed)
            if rollback_failures:
                failed_paths = ", ".join(str(path) for path, _ in rollback_failures)
                if isinstance(apply_error, KeyboardInterrupt):
                    raise KeyboardInterrupt(
                        f"ownership migration interrupted and rollback was incomplete; could not restore: {failed_paths}"
                    ) from rollback_failures[0][1]
                raise RuntimeError(
                    f"ownership migration failed and rollback was incomplete; could not restore: {failed_paths}"
                ) from rollback_failures[0][1]
            if isinstance(apply_error, KeyboardInterrupt):
                raise KeyboardInterrupt("all changes to runtime files and folders were restored") from apply_error
            raise
    finally:
        _close_opened_descriptors(opened)


class WriterFenceBusy(RuntimeError):
    """A fenced writer holds the deployment writer fence."""


@contextlib.contextmanager
def writer_fence(root: Path, *, gid: int | None = None) -> Iterator[os.stat_result]:
    """Hold ROOT/writer-fence exclusively, or refuse at once (#884).

    Fenced containers hold a shared flock on the same directory for their whole
    life, so success proves none is running and keeps new ones waiting until
    this context exits. Yields the fenced deployment root's metadata.
    """
    import fcntl

    if os.mkdir not in os.supports_dir_fd:
        raise RuntimeError("descriptor-relative writer fence creation is unsupported on this platform")
    absolute_root, root_descriptor, root_metadata = _open_approved_root(root)
    fence_path = absolute_root / WRITER_FENCE_NAME
    try:
        try:
            os.mkdir(WRITER_FENCE_NAME, WRITER_FENCE_MODE, dir_fd=root_descriptor)
        except FileExistsError:
            pass
        fence_descriptor, _ = _bind_child(
            root_descriptor,
            WRITER_FENCE_NAME,
            fence_path,
            directory_only=True,
            check_stale=False,
        )
    finally:
        _close_descriptor(root_descriptor)
    try:
        try:
            fcntl.flock(fence_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WriterFenceBusy(
                f"a fenced writer holds {fence_path}; stop the Compose services "
                "(COMPOSE_PROFILES='*' docker compose down) and any host job holding the fence, then retry"
            ) from exc
        fence_stat = os.fstat(fence_descriptor)
        if stat.S_IMODE(fence_stat.st_mode) != WRITER_FENCE_MODE:
            # Keep host access restricted to owner + container group (0o750), never world-openable.
            os.fchmod(fence_descriptor, WRITER_FENCE_MODE)
        if gid is not None and fence_stat.st_gid != gid:
            os.fchown(fence_descriptor, -1, gid)
        yield root_metadata
    finally:
        _close_descriptor(fence_descriptor)


def apply_with_writer_fence(
    root: Path, *, uid: int, gid: int, check_interrupt: Callable[[], None] | None = None,
) -> OwnershipEntries:
    """Inventory and apply ownership inside one exclusive writer-fence window."""
    with writer_fence(root, gid=gid) as fenced_root:
        entries = inventory(root)
        if not _same_inode(entries.root_metadata, fenced_root):
            raise ValueError(f"deployment root changed after the writer fence was taken: {entries.root}")
        apply_ownership(entries, uid=uid, gid=gid, check_interrupt=check_interrupt)
    return entries


@contextlib.contextmanager
def _apply_signals(received: list[int]) -> Iterator[Callable[[], None]]:
    # The CLI is single threaded. Keep signals blocked through rollback and
    # fence release; raise only where the undo list and descriptors are intact.
    stops = {sig for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM) if _would_stop(sig)}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, stops)
    watched = stops - previous
    handlers = {}

    def remember(signum, _frame=None):
        if not received:
            received.append(signum)

    def check() -> None:
        pending = signal.sigpending() & watched
        if pending:
            remember(min(pending))
        if received:
            raise KeyboardInterrupt

    try:
        for sig in watched:
            handlers[sig] = signal.signal(sig, remember)
        yield check
    finally:
        # Deliver pending signals to the non-raising handler, including a
        # second Ctrl-C or a stop that arrived after the last change.
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def main() -> int:
    args = parse_args()
    try:
        _require_descriptor_support()
        if any(not hasattr(os, name) for name in ("geteuid", "fchown", "fchmod")):
            raise RuntimeError("POSIX identity and ownership APIs are unavailable")
        # Delay the POSIX-only import until argparse has handled --help.
        import resource  # noqa: F401
    except (ImportError, RuntimeError) as exc:
        print(
            f"unsupported on this platform: {exc}; run this helper on the POSIX deployment host "
            "with ownership and descriptor support, not inside the application container.",
            file=sys.stderr,
        )
        return 1
    received: list[int] = []
    completed = False
    try:
        if args.apply:
            if os.geteuid() != 0:
                raise PermissionError("--apply requires root so rollback can restore every original owner")
            try:
                with _apply_signals(received) as check:
                    entries = apply_with_writer_fence(args.root, uid=args.uid, gid=args.gid, check_interrupt=check)
                    completed = True
                if received:
                    raise KeyboardInterrupt
            except WriterFenceBusy as exc:
                print(f"writer fence busy: {exc}", file=sys.stderr)
                return 1
        else:
            entries = inventory(args.root)
    except KeyboardInterrupt as exc:
        detail = str(exc).strip()
        if args.apply:
            if completed:
                detail = "ownership and mode changes completed"
            elif not detail:
                detail = "no runtime files or folders changed"
            detail += (
                ". The writer-fence folder may remain prepared. Keep writers stopped, check any listed paths "
                "and rerun the same --apply command to finish or verify the change."
            )
        try:
            print(f"interrupted: {detail}" if detail else "interrupted", file=sys.stderr, flush=True)
        except OSError:
            # A disconnected terminal can fail again on Python's final flush,
            # replacing the signal exit status with 120.
            with contextlib.suppress(OSError):
                sys.stderr.close()
        return 128 + (received[0] if received else signal.SIGINT)
    print(f"preflight=ok entries={len(entries)} apply={str(args.apply).lower()} uid={args.uid} gid={args.gid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
