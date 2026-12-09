"""Shared inventory test fixtures.

`tests.test_inventory` imports `build_inventory_service` back under the same
name, so modules that import it from there keep working.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from app.config import SSHConfig, Settings, SystemConfig, TrueNASConfig
from app.models.domain import InventorySnapshot, SlotView
from app.services.inventory import InventoryService
from app.services.mapping_store import MappingStore
from app.services.profile_registry import ProfileRegistry
from app.services.slot_detail_store import SlotDetailStore
from app.services.ssh_probe import SSHCommandResult, SSHProbe


def build_inventory_service(
    settings: Settings,
    system: SystemConfig,
    truenas_client,
    ssh_probe,
    temp_dir: str,
    bmc_service=None,
) -> InventoryService:
    return InventoryService(
        settings,
        system,
        truenas_client,
        ssh_probe,
        bmc_service,
        MappingStore(str(Path(temp_dir) / "slot_mappings.json")),
        ProfileRegistry(settings),
        SlotDetailStore(str(Path(temp_dir) / "slot_detail_cache.json")),
    )


def sg_aes_header(enclosure_id: str) -> str:
    return f"  Primary enclosure logical identifier (hex): {enclosure_id}\nAdditional element status diagnostic page:\n"


class InventoryLedFixtures:
    def led_service(self, platform: str, slot: SlotView):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        system = SystemConfig(
            id=f"{platform}-led-test",
            truenas=TrueNASConfig(platform=platform),
            ssh=SSHConfig(enabled=True, host="host.example.test"),
        )
        service = build_inventory_service(Settings(), system, AsyncMock(), AsyncMock(), directory.name)
        service.require_bootstrap_writes = Mock(return_value=None)  # Synthetic opted-in sudo account.
        service._cache["shelf-a"] = InventorySnapshot(
            slots=[slot],
            selected_system_id=system.id,
            selected_system_platform=platform,
            selected_enclosure_id="shelf-a",
            refresh_interval_seconds=30,
        )
        return service

    @staticmethod
    def scripted_session(outputs: dict[str, str]) -> Mock:
        """A locate SSH session that answers each command from the first matching marker."""
        session = Mock()

        def run(command: str, **_kwargs) -> SSHCommandResult:
            stdout = next((output for marker, output in outputs.items() if marker in command), "")
            return SSHCommandResult(command=command, ok=True, stdout=stdout, exit_code=0)

        session.run_command_owned = AsyncMock(side_effect=run)
        session.close_owned = AsyncMock()
        return session

    def ssh_led_service(self, platform: str, slot: SlotView, session: Mock):
        service = self.led_service(platform, slot)
        probe = SSHProbe(service.system.ssh)
        service.ssh_probe = probe
        self.enterContext(patch.object(probe, "open_session", return_value=session))
        service.schedule_led_snapshot_refresh = Mock()
        return service

    SG_AES_SHELF_A = (
        "  ExampleCo SgShelf 0001\n"
        "  Primary enclosure logical identifier (hex): synthetic-shelf-a\n"
        "Additional element status diagnostic page:\n"
    )

    def sg_slot(self, **target) -> SlotView:
        return SlotView(
            slot=0, slot_label="00", row_index=0, column_index=0, enclosure_id="shelf-a",
            led_supported=True, led_backend="scale_sg_ses",
            ssh_ses_targets=[{"ses_device": "/dev/sg27", "ses_element_id": 0, "ses_slot_number": 0, **target}],
        )
