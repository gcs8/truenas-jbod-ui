"""ESXi host preparation: leftovers beside the packages, and hosts that never finish an answer (#2004)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from admin_service.config import AdminSettings, get_admin_settings
from admin_service.route_support import get_esxi_host_prep_service
from admin_service.services import esxi_host_prep
from admin_service.services.esxi_host_prep import ESXiHostPrepService, HostPrepStagingLeftoverError
from app.models.domain import ESXiHostPrepInstallRequest
from tests.test_esxi_host_prep import FakeChannel, FakeClient, FakeProbe

SPOOL = esxi_host_prep.STAGING_UPLOAD_WORKSPACE_PREFIX + "a" * 32 + "-x"


class PackageFolderTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def start(self) -> ESXiHostPrepService:
        """The service as Admin builds it, on the folder that TMPDIR shares."""
        get_esxi_host_prep_service.cache_clear()
        self.addCleanup(get_esxi_host_prep_service.cache_clear)
        with patch("admin_service.route_support.get_admin_settings",
                   return_value=AdminSettings(host_prep_temp_dir=str(self.root))):
            service = get_esxi_host_prep_service()
        service.prune_stale_packages()
        return service

    def leave(self, name: str, content: dict[str, bytes], age_seconds: float = 0) -> Path:
        folder = self.root / name
        folder.mkdir(parents=True)
        for filename, data in content.items():
            (folder / filename).write_bytes(data)
        changed = time.time() - age_seconds
        os.utime(folder, (changed, changed))
        return folder

    def test_other_work_in_the_shared_folder_does_not_block_an_upload(self) -> None:
        for name, content in (
            ("truenas-jbod-ui-export-x", {"history.db": b"backup"}),
            (SPOOL, {"bundle.archive": b"half"}),
            ("b" * 32, {"half.vib": b"half"}),
        ):
            with self.subTest(name):
                left = self.leave(name, content)
                self.assertEqual(self.start().stage_package("new.vib", b"new")["filename"], "new.vib")
                self.assertEqual({item.name: item.read_bytes() for item in left.iterdir()}, content)

    def test_a_package_from_an_earlier_version_is_kept_and_counted(self) -> None:
        token = "c" * 32
        self.leave(token, {"old.vib": b"old", "meta.json": json.dumps({
            "token": token, "filename": "old.vib", "extension": ".vib", "install_mode": "vib", "size_bytes": 3,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }).encode()})
        service = self.start()
        self.assertEqual([item["filename"] for item in service.list_staged_packages()], ["old.vib"])
        self.assertEqual(Path(service.get_staged_package(token)["staged_path"]).read_bytes(), b"old")
        with patch.object(service, "max_staged_packages", 1), self.assertRaises(ValueError):
            service.stage_package("new.vib", b"new")

    def test_only_old_uploads_of_this_service_are_removed(self) -> None:
        old = 25 * 3600
        gone = self.leave(SPOOL, {"bundle.archive": b"half"}, old)
        kept = [self.leave("truenas-jbod-ui-export-x", {"history.db": b"backup"}, old), self.leave("d" * 32, {"x": b"x"}, old)]
        fresh = self.leave(SPOOL + "y", {"bundle.archive": b"half"})
        self.start()
        self.assertFalse(gone.exists())
        self.assertTrue(all(path.is_dir() for path in [*kept, fresh]))

    def test_an_unknown_file_among_the_packages_still_blocks_and_is_kept(self) -> None:
        note = self.leave(esxi_host_prep.PACKAGES_FOLDER, {"note.txt": b"mine"}) / "note.txt"
        with self.assertRaises(HostPrepStagingLeftoverError):
            self.start().stage_package("new.vib", b"new")
        self.assertEqual(note.read_bytes(), b"mine")

    def test_a_blank_folder_setting_means_the_default(self) -> None:
        self.addCleanup(get_admin_settings.cache_clear)
        with patch.dict(os.environ, {"ADMIN_HOST_PREP_TEMP_DIR": "  ", "TMPDIR": str(self.root)}):
            get_admin_settings.cache_clear()
            self.assertEqual(get_admin_settings().host_prep_temp_dir, str(self.root / "truenas-jbod-ui-host-prep"))


class UnfinishedAnswerTests(unittest.TestCase):
    def install(self, client: FakeClient, extension: str = ".vib", timeout_seconds: int = 1,
                answer: tuple[int | None, str, str] = (0, "", "")) -> dict:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        service = ESXiHostPrepService(directory.name, probe_factory=FakeProbe)
        staged = service.stage_package(f"storcli{extension}", b"payload")
        self.remote = f"/tmp/truenas-jbod-ui-{staged['token'][:12]}-storcli{extension}"
        self.command = service._build_install_command(self.remote, extension)
        client.command_results[self.command] = answer
        with patch.object(FakeProbe, "next_client", client):
            return service.install_package(ESXiHostPrepInstallRequest(
                host="esxi.example.test", user="root", password="***", timeout_seconds=timeout_seconds,
                upload_token=staged["token"],
            ))

    def test_output_without_an_exit_status_ends_at_the_deadline_with_an_unknown_result(self) -> None:
        for extension, listing in ((".vib", "vib"), (".zip", "component")):
            with self.subTest(extension):
                client = FakeClient({})
                started = time.monotonic()
                result = self.install(client, extension, answer=(None, "Installation Result\n", "warning\n"))
                self.assertLess(time.monotonic() - started, 5)
                self.assertFalse(result["ok"])
                self.assertRegex(result["detail"], r"^It is unknown whether storcli\.\w+ was installed on esxi\.example\.test")
                self.assertIn(f"esxcli software {listing} list", result["detail"])
                self.assertEqual(result["install_result"]["reason"], "timeout")
                # The host is still read and cleaned up, and every channel is closed.
                self.assertEqual(client.commands[-1], f"rm -f {self.remote}")
                self.assertIn("summary", result["verification"])
                self.assertTrue(all(channel.closed for channel in client.channels))

    def test_a_flood_on_either_stream_is_cut_off(self) -> None:
        flood = "x" * (5 * 1024 * 1024)
        for name, output in (("stdout", (0, flood, "")), ("stderr", (0, "", flood))):
            with self.subTest(name):
                result = self.install(FakeClient({}), timeout_seconds=30, answer=output)
                self.assertEqual(result["install_result"]["reason"], "output_limit_exceeded")
                self.assertIn("It is unknown whether", result["detail"])

    def test_both_streams_of_a_finished_install_are_read(self) -> None:
        answer = (0, "y" * 200_000 + "\nReboot Required: true\n", "z" * 200_000)
        result = self.install(FakeClient({}), timeout_seconds=30, answer=answer)
        self.assertTrue(result["ok"])
        self.assertIn("must reboot", result["detail"])

    def test_a_stalled_transfer_closes_the_connection(self) -> None:
        closed = threading.Event()

        class Transport(FakeChannel):
            def close(self) -> None:
                closed.set()

        client = FakeClient({})
        client.transport = Transport(None)

        def put(_local: str, _remote: str) -> None:
            self.assertTrue(closed.wait(5), "the transfer was never interrupted")
            raise EOFError

        with patch.object(client.sftp, "put", put), patch.object(esxi_host_prep, "MAX_TRANSFER_SECONDS", 0.05):
            with self.assertRaisesRegex(ValueError, "during upload_package: timeout"):
                self.install(client)
        self.assertNotIn(self.command, client.commands)

    def test_verification_commands_share_one_time_limit(self) -> None:
        started: list[str] = []

        def hang(command: str, timeout: float):
            started.append(command)
            time.sleep(timeout)
            raise TimeoutError

        client = FakeClient({})
        with (tempfile.TemporaryDirectory() as directory, patch.object(client, "exec_command", hang),
              patch.object(esxi_host_prep, "VERIFICATION_SECONDS", 0)):
            service = ESXiHostPrepService(directory, probe_factory=FakeProbe)
            verification = service._run_verification_commands(client, 0.2)
        self.assertEqual(len(started), 1)
        self.assertIsNone(verification["summary"]["storcli_installed"])
        self.assertEqual({item["reason"] for name, item in verification.items() if name != "summary"}, {"timeout"})


if __name__ == "__main__":
    unittest.main()
