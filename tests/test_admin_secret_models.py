from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

from app.config import Settings
from app.models.domain import ESXiHostPrepInstallRequest
from app.models.domain import QuantastorNodeDiscoveryRequest
from app.models.domain import StorageViewRequest
from app.models.domain import SystemSetupRequest
from app.services import system_setup


class AdminSecretFlowModelTests(unittest.TestCase):
    def test_storage_view_request_accepts_an_explicitly_empty_label(self) -> None:
        storage_view = StorageViewRequest(
            id="manual-view",
            label="",
            kind="manual",
            template_id="manual-4",
        )

        self.assertEqual(storage_view.label, "")

    def test_secondary_request_models_retain_saved_system_identity(self) -> None:
        discovery = QuantastorNodeDiscoveryRequest(
            system_id="saved-quantastor",
            truenas_host="https://192.0.2.30",
            api_user="admin",
            api_password="sentinel",
        )
        host_prep = ESXiHostPrepInstallRequest(
            system_id="saved-esxi",
            host="192.0.2.25",
            user="root",
            password="sentinel",
            upload_token="a" * 32,
        )

        self.assertEqual(getattr(discovery, "system_id", None), "saved-quantastor")
        self.assertEqual(getattr(host_prep, "system_id", None), "saved-esxi")

    def test_system_setup_request_preserves_distinct_label_only_ha_nodes(self) -> None:
        payload = SystemSetupRequest(
            label="Quantastor HA",
            platform="quantastor",
            truenas_host="https://192.0.2.30",
            ha_enabled=True,
            ha_nodes=[
                {"label": "Node Alpha"},
                {"label": "Node Beta"},
            ],
        )

        self.assertEqual(
            [node.label for node in payload.ha_nodes],
            ["Node Alpha", "Node Beta"],
        )

    def test_preserved_secret_helper_resolves_only_from_saved_value(self) -> None:
        resolver = getattr(system_setup, "resolve_preserved_secret", None)
        self.assertTrue(callable(resolver), "canonical preserved-secret resolver is missing")

        self.assertEqual(
            resolver(system_setup.PRESERVE_SECRET_SENTINEL, "saved-secret"),
            "saved-secret",
        )
        with self.assertRaisesRegex(ValueError, "saved secret"):
            resolver(system_setup.PRESERVE_SECRET_SENTINEL, None)
        self.assertEqual(resolver("replacement", "saved-secret"), "replacement")

    def test_ssh_host_never_defaults_from_bmc_address(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.yaml"
            config_path.write_text("{}\n", encoding="utf-8")
            service = system_setup.SystemSetupService(str(config_path))

            cases = [
                ("ipmi", "", "bmc.example.test"),
                ("core", "https://BMC.example.test.:443/", "bmc.example.test"),
                ("scale", "HTTPS://bmc.example.test:8443/", "bmc.example.test."),
                ("linux", "ssh://bmc.example.test:22", "BMC.EXAMPLE.TEST"),
            ]
            for platform, truenas_host, bmc_host in cases:
                with self.subTest(platform=platform, ssh_enabled=True):
                    with self.assertRaisesRegex(ValueError, "Enter an SSH host"):
                        SystemSetupRequest(
                            system_id=f"{platform}-on",
                            label=f"{platform} on",
                            platform=platform,
                            truenas_host=truenas_host,
                            bmc_enabled=True,
                            bmc_host=bmc_host,
                            bmc_username="ADMIN",
                            bmc_password="synthetic",
                            ssh_enabled=True,
                            ssh_host=None,
                            ssh_user="jbodmap",
                        )
                with self.subTest(platform=platform, ssh_enabled=False):
                    saved, _ = service.save_system(
                        SystemSetupRequest(
                            system_id=f"{platform}-off",
                            label=f"{platform} off",
                            platform=platform,
                            truenas_host=truenas_host,
                            bmc_enabled=True,
                            bmc_host=bmc_host,
                            bmc_username="ADMIN",
                            bmc_password="synthetic",
                            ssh_enabled=False,
                            ssh_host=None,
                        )
                    )
                    self.assertEqual(saved.ssh.host, "")

            with self.subTest(serialized="admin state"):
                if importlib.util.find_spec("fcntl") is None:
                    self.skipTest("the Admin routes require POSIX flock")
                from admin_service.route_support import serialize_systems

                serialized = serialize_systems(Settings(config_file=str(config_path), systems=[
                    service.save_system(
                        SystemSetupRequest(
                            system_id="legacy-bmc-ssh",
                            label="Legacy BMC SSH",
                            platform="core",
                            truenas_host="https://nas.example.test",
                            bmc_enabled=True,
                            bmc_host="bmc.example.test",
                            bmc_username="ADMIN",
                            bmc_password="synthetic",
                            ssh_enabled=True,
                            ssh_host="bmc.example.test",
                            ssh_user="jbodmap",
                        )
                    )[0],
                    service.save_system(
                        SystemSetupRequest(
                            system_id="distinct-core",
                            label="Distinct CORE",
                            platform="core",
                            truenas_host="https://nas.example.test",
                            bmc_enabled=True,
                            bmc_host="bmc.example.test",
                            bmc_username="ADMIN",
                            bmc_password="synthetic",
                            ssh_enabled=True,
                            ssh_host=None,
                            ssh_user="jbodmap",
                        )
                    )[0],
                ]))
                by_id = {entry["id"]: entry for entry in serialized}
                self.assertEqual(by_id["legacy-bmc-ssh"]["ssh_host"], "bmc.example.test")
                self.assertEqual(by_id["distinct-core"]["ssh_host"], "nas.example.test")

            with self.subTest(platform="quantastor", ha_nodes="with-hosts"):
                ha_saved, _ = service.save_system(
                    SystemSetupRequest(
                        system_id="qs-ha-shared",
                        label="QS HA shared",
                        platform="quantastor",
                        truenas_host="https://shared.example.test",
                        bmc_enabled=True,
                        bmc_host="shared.example.test",
                        bmc_username="ADMIN",
                        bmc_password="synthetic",
                        ssh_enabled=True,
                        ssh_host=None,
                        ssh_user="jbodmap",
                        ssh_password="synthetic-ssh-password",
                        ha_enabled=True,
                        ha_nodes=[{"system_id": "node-a", "host": "node1.example.test"}],
                    )
                )
                self.assertEqual(ha_saved.ssh.host, "")
                ha_resaved, _ = service.save_system(
                    SystemSetupRequest(
                        system_id="qs-ha-shared",
                        label="QS HA shared updated",
                        platform="quantastor",
                        truenas_host="https://shared.example.test",
                        bmc_enabled=True,
                        bmc_host="shared.example.test",
                        bmc_username="ADMIN",
                        bmc_password=system_setup.PRESERVE_SECRET_SENTINEL,
                        ssh_enabled=True,
                        ssh_host=None,
                        ssh_user="jbodmap",
                        ssh_password=system_setup.PRESERVE_SECRET_SENTINEL,
                        ha_enabled=True,
                        ha_nodes=[{"system_id": "node-a", "host": "node1.example.test"}],
                        replace_existing=True,
                    )
                )
                self.assertEqual(ha_resaved.ssh.host, "")
                self.assertEqual(ha_resaved.ssh.password, "synthetic-ssh-password")

            with self.subTest(platform="quantastor", ha_nodes="hostless"):
                with self.assertRaisesRegex(ValueError, "Enter an SSH host"):
                    SystemSetupRequest(
                        system_id="qs-ha-hostless",
                        label="QS HA hostless",
                        platform="quantastor",
                        truenas_host="https://shared.example.test",
                        bmc_enabled=True,
                        bmc_host="shared.example.test",
                        bmc_username="ADMIN",
                        bmc_password="synthetic",
                        ssh_enabled=True,
                        ssh_host=None,
                        ssh_user="jbodmap",
                        ha_enabled=True,
                        ha_nodes=[{"label": "Node A"}],
                    )

            with self.subTest(platform="quantastor", ssh_host="explicit-shared"):
                typed_saved, _ = service.save_system(
                    SystemSetupRequest(
                        system_id="qs-shared-typed",
                        label="QS shared typed",
                        platform="quantastor",
                        truenas_host="https://shared.example.test",
                        bmc_enabled=True,
                        bmc_host="shared.example.test",
                        bmc_username="ADMIN",
                        bmc_password="synthetic",
                        ssh_enabled=True,
                        ssh_host="shared.example.test",
                        ssh_user="jbodmap",
                    )
                )
                self.assertEqual(typed_saved.ssh.host, "shared.example.test")


if __name__ == "__main__":
    unittest.main()
