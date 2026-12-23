from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError
from admin_service.services.esxi_host_prep import ESXiHostPrepService, HostPrepStagingQuotaError
from app.models.domain import ESXiHostPrepInstallRequest
from app.services.ssh_probe import SSHCommandResult

# The host-prep executable check, matched verbatim by FakeClient.
STORCLI_PATH_CHECK = (
    "if [ -f /opt/lsi/storcli64/storcli64 ] && [ -x /opt/lsi/storcli64/storcli64 ]; then "
    "printf 'executable\\n'; "
    "elif [ -f /opt/storcli/bin/storcli64 ] && [ -x /opt/storcli/bin/storcli64 ]; then "
    "printf 'executable\\n'; "
    "elif [ -d /opt/lsi/storcli64 ] && [ -r /opt/lsi/storcli64 ] && [ -x /opt/lsi/storcli64 ]; then "
    "printf 'absent\\n'; else exit 1; fi"
)


class FakeChannel:
    """A finished command: both outputs are waiting and, unless ``exit_code`` is None, so is the status."""

    eof_received = True

    def __init__(self, exit_code: int | None, stdout: str = "", stderr: str = "") -> None:
        self._exit_code = exit_code
        self._output = {"out": stdout.encode("utf-8"), "err": stderr.encode("utf-8")}
        self.closed = False

    def _take(self, stream: str, size: int) -> bytes:
        data, self._output[stream] = self._output[stream][:size], self._output[stream][size:]
        return data

    def recv_ready(self) -> bool:
        return bool(self._output["out"])

    def recv(self, size: int) -> bytes:
        return self._take("out", size)

    def recv_stderr_ready(self) -> bool:
        return bool(self._output["err"])

    def recv_stderr(self, size: int) -> bytes:
        return self._take("err", size)

    def exit_status_ready(self) -> bool:
        return self._exit_code is not None

    def recv_exit_status(self) -> int:
        assert self._exit_code is not None, "recv_exit_status() waits forever without a status"
        return self._exit_code

    def close(self) -> None:
        self.closed = True


class FakeStream:
    def __init__(self, channel: FakeChannel) -> None:
        self.channel = channel

    def close(self) -> None:
        return None


class FakeStdin:
    def close(self) -> None:
        return None


class FakeSFTP:
    def __init__(self, *, put_error: Exception | None = None) -> None:
        self.uploads: list[tuple[str, str]] = []
        self.put_error = put_error

    def put(self, local_path: str, remote_path: str) -> None:
        self.uploads.append((local_path, remote_path))
        if self.put_error is not None:
            raise self.put_error

    def __enter__(self) -> "FakeSFTP":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class FakeClient:
    def __init__(
        self,
        command_results: dict[str, tuple[int | None, str, str]],
        *,
        open_sftp_error: Exception | None = None,
        put_error: Exception | None = None,
        command_errors: dict[str, Exception] | None = None,
        block_command: str | None = None,
        block_entered: threading.Event | None = None,
        block_release: threading.Event | None = None,
    ) -> None:
        self.command_results = command_results
        self.commands: list[str] = []
        self.sftp = FakeSFTP(put_error=put_error)
        self.open_sftp_error = open_sftp_error
        self.command_errors = dict(command_errors or {})
        self.block_command = block_command
        self.block_entered = block_entered
        self.block_release = block_release
        self.channels: list[FakeChannel] = []
        self.transport = FakeChannel(None)

    def get_transport(self) -> FakeChannel:
        return self.transport

    def open_sftp(self) -> FakeSFTP:
        if self.open_sftp_error is not None:
            raise self.open_sftp_error
        return self.sftp

    def exec_command(self, command: str, timeout: int):
        self.commands.append(command)
        if command in self.command_errors:
            raise self.command_errors[command]
        if command == self.block_command:
            assert self.block_entered is not None
            assert self.block_release is not None
            self.block_entered.set()
            if not self.block_release.wait(timeout=5):
                raise AssertionError("Timed out waiting to release blocked test command")
        exit_code, stdout, stderr = self.command_results.get(command, (0, "", ""))
        self.channels.append(FakeChannel(exit_code, stdout, stderr))
        stream = FakeStream(self.channels[-1])
        return FakeStdin(), stream, stream

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class FakeProbe:
    next_client: FakeClient | None = None
    last_config = None

    def __init__(self, config) -> None:
        type(self).last_config = config

    def open_client(self) -> FakeClient:
        if type(self).next_client is None:
            raise AssertionError("FakeProbe.next_client must be set before open_client()")
        return type(self).next_client


class ESXiHostPrepServiceTests(unittest.TestCase):
    @staticmethod
    def _set_created_at(staged: dict[str, object], created_at: datetime) -> Path:
        package_dir = Path(str(staged["staged_path"])).parent
        meta_path = package_dir / "meta.json"
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        metadata["created_at"] = created_at.isoformat()
        meta_path.write_text(json.dumps(metadata), encoding="utf-8")
        return package_dir

    def test_prune_removes_stale_owned_package_at_ttl_boundary(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("BCM-vmware-storcli64.zip", b"payload")
            package_dir = self._set_created_at(staged, now - timedelta(seconds=3600))

            summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 1, "skipped": 0, "failed": 0, "limited": False},
            )
            self.assertFalse(package_dir.exists())

    def test_prune_keeps_fresh_owned_package(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("BCM-vmware-storcli64.zip", b"payload")
            package_dir = self._set_created_at(
                staged,
                now - timedelta(seconds=3599),
            )

            summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 0, "skipped": 1, "failed": 0, "limited": False},
            )
            self.assertTrue(package_dir.is_dir())

    def test_zero_ttl_disables_pruning(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=0,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("BCM-vmware-storcli64.zip", b"payload")
            package_dir = self._set_created_at(staged, now - timedelta(days=365))

            summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 0, "skipped": 0, "failed": 0, "limited": False},
            )
            self.assertTrue(package_dir.is_dir())

    def test_prune_does_not_follow_package_directory_symlink(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            tempfile.TemporaryDirectory() as external_dir,
        ):
            external_service = ESXiHostPrepService(
                external_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            external_package = external_service.stage_package("vendor.vib", b"outside")
            external_package_dir = self._set_created_at(
                external_package,
                now - timedelta(days=2),
            )
            staging_root = Path(temp_dir)
            (staging_root / external_package_dir.name).symlink_to(
                external_package_dir,
                target_is_directory=True,
            )
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )

            summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 0, "skipped": 1, "failed": 0, "limited": False},
            )
            self.assertTrue(external_package_dir.is_dir())
            self.assertEqual(
                Path(str(external_package["staged_path"])).read_bytes(),
                b"outside",
            )

    def test_prune_does_not_follow_symlinked_staging_root(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            external_root = base / "external"
            external_service = ESXiHostPrepService(
                str(external_root),
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            external_package = external_service.stage_package("vendor.vib", b"outside")
            external_package_dir = self._set_created_at(
                external_package,
                now - timedelta(days=2),
            )
            root_link = base / "configured-root"
            root_link.symlink_to(external_root, target_is_directory=True)
            service = ESXiHostPrepService(
                str(root_link),
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )

            summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 0, "skipped": 0, "failed": 1, "limited": False},
            )
            self.assertTrue(external_package_dir.is_dir())
            self.assertEqual(
                Path(str(external_package["staged_path"])).read_bytes(),
                b"outside",
            )

    def test_prune_rejects_symlinked_metadata_in_owned_directory(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("vendor.vib", b"payload")
            package_dir = self._set_created_at(staged, now - timedelta(days=2))
            meta_path = package_dir / "meta.json"
            external_meta = Path(temp_dir).parent / f"{package_dir.name}-meta.json"
            external_meta.write_bytes(meta_path.read_bytes())
            meta_path.unlink()
            meta_path.symlink_to(external_meta)
            self.addCleanup(external_meta.unlink, missing_ok=True)

            summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 0, "skipped": 1, "failed": 0, "limited": False},
            )
            self.assertTrue(package_dir.is_dir())
            self.assertTrue(meta_path.is_symlink())
            self.assertTrue(external_meta.is_file())

    def test_prune_rejects_symlinked_package_file(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("vendor.vib", b"payload")
            package_dir = self._set_created_at(staged, now - timedelta(days=2))
            package_path = Path(str(staged["staged_path"]))
            external_package = Path(temp_dir).parent / f"{package_dir.name}-vendor.vib"
            external_package.write_bytes(package_path.read_bytes())
            package_path.unlink()
            package_path.symlink_to(external_package)
            self.addCleanup(external_package.unlink, missing_ok=True)

            summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 0, "skipped": 1, "failed": 0, "limited": False},
            )
            self.assertTrue(package_dir.is_dir())
            self.assertTrue(package_path.is_symlink())
            self.assertEqual(external_package.read_bytes(), b"payload")

    def test_prune_preserves_owned_directory_with_unrelated_file(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("vendor.vib", b"payload")
            package_dir = self._set_created_at(staged, now - timedelta(days=2))
            unrelated_path = package_dir / "operator-note.txt"
            unrelated_path.write_text("preserve me", encoding="utf-8")

            summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 0, "skipped": 1, "failed": 0, "limited": False},
            )
            self.assertEqual(service.list_staged_packages(), [])
            with self.assertRaises(ValueError):
                service.get_staged_package(staged["token"])
            with self.assertRaises(HostPrepStagingQuotaError):
                service.stage_package("another.vib", b"payload")
            self.assertEqual(unrelated_path.read_text(encoding="utf-8"), "preserve me")
            self.assertTrue(Path(str(staged["staged_path"])).is_file())

    def test_prune_preserves_unowned_lookalike_directory(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("vendor.vib", b"payload")
            package_dir = self._set_created_at(staged, now - timedelta(days=2))
            lookalike_dir = Path(temp_dir) / "operator-files"
            package_dir.rename(lookalike_dir)

            summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 0, "skipped": 1, "failed": 0, "limited": False},
            )
            self.assertEqual((lookalike_dir / "vendor.vib").read_bytes(), b"payload")

    def test_prune_keeps_package_while_install_is_active(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("vendor.vib", b"payload")
            package_dir = self._set_created_at(staged, now - timedelta(days=2))
            remote_path = f"/tmp/truenas-jbod-ui-{staged['token'][:12]}-vendor.vib"
            install_command = f"esxcli software vib install -v {remote_path} --no-sig-check"
            install_entered = threading.Event()
            install_release = threading.Event()
            FakeProbe.next_client = FakeClient(
                {},
                block_command=install_command,
                block_entered=install_entered,
                block_release=install_release,
            )
            install_errors: list[BaseException] = []

            def run_install() -> None:
                try:
                    service.install_package(
                        ESXiHostPrepInstallRequest(
                            host="192.0.2.10",
                            user="root",
                            password="synthetic",
                            upload_token=str(staged["token"]),
                        )
                    )
                except BaseException as exc:
                    install_errors.append(exc)

            install_thread = threading.Thread(target=run_install)
            install_thread.start()
            self.assertTrue(install_entered.wait(timeout=5))
            try:
                summary = service.prune_stale_packages(now=now)
                self.assertEqual(
                    summary,
                    {"removed": 0, "skipped": 1, "failed": 0, "limited": False},
                )
                self.assertTrue(package_dir.is_dir())
            finally:
                install_release.set()
                install_thread.join(timeout=5)

            self.assertFalse(install_thread.is_alive())
            self.assertEqual(install_errors, [])

    def test_prune_limits_candidates_per_run(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            package_dirs = []
            for filename in ("first.vib", "second.vib"):
                staged = service.stage_package(filename, b"payload")
                package_dirs.append(
                    self._set_created_at(staged, now - timedelta(days=2))
                )

            with patch(
                "admin_service.services.esxi_host_prep.MAX_PRUNE_ENTRIES",
                1,
                create=True,
            ):
                summary = service.prune_stale_packages(now=now)

            self.assertEqual(summary["removed"], 1)
            self.assertTrue(summary["limited"])
            self.assertEqual(sum(package_dir.is_dir() for package_dir in package_dirs), 1)

    def test_prune_reports_cleanup_failure_without_stopping_the_run(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("vendor.vib", b"payload")
            package_dir = self._set_created_at(staged, now - timedelta(days=2))

            with patch.object(
                service,
                "_delete_owned_package",
                side_effect=OSError("synthetic cleanup failure"),
                create=True,
            ):
                summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 0, "skipped": 0, "failed": 1, "limited": False},
            )
            self.assertTrue(package_dir.is_dir())

    def test_stage_package_rejects_unsupported_extension(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)

            with self.assertRaisesRegex(ValueError, r"\.zip offline bundles and \.vib"):
                service.stage_package("storcli.txt", b"not valid")

    def test_stage_package_records_metadata_and_lists_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)

            staged = service.stage_package("BCM-vmware-storcli64.zip", b"payload")
            packages = service.list_staged_packages()

            self.assertEqual(staged["filename"], "BCM-vmware-storcli64.zip")
            self.assertEqual(staged["extension"], ".zip")
            self.assertEqual(staged["install_mode"], "component_bundle")
            self.assertEqual(staged["size_bytes"], 7)
            self.assertTrue(Path(staged["staged_path"]).exists())
            self.assertEqual(len(packages), 1)
            self.assertEqual(packages[0]["token"], staged["token"])

    def test_stage_package_accepts_exact_package_count_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=2,
                max_staged_bytes=100,
                probe_factory=FakeProbe,
            )

            service.stage_package("first.vib", b"one")
            service.stage_package("second.vib", b"two")

            with self.assertRaisesRegex(
                ValueError,
                r"^ESXi host-prep staging capacity is unavailable\.$",
            ):
                service.stage_package("third.vib", b"three")

    def test_stage_package_accepts_exact_aggregate_byte_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=3,
                max_staged_bytes=7,
                probe_factory=FakeProbe,
            )

            service.stage_package("first.vib", b"one")
            service.stage_package("second.vib", b"four")

            with self.assertRaisesRegex(
                ValueError,
                r"^ESXi host-prep staging capacity is unavailable\.$",
            ):
                service.stage_package("third.vib", b"x")

    def test_stage_reservation_rejects_excess_before_spool_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=1,
                max_staged_bytes=7,
                probe_factory=FakeProbe,
            )

            with service.reserve_stage_upload(7) as reservation:
                self.assertEqual(reservation.max_bytes, 7)
                with self.assertRaisesRegex(
                    ValueError,
                    r"^ESXi host-prep staging capacity is unavailable\.$",
                ):
                    with service.reserve_stage_upload(1):
                        self.fail("A second reservation must not be admitted")

    def test_pending_upload_workspace_is_charged_by_its_reservation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=2,
                max_staged_bytes=7,
                probe_factory=FakeProbe,
            )

            with service.reserve_stage_upload(3) as first:
                workspace = Path(
                    tempfile.mkdtemp(prefix=first.workspace_prefix, dir=temp_dir)
                )
                (workspace / "bundle.archive").write_bytes(b"one")
                with service.reserve_stage_upload(4) as second:
                    staged = service.stage_reserved_package(
                        second,
                        "second.vib",
                        b"four",
                    )
                (workspace / "bundle.archive").unlink()
                workspace.rmdir()

            self.assertEqual(staged["size_bytes"], 4)

    def test_concurrent_stage_admission_reserves_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=1,
                max_staged_bytes=7,
                probe_factory=FakeProbe,
            )
            write_entered = threading.Event()
            write_release = threading.Event()
            first_errors: list[BaseException] = []
            real_write_bytes = Path.write_bytes

            def blocking_write(path: Path, content: bytes) -> int:
                write_entered.set()
                if not write_release.wait(timeout=5):
                    raise AssertionError("Timed out waiting to release staged write")
                return real_write_bytes(path, content)

            def stage_first() -> None:
                try:
                    service.stage_package("first.vib", b"payload")
                except BaseException as exc:
                    first_errors.append(exc)

            with patch.object(Path, "write_bytes", blocking_write):
                first_thread = threading.Thread(target=stage_first)
                first_thread.start()
                self.assertTrue(write_entered.wait(timeout=5))
                try:
                    with self.assertRaisesRegex(
                        ValueError,
                        r"^ESXi host-prep staging capacity is unavailable\.$",
                    ):
                        service.stage_package("second.vib", b"payload")
                finally:
                    write_release.set()
                    first_thread.join(timeout=5)

            self.assertFalse(first_thread.is_alive())
            self.assertEqual(first_errors, [])
            self.assertEqual(len(service.list_staged_packages()), 1)

    def test_restart_accounts_for_existing_owned_staged_packages(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            first_service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=1,
                max_staged_bytes=7,
                probe_factory=FakeProbe,
            )
            first_service.stage_package("first.vib", b"payload")

            restarted_service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=1,
                max_staged_bytes=7,
                probe_factory=FakeProbe,
            )

            with self.assertRaisesRegex(
                ValueError,
                r"^ESXi host-prep staging capacity is unavailable\.$",
            ):
                restarted_service.stage_package("second.vib", b"payload")

    def test_failed_stage_write_releases_reservation_and_removes_partial_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=1,
                max_staged_bytes=7,
                probe_factory=FakeProbe,
            )

            def partial_write(path: Path, content: bytes) -> int:
                with path.open("wb") as output:
                    output.write(content[:3])
                raise OSError("synthetic write failure")

            with patch.object(Path, "write_bytes", partial_write):
                with self.assertRaisesRegex(OSError, "synthetic write failure"):
                    service.stage_package("failed.vib", b"payload")

            self.assertEqual(list(Path(temp_dir).iterdir()), [])
            staged = service.stage_package("retry.vib", b"payload")
            self.assertEqual(staged["size_bytes"], 7)

    def test_prune_releases_aggregate_capacity(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                max_staged_packages=1,
                max_staged_bytes=7,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("stale.vib", b"payload")
            self._set_created_at(staged, now - timedelta(seconds=3600))

            self.assertEqual(service.prune_stale_packages(now=now)["removed"], 1)
            replacement = service.stage_package("fresh.vib", b"payload")

            self.assertEqual(replacement["size_bytes"], 7)

    def test_install_cleanup_releases_aggregate_capacity(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=1,
                max_staged_bytes=7,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("installed.vib", b"payload")
            payload = ESXiHostPrepInstallRequest(
                host="192.0.2.48",
                user="root",
                password="synthetic",
                upload_token=str(staged["token"]),
            )

            with patch.object(service, "_install_package", return_value={"ok": True}):
                service.install_package(payload)
            replacement = service.stage_package("fresh.vib", b"payload")

            self.assertEqual(replacement["size_bytes"], 7)

    def test_unaccountable_entry_fails_closed_without_deleting_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            unaccountable = Path(temp_dir) / "operator-note.txt"
            unaccountable.write_text("preserve me", encoding="utf-8")
            service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=2,
                max_staged_bytes=100,
                probe_factory=FakeProbe,
            )

            with self.assertRaisesRegex(
                ValueError,
                r"^ESXi host-prep staging capacity is unavailable\.$",
            ):
                service.stage_package("blocked.vib", b"payload")

            self.assertEqual(unaccountable.read_text(encoding="utf-8"), "preserve me")

    def test_symlink_entry_fails_closed_without_following_or_deleting_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, tempfile.TemporaryDirectory() as external_dir:
            external_file = Path(external_dir) / "outside.vib"
            external_file.write_bytes(b"outside")
            staged_link = Path(temp_dir) / ("a" * 32)
            staged_link.symlink_to(external_file)
            service = ESXiHostPrepService(
                temp_dir,
                max_staged_packages=2,
                max_staged_bytes=100,
                probe_factory=FakeProbe,
            )

            with self.assertRaisesRegex(
                ValueError,
                r"^ESXi host-prep staging capacity is unavailable\.$",
            ):
                service.stage_package("blocked.vib", b"payload")

            self.assertTrue(staged_link.is_symlink())
            self.assertEqual(external_file.read_bytes(), b"outside")

    def test_install_package_uses_component_apply_for_zip_and_reports_zero_visible_controller(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)
            staged = service.stage_package("BCM-vmware-storcli64.zip", b"payload")
            remote_path = f"/tmp/truenas-jbod-ui-{staged['token'][:12]}-BCM-vmware-storcli64.zip"
            install_command = f"esxcli software component apply -d {remote_path}"
            FakeProbe.next_client = FakeClient(
                {
                    f"rm -f {remote_path}": (0, "", ""),
                    install_command: (0, "Installation Result\nMessage: Operation finished successfully.\n", ""),
                    "esxcli --formatter=csv software component list": (0, 'Name,Version\nBCM-vmware-storcli64,1\n', ""),
                    "esxcli --formatter=csv software vib list": (0, 'Name,Version\nvmware-storcli64,1\n', ""),
                    STORCLI_PATH_CHECK: (0, "executable", ""),
                    "/opt/lsi/storcli64/storcli64 show J": (
                        0,
                        "CLI Version = 007.2705.0000.0000\nNumber of Controllers = 0\n",
                        "",
                    ),
                    "esxcli storage core adapter list": (0, "vmhba0 vmw_ahci\n", ""),
                    "esxcli hardware pci pcipassthru list": (
                        0,
                        "Device ID     Enabled\n------------  -------\n0000:3b:00.0     true\n",
                        "",
                    ),
                    "lspci": (
                        0,
                        "0000:3b:00.0 RAID bus controller: Broadcom MegaRAID SAS Invader Controller [vmhba2]\n",
                        "",
                    ),
                }
            )

            result = service.install_package(
                ESXiHostPrepInstallRequest(
                    host="10.13.37.121",
                    user="root",
                    password="secret",
                    upload_token=staged["token"],
                )
            )

            self.assertTrue(result["ok"])
            self.assertIn(install_command, FakeProbe.next_client.commands)
            self.assertNotIn("install_command", result)
            self.assertEqual(result["remote_path"], remote_path)
            self.assertIn("PCI passthrough", result["detail"])
            self.assertTrue(result["verification"]["summary"]["storcli_installed"])
            self.assertTrue(result["verification"]["summary"]["package_installed"])
            self.assertTrue(result["verification"]["summary"]["executable_available"])
            self.assertFalse(result["verification"]["summary"]["controller_visible"])
            self.assertEqual(result["verification"]["summary"]["controller_count"], 0)
            self.assertEqual(
                result["verification"]["summary"]["megaraid_passthrough_addresses"],
                ["0000:3b:00.0"],
            )
            self.assertEqual(FakeProbe.last_config.host, "10.13.37.121")
            self.assertEqual(FakeProbe.last_config.password, "secret")
            self.assertEqual(FakeProbe.next_client.sftp.uploads[0][1], remote_path)

    def test_install_package_uses_vib_install_for_vib_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)
            staged = service.stage_package("vmware-storcli64.vib", b"payload")
            package_dir = Path(str(staged["staged_path"])).parent
            remote_path = f"/tmp/truenas-jbod-ui-{staged['token'][:12]}-vmware-storcli64.vib"
            install_command = f"esxcli software vib install -v {remote_path} --no-sig-check"
            FakeProbe.next_client = FakeClient(
                {
                    f"rm -f {remote_path}": (0, "", ""),
                    install_command: (0, "Message: Operation finished successfully.\n", ""),
                    "esxcli --formatter=csv software component list": (0, "", ""),
                    "esxcli --formatter=csv software vib list": (0, 'Name,Version\nvmware-storcli64,1\n', ""),
                    STORCLI_PATH_CHECK: (0, "executable", ""),
                    "/opt/lsi/storcli64/storcli64 show J": (0, "Number of Controllers = 1\n", ""),
                    "esxcli storage core adapter list": (0, "vmhba2 lsi_mr3\n", ""),
                    "esxcli hardware pci pcipassthru list": (0, "", ""),
                    "lspci": (0, "", ""),
                }
            )

            result = service.install_package(
                ESXiHostPrepInstallRequest(
                    host="10.13.37.121",
                    user="root",
                    password="secret",
                    upload_token=staged["token"],
                )
            )

            self.assertTrue(result["ok"])
            self.assertIn(install_command, FakeProbe.next_client.commands)
            self.assertNotIn("install_command", result)
            self.assertTrue(result["verification"]["summary"]["controller_visible"])
            self.assertEqual(result["verification"]["summary"]["controller_count"], 1)
            self.assertFalse(package_dir.exists())

    def test_install_package_raises_readable_error_when_remote_upload_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)
            staged = service.stage_package("BCM-vmware-storcli64.zip", b"payload")
            package_dir = Path(str(staged["staged_path"])).parent
            remote_path = f"/tmp/truenas-jbod-ui-{staged['token'][:12]}-BCM-vmware-storcli64.zip"
            FakeProbe.next_client = FakeClient(
                {
                    f"rm -f {remote_path}": (0, "", ""),
                },
                put_error=OSError("Permission denied"),
            )

            with self.assertRaisesRegex(ValueError, r"not a simple existing-file conflict"):
                service.install_package(
                    ESXiHostPrepInstallRequest(
                        host="10.13.37.121",
                        user="root",
                        password="secret",
                        upload_token=staged["token"],
                    )
                )
            self.assertFalse(package_dir.exists())

    def test_open_sftp_failure_does_not_repeat_pre_upload_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)
            staged = service.stage_package("BCM-vmware-storcli64.zip", b"payload")
            package_dir = Path(str(staged["staged_path"])).parent
            remote_path = f"/tmp/truenas-jbod-ui-{staged['token'][:12]}-BCM-vmware-storcli64.zip"
            payload = ESXiHostPrepInstallRequest(
                host="192.0.2.47",
                user="root",
                password="synthetic",
                timeout_seconds=15,
                upload_token=staged["token"],
            )
            FakeProbe.next_client = FakeClient(
                {},
                open_sftp_error=OSError("unable to start sftp subsystem"),
            )
            pre_upload_cleanup = SSHCommandResult(
                command="bounded pre-upload cleanup",
                ok=True,
                stdout="",
                stderr="",
                exit_code=0,
            )

            with patch.object(
                service,
                "_run_remote_command",
                return_value=pre_upload_cleanup,
            ) as run_remote_command:
                with self.assertRaisesRegex(
                    ValueError,
                    r"upload_package: ssh_transport_failed; exit unknown\.",
                ):
                    service.install_package(payload)

            self.assertEqual(run_remote_command.call_count, 1)
            self.assertEqual(
                run_remote_command.call_args.args,
                (FakeProbe.next_client, f"rm -f {remote_path}", payload.timeout_seconds),
            )
            self.assertEqual(FakeProbe.next_client.sftp.uploads, [])
            self.assertFalse(package_dir.exists())

    def test_partial_sftp_upload_failure_is_cleaned_without_masking_upload_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)
            staged = service.stage_package("BCM-vmware-storcli64.zip", b"payload")
            package_dir = Path(str(staged["staged_path"])).parent
            remote_path = f"/tmp/truenas-jbod-ui-{staged['token'][:12]}-BCM-vmware-storcli64.zip"
            payload = ESXiHostPrepInstallRequest(
                host="192.0.2.46",
                user="root",
                password="synthetic",
                timeout_seconds=15,
                upload_token=staged["token"],
            )
            FakeProbe.next_client = FakeClient(
                {},
                put_error=OSError("partial upload failed"),
            )
            pre_upload_cleanup = SSHCommandResult(
                command="bounded pre-upload cleanup",
                ok=True,
                stdout="",
                stderr="",
                exit_code=0,
            )

            with patch.object(
                service,
                "_run_remote_command",
                side_effect=[
                    pre_upload_cleanup,
                    RuntimeError("post-upload cleanup failed"),
                ],
            ) as run_remote_command:
                with self.assertRaisesRegex(
                    ValueError,
                    r"upload_package: ssh_transport_failed; exit unknown\.",
                ):
                    service.install_package(payload)

            self.assertEqual(run_remote_command.call_count, 2)
            self.assertEqual(
                run_remote_command.call_args_list[1].args,
                (FakeProbe.next_client, f"rm -f {remote_path}", payload.timeout_seconds),
            )
            self.assertEqual(
                FakeProbe.next_client.sftp.uploads,
                [(str(staged["staged_path"]), remote_path)],
            )
            self.assertFalse(package_dir.exists())

    def test_install_package_raises_readable_error_when_remote_command_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)
            staged = service.stage_package("BCM-vmware-storcli64.zip", b"payload")
            remote_path = f"/tmp/truenas-jbod-ui-{staged['token'][:12]}-BCM-vmware-storcli64.zip"
            FakeProbe.next_client = FakeClient(
                {}, command_errors={f"rm -f {remote_path}": TimeoutError("timed out")},
            )

            with self.assertRaisesRegex(ValueError, r"^Unable to clear the previous ESXi temp file before upload: timeout"):
                service.install_package(
                    ESXiHostPrepInstallRequest(
                        host="10.13.37.122",
                        user="root",
                        password="secret",
                        timeout_seconds=15,
                        upload_token=staged["token"],
                    )
                )

    def test_install_timeout_preserves_error_when_remote_cleanup_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)
            staged = service.stage_package("BCM-vmware-storcli64.zip", b"payload")
            package_dir = Path(str(staged["staged_path"])).parent
            remote_path = f"/tmp/truenas-jbod-ui-{staged['token'][:12]}-BCM-vmware-storcli64.zip"
            payload = ESXiHostPrepInstallRequest(
                host="192.0.2.44",
                user="root",
                password="sensitive-password",
                timeout_seconds=15,
                upload_token=staged["token"],
            )
            FakeProbe.next_client = FakeClient({})
            pre_upload_cleanup = SSHCommandResult(
                command="bounded pre-upload cleanup",
                ok=True,
                stdout="",
                stderr="",
                exit_code=0,
            )

            with (
                patch.object(
                    service,
                    "_run_remote_command",
                    side_effect=[
                        pre_upload_cleanup,
                        TimeoutError("original install timeout"),
                        RuntimeError(
                            f"cleanup failed host={payload.host} path={remote_path} "
                            "password=sensitive-password"
                        ),
                    ],
                ) as run_remote_command,
                self.assertLogs(
                    "admin_service.services.esxi_host_prep",
                    level="WARNING",
                ) as captured_logs,
            ):
                with self.assertRaisesRegex(
                    ValueError,
                    r"Timed out while installing or verifying .* after 15 seconds",
                ):
                    service.install_package(payload)

            self.assertEqual(run_remote_command.call_count, 3)
            self.assertFalse(package_dir.exists())
            log_text = "\n".join(captured_logs.output)
            self.assertIn("remote cleanup", log_text)
            self.assertNotIn(payload.host, log_text)
            self.assertNotIn(remote_path, log_text)
            self.assertNotIn("sensitive-password", log_text)

    def test_prune_uses_construction_euid_in_host_owned_staging_root(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(
                temp_dir,
                stale_ttl_seconds=3600,
                probe_factory=FakeProbe,
            )
            staged = service.stage_package("vendor.vib", b"payload")
            package_dir = self._set_created_at(staged, now - timedelta(days=2))
            root_stat = service.staging_root.stat()
            root_identity = (root_stat.st_dev, root_stat.st_ino)
            service_uid = os.geteuid()
            host_owner_uid = service_uid + 1
            real_fstat = os.fstat

            def fstat_with_host_owned_root(fd: int) -> os.stat_result:
                observed = real_fstat(fd)
                if (observed.st_dev, observed.st_ino) != root_identity:
                    return observed
                fields = list(observed)
                fields[4] = host_owner_uid
                return os.stat_result(fields)

            with (
                patch(
                    "admin_service.services.esxi_host_prep.os.fstat",
                    side_effect=fstat_with_host_owned_root,
                ),
                patch(
                    "admin_service.services.esxi_host_prep.os.geteuid",
                    return_value=host_owner_uid,
                ),
            ):
                summary = service.prune_stale_packages(now=now)

            self.assertEqual(
                summary,
                {"removed": 1, "skipped": 0, "failed": 0, "limited": False},
            )
            self.assertFalse(package_dir.exists())

    def test_duplicate_install_is_rejected_without_midflight_package_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)
            staged = service.stage_package("vendor.vib", b"payload")
            package_dir = Path(str(staged["staged_path"])).parent
            payload = ESXiHostPrepInstallRequest(
                host="192.0.2.45",
                user="root",
                password="synthetic",
                upload_token=staged["token"],
            )
            first_install_entered = threading.Event()
            first_install_release = threading.Event()
            install_call_lock = threading.Lock()
            install_call_count = 0
            first_install_errors: list[BaseException] = []

            def block_first_install(*_: object, **__: object) -> dict[str, object]:
                nonlocal install_call_count
                with install_call_lock:
                    install_call_count += 1
                    call_number = install_call_count
                if call_number == 1:
                    first_install_entered.set()
                    if not first_install_release.wait(timeout=5):
                        raise AssertionError("Timed out waiting to release first install")
                return {"ok": True}

            def run_first_install() -> None:
                try:
                    service.install_package(payload)
                except BaseException as exc:
                    first_install_errors.append(exc)

            with patch.object(service, "_install_package", side_effect=block_first_install):
                first_install_thread = threading.Thread(target=run_first_install)
                first_install_thread.start()
                self.assertTrue(first_install_entered.wait(timeout=5))
                try:
                    with self.assertRaisesRegex(
                        ValueError,
                        r"^The selected staged ESXi package is already being installed\.$",
                    ):
                        service.install_package(payload)
                    self.assertTrue(package_dir.is_dir())
                    self.assertEqual(install_call_count, 1)
                finally:
                    first_install_release.set()
                    first_install_thread.join(timeout=5)

            self.assertFalse(first_install_thread.is_alive())
            self.assertEqual(first_install_errors, [])
            self.assertFalse(package_dir.exists())


class StorCLIVerificationEvidenceTests(unittest.TestCase):
    def verify(self, *, component=(0, 'Name,Version\n', ''), vib=(0, 'Name,Version\n', ''),
               executable=(0, 'absent', ''), show=(127, '', 'storcli64: not found'),
               plugin=(1, '', 'Error: Unknown command or namespace storcli'),
               pci=(0, '', ''), passthrough=(0, '', '')):
        commands = []

        def run(client, command, timeout):
            commands.append(command)
            if command.startswith('esxcli storcli '):
                value = plugin
            elif 'component list' in command:
                value = component
            elif 'vib list' in command:
                value = vib
            elif 'show J' in command:
                value = show
            elif 'pcipassthru list' in command:
                value = passthrough
            elif 'lspci' in command:
                value = pci
            elif 'adapter list' in command:
                value = (0, '', '')
            else:
                value = executable
            code, out, err = value
            return SSHCommandResult(command=command, ok=code == 0, stdout=out, stderr=err, exit_code=code)

        with tempfile.TemporaryDirectory() as temp:
            service = ESXiHostPrepService(temp, probe_factory=FakeProbe)
            with patch.object(service, '_run_remote_command', side_effect=run):
                result = service._run_verification_commands(object(), 15)
        return result['summary'], commands

    def test_absent_binary_diagnostics_do_not_prove_installation(self):
        summary, _ = self.verify()
        self.assertIs(summary['storcli_installed'], False)
        self.assertIs(summary['controller_count'], None)
        self.assertIs(summary['package_installed'], False)
        self.assertIs(summary['executable_available'], False)
        self.assertFalse(summary['controller_visible'])
        self.assertNotIn('are visible', summary['detail'])
        self.assertNotIn('is present', summary['detail'])

    def test_permission_and_failed_listing_diagnostics_remain_unknown(self):
        for code, diagnostic in [(126, 'storcli64: Permission denied'),
                                 (1, 'Failed listing storcli packages'),
                                 (127, 'storcli64: not found')]:
            with self.subTest(code=code):
                failed = (code, diagnostic, diagnostic)
                summary, _ = self.verify(component=failed, vib=failed, executable=failed, show=failed)
                self.assertIs(summary['storcli_installed'], None)
                self.assertIs(summary['package_installed'], None)
                self.assertIs(summary['executable_available'], None)
                self.assertIs(summary['controller_count'], None)
                self.assertNotIn('is present', summary['detail'])

    def test_package_executable_and_controller_evidence_are_independent(self):
        summary, _ = self.verify(component=(0, 'Name,Version\nvmware-storcli64,1\n', ''))
        self.assertIs(summary.get('package_installed'), True)
        self.assertIs(summary.get('executable_available'), False)
        self.assertIs(summary['storcli_installed'], True)
        self.assertIsNone(summary['controller_count'])
        summary, _ = self.verify(executable=(0, 'executable', ''))
        self.assertIs(summary.get('package_installed'), False)
        self.assertIs(summary.get('executable_available'), True)
        self.assertIs(summary['storcli_installed'], True)
        self.assertIsNone(summary['controller_count'])

    def test_malformed_successful_listing_does_not_prove_package_presence_or_absence(self):
        for text in ('storcli: permission denied', '{"error":"storcli"}',
                     '[{"Description":"storcli"}]', '[{"Name":"not-storcli-error"}]',
                     'Name,Version\nstorcli64\n', 'Name,Name\nstorcli64,storcli64\n',
                     'Name,Version\nstorcli: denied,1\n', 'Name,Version\n"storcli64,1\n'):
            with self.subTest(text=text):
                summary, _ = self.verify(component=(0, text, ''), vib=(1, '', 'failed'))
                self.assertIsNone(summary.get('package_installed'))
                self.assertIsNone(summary['storcli_installed'])

    def test_controller_evidence_only_comes_from_successful_show_stdout(self):
        for values in (
            dict(component=(0, 'Number of Controllers = 4\nstorcli', '')),
            dict(show=(1, 'Number of Controllers = 4', 'storcli failed')),
            dict(show=(0, '', 'Number of Controllers = 4')),
            dict(show=(0, '{"Controllers":[{"Command Status":{"Status":"Failure"},'
                             '"Response Data":{"Number of Controllers":4}}]}', '')),
        ):
            with self.subTest(values=values):
                summary, _ = self.verify(**values)
                self.assertIsNone(summary['controller_count'])
                self.assertFalse(summary['controller_visible'])

    def test_successful_zero_and_positive_controller_results(self):
        for count in (0, 2):
            for output in (f'Number of Controllers = {count}\n', json.dumps({
                'Controllers': [{'Command Status': {'Status': 'Success'},
                                 'Response Data': {'Number of Controllers': count}}]
            })):
                with self.subTest(count=count, output=output):
                    summary, _ = self.verify(show=(0, output, 'unrelated storcli diagnostic'))
                    self.assertEqual(summary['controller_count'], count)
                    self.assertEqual(summary['controller_visible'], count > 0)
                    self.assertTrue(summary['storcli_installed'])

    def test_esxi8_plugin_controller_count_proves_installation(self):
        # Shape read back from an ESXi 8.0.3 host after the StorCLI 007.2414 package and its reboot.
        ctrlcount = json.dumps({'Controllers': [{
            'Command Status': {'CLI Version': '007.2414.0000.0000 Mar 17, 2023', 'Operating system': 'VMkernel 8.0.3',
                               'Status Code': 0, 'Status': 'Success', 'Description': 'None'},
            'Response Data': {'Controller Count': 1}}]})
        for output in (ctrlcount, 'Status = Success\n\nController Count = 1\n'):
            with self.subTest(output=output[:20]):
                summary, commands = self.verify(executable=(1, '', ''), plugin=(0, output, ''))
                self.assertEqual(summary['controller_count'], 1)
                self.assertTrue(summary['controller_visible'])
                self.assertIs(summary['storcli_installed'], True)
                self.assertIn('esxcli storcli system show ctrlcount --json --nolog', commands)
        summary, _ = self.verify(plugin=(0, json.dumps({'Controllers': [{
            'Command Status': {'Status': 'Failure'}, 'Response Data': {'Controller Count': 1}}]}), ''))
        self.assertIsNone(summary['controller_count'])

    def test_executable_check_covers_esxi7_and_esxi8_install_paths(self):
        _, commands = self.verify()
        path_check = next(command for command in commands if command.startswith('if [ -f '))
        self.assertIn('/opt/lsi/storcli64/storcli64', path_check)
        self.assertIn('/opt/storcli/bin/storcli64', path_check)

    def test_install_detail_reports_a_pending_esxi_reboot(self):
        installed = SSHCommandResult(
            command='esxcli software component apply -d /tmp/x.zip', ok=True, exit_code=0,
            stdout=('Installation Result\n   Message: The update completed successfully, but the system needs to be '
                    'rebooted for the changes to be effective.\n   Components Installed: BCM-storcli_007.2414\n'
                    '   Reboot Required: true\n'))
        verification = {'summary': {'detail': 'StorCLI package or executable evidence is present; '
                                              'controller visibility is unknown.'}}
        detail = ESXiHostPrepService._build_install_detail({'filename': 'storcli.zip'}, installed, verification)
        self.assertIn('controller visibility is unknown.', detail)
        self.assertIn('must reboot before the package takes effect', detail)
        quiet = ESXiHostPrepService._build_install_detail(
            {'filename': 'storcli.zip'}, replace(installed, stdout='Reboot Required: false\n'), verification)
        self.assertNotIn('reboot', quiet)

    def test_reboot_notice_reads_one_line_at_a_time(self):
        installed = SSHCommandResult(command='esxcli software component apply -d /tmp/x.zip', ok=True, exit_code=0)
        build = ESXiHostPrepService._build_install_detail
        crlf = build({'filename': 'x.zip'}, replace(installed, stdout='Reboot Required: true\r\n'), {})
        self.assertIn('must reboot', crlf)
        split = build({'filename': 'x.zip'}, replace(installed, stdout='Reboot Required:\n true\n'), {})
        self.assertNotIn('reboot', split)
        # A host can send any install output; a pattern that spans lines took over 3 s on this.
        hostile = replace(installed, stdout=' \n' * 16384 + 'Reboot Required: false')
        started = time.perf_counter()
        self.assertNotIn('reboot', build({'filename': 'x.zip'}, hostile, {}))
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_text_controller_count_reads_one_line_at_a_time(self):
        count = ESXiHostPrepService._extract_controller_count
        self.assertEqual(count('Status = Success\r\n\r\nController Count = 1\r\n'), 1)
        self.assertIsNone(count('Controller Count =\n1\n'))

    def test_passthrough_evidence_requires_success_and_does_not_imply_storcli(self):
        pci = '0000:01:00.0 RAID bus controller: Broadcom MegaRAID\n'
        passthrough = '0000:01:00.0 true\n'
        summary, _ = self.verify(pci=(0, pci, ''), passthrough=(0, passthrough, ''))
        self.assertEqual(summary['megaraid_passthrough_addresses'], ['0000:01:00.0'])
        self.assertFalse(summary['storcli_installed'])
        self.assertNotIn('is present', summary['detail'])
        for failed in ('pci', 'passthrough'):
            kwargs = dict(pci=(0, pci, ''), passthrough=(0, passthrough, ''))
            kwargs[failed] = (1, kwargs[failed][1], 'failed')
            summary, _ = self.verify(**kwargs)
            self.assertEqual(summary['megaraid_passthrough_addresses'], [])

    def test_verification_commands_preserve_exit_status(self):
        _, commands = self.verify()
        for command in commands:
            self.assertNotIn('|| true', command)
            self.assertNotIn('| grep', command)
            self.assertNotIn('2>&1', command)
        self.assertTrue(any('--formatter=csv' in c and 'component list' in c for c in commands))

    def test_failed_install_remains_top_level_failure_despite_positive_verification(self):
        with tempfile.TemporaryDirectory() as temp:
            service = ESXiHostPrepService(temp, probe_factory=FakeProbe)
            staged = service.stage_package('synthetic.vib', b'synthetic')
            remote = f"/tmp/truenas-jbod-ui-{staged['token'][:12]}-synthetic.vib"
            FakeProbe.next_client = FakeClient({
                service._build_install_command(remote, '.vib'): (1, '', 'install failed')
            })
            with patch.object(service, '_run_verification_commands', return_value={
                'summary': {'storcli_installed': True, 'detail': 'Earlier package is present.'}
            }):
                result = service.install_package(ESXiHostPrepInstallRequest(
                    host='esxi.example.test', user='root', password='synthetic-password',
                    upload_token=staged['token']))
            self.assertFalse(result['ok'])
            self.assertIn('install command failed', result['detail'])


class ESXiHostPrepConfinementTests(unittest.TestCase):
    VALID_TOKEN = "a" * 32

    def test_upload_token_enforces_hex_format_in_install_request_and_lookup(self) -> None:
        valid = ESXiHostPrepInstallRequest(
            host="192.0.2.10",
            user="root",
            password="synthetic",
            upload_token=self.VALID_TOKEN,
        )
        self.assertEqual(valid.upload_token, self.VALID_TOKEN)

        invalid_tokens = (
            "",
            " ",
            "short",
            "a" * 31,
            "a" * 33,
            "A" * 32,
            "g" * 32,
            f" {self.VALID_TOKEN}",
            f"{self.VALID_TOKEN} ",
            f"{self.VALID_TOKEN}\n",
            "../outside",
            "/tmp/outside",
            "a" * 16 + "/" + "a" * 15,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            staging_root = Path(temp_dir) / "staging"
            service = ESXiHostPrepService(str(staging_root), probe_factory=FakeProbe)
            outside_dir = Path(temp_dir) / "outside"
            outside_dir.mkdir()
            (outside_dir / "vendor.vib").write_bytes(b"outside")
            (outside_dir / "meta.json").write_text(
                json.dumps(
                    {
                        "token": "outside",
                        "filename": "vendor.vib",
                        "extension": ".vib",
                        "install_mode": "vib",
                        "size_bytes": 7,
                        "created_at": datetime(2030, 1, 2, tzinfo=timezone.utc).isoformat(),
                    }
                ),
                encoding="utf-8",
            )

            for invalid_token in invalid_tokens:
                with self.subTest(invalid_token=invalid_token):
                    with self.assertRaises(ValidationError):
                        ESXiHostPrepInstallRequest(
                            host="192.0.2.10",
                            user="root",
                            password="synthetic",
                            upload_token=invalid_token,
                        )
                    with self.assertRaises(ValueError):
                        service.get_staged_package(invalid_token)

    def test_load_package_enforces_staging_root_confinement(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            tempfile.TemporaryDirectory() as external_dir,
        ):
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)
            staged = service.stage_package("direct.vib", b"payload")
            external_service = ESXiHostPrepService(external_dir, probe_factory=FakeProbe)
            external_pkg = external_service.stage_package("vendor.vib", b"outside")
            external_pkg_dir = Path(str(external_pkg["staged_path"])).parent

            # A valid package directory outside staging_root is rejected.
            self.assertIsNone(service._load_package(external_pkg_dir))

            # A nested directory inside staging_root is rejected.
            nested_parent = Path(temp_dir) / "nested"
            nested_dir = nested_parent / self.VALID_TOKEN
            nested_dir.mkdir(parents=True)
            (nested_dir / "vendor.vib").write_bytes(b"nested")
            (nested_dir / "meta.json").write_text(
                json.dumps(
                    {
                        "token": self.VALID_TOKEN,
                        "filename": "vendor.vib",
                        "extension": ".vib",
                        "install_mode": "vib",
                        "size_bytes": 6,
                        "created_at": datetime(2030, 1, 2, tzinfo=timezone.utc).isoformat(),
                    }
                ),
                encoding="utf-8",
            )
            self.assertIsNone(service._load_package(nested_dir))

            # A dot-dot path back into staging_root is rejected.
            dotdot_path = Path(temp_dir) / "nested" / ".." / str(staged["token"])
            self.assertIsNone(service._load_package(dotdot_path))

    def test_load_package_rejects_unsanitized_or_escaping_metadata_filename(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = ESXiHostPrepService(temp_dir, probe_factory=FakeProbe)
            staged = service.stage_package("vendor.vib", b"payload")
            outside_file = Path(temp_dir) / "outside.vib"
            outside_file.write_bytes(b"outside")

            package_dir = Path(str(staged["staged_path"])).parent
            meta_path = package_dir / "meta.json"
            base_meta = json.loads(meta_path.read_text(encoding="utf-8"))

            for bad_filename in (
                "../outside.vib",
                str(outside_file),
                "sub/vendor.vib",
                "bad name.vib",
                ".hidden.vib",
                "meta.json",
            ):
                with self.subTest(bad_filename=bad_filename):
                    mutated = {**base_meta, "filename": bad_filename}
                    meta_path.write_text(json.dumps(mutated), encoding="utf-8")
                    self.assertIsNone(service._load_package(package_dir))
                    with self.assertRaises(ValueError):
                        service.get_staged_package(str(staged["token"]))

            # Mismatched token inside meta.json is also rejected.
            mismatched = {**base_meta, "token": "f" * 32}
            meta_path.write_text(json.dumps(mismatched), encoding="utf-8")
            self.assertIsNone(service._load_package(package_dir))

    def test_load_package_rejects_symlinked_staging_entries(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            tempfile.TemporaryDirectory() as external_dir,
        ):
            external_service = ESXiHostPrepService(external_dir, probe_factory=FakeProbe)
            external_pkg = external_service.stage_package("vendor.vib", b"outside")
            external_pkg_dir = Path(str(external_pkg["staged_path"])).parent

            # Symlinked staging_root is rejected.
            root_link = Path(temp_dir) / "linked-root"
            root_link.symlink_to(external_dir, target_is_directory=True)
            linked_root_service = ESXiHostPrepService(str(root_link), probe_factory=FakeProbe)
            self.assertIsNone(linked_root_service._load_package(root_link / external_pkg_dir.name))
            self.assertEqual(linked_root_service.list_staged_packages(), [])

            # Symlinked package_dir inside a real staging_root is rejected.
            real_root = Path(temp_dir) / "real-root"
            service = ESXiHostPrepService(str(real_root), probe_factory=FakeProbe)
            pkg_link = real_root / external_pkg_dir.name
            pkg_link.symlink_to(external_pkg_dir, target_is_directory=True)
            self.assertIsNone(service._load_package(pkg_link))
            with self.assertRaises(ValueError):
                service.get_staged_package(external_pkg_dir.name)
            pkg_link.unlink()

            # Symlinked meta.json is rejected.
            staged_meta = service.stage_package("meta-test.vib", b"payload")
            meta_pkg_dir = Path(str(staged_meta["staged_path"])).parent
            meta_path = meta_pkg_dir / "meta.json"
            ext_meta = Path(external_dir) / "external-meta.json"
            ext_meta.write_bytes(meta_path.read_bytes())
            meta_path.unlink()
            meta_path.symlink_to(ext_meta)
            self.assertIsNone(service._load_package(meta_pkg_dir))
            meta_path.unlink()
            meta_path.write_bytes(ext_meta.read_bytes())

            # Symlinked package file is rejected.
            pkg_file = Path(str(staged_meta["staged_path"]))
            ext_pkg = Path(external_dir) / "external-pkg.vib"
            ext_pkg.write_bytes(pkg_file.read_bytes())
            pkg_file.unlink()
            pkg_file.symlink_to(ext_pkg)
            self.assertIsNone(service._load_package(meta_pkg_dir))
            with self.assertRaises(ValueError):
                service.get_staged_package(str(staged_meta["token"]))


if __name__ == "__main__":
    unittest.main()
