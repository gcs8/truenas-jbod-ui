"""A made-up QuantaStor HA pair that answers over REST and SSH and logs who was asked.

Two nodes share one shelf of four bays. Each node lists the disks under its own
device paths. ``hwDiskEnum`` alone places disks 0 and 1, the pool places disk 2,
and bay 3 is empty.
"""
from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

from app.config import (
    EnclosureProfileConfig,
    HANodeConfig,
    Settings,
    SSHConfig,
    StorageViewConfig,
    SystemConfig,
    TrueNASConfig,
)
from app.services.inventory import InventoryService
from app.services.quantastor_api import QuantastorRESTClient
from app.services.ssh_probe import SSHCommandResult, SSHLocalFailure
from app.services.truenas_ws import TrueNASAPIError
from tests.inventory_fixtures import build_inventory_service

HOSTS = {"node-a": "node-a.example.test", "node-b": "node-b.example.test"}
SHELF = "5eeeee10"
BAYS = 4


def serial(disk: int) -> str:
    return f"SANITIZED-QS-{disk}"


def device(node: str, disk: int) -> str:
    return "sd" + "abc"[disk] if node == "node-a" else "sd" + "xyz"[disk]


def rest_rows(nodes: tuple[str, ...]) -> dict[str, list[dict[str, Any]]]:
    """What each REST request answers when it works."""
    return {
        "storageSystemEnum": [{"id": node, "name": node, "storageSystemClusterId": "pair"} for node in nodes],
        "physicalDiskEnum": [
            {
                "id": f"{node}-disk-{disk}", "storageSystemId": node, "devicePath": f"/dev/{device(node, disk)}",
                "serialNumber": serial(disk), "healthStatus": "ONLINE", "storagePoolId": "pool",
            }
            for node in nodes for disk in range(3)
        ],
        "storagePoolEnum": [{"id": "pool", "name": "POOL", "activeStorageSystemId": nodes[0]}],
        "storagePoolDeviceEnum": [{
            "id": "member-2", "physicalDiskSerialNumber": serial(2), "storageSystemId": nodes[0],
            "storagePoolId": "pool", "slot": 2,
        }],
        "haGroupEnum": [],
        "hwDiskEnum": [
            {"id": f"{node}-hw-{disk}", "serialNumber": serial(disk), "storageSystemId": node, "slot": disk}
            for node in nodes for disk in range(2)
        ],
        "hwEnclosureEnum": [
            {"id": f"{node}-shelf", "storageSystemId": node, "logicalId": SHELF} for node in nodes
        ],
    }


def aes_page(occupied: tuple[int, ...] = (0, 1, 2)) -> str:
    text = (
        f"  SYNTH  SHELF  0001\n  Primary enclosure logical identifier (hex): {SHELF}\n"
        "Additional element status diagnostic page:\n"
        "  Element type: Array device slot, subenclosure id: 0 [ti=0]\n"
    )
    for bay in range(BAYS):
        address = f"0x5000c5000000{bay + 1:04x}" if bay in occupied else "0x0"
        text += (
            f"    Element index: {bay}  eiioe=0\n      number of phys: 1, device slot number: {bay}\n"
            f"      phy index: 0\n        SAS device type: {'end device' if bay in occupied else 'no SAS device attached'}\n"
            f"        SAS address: {address}\n"
        )
    return text


def ec_page(lit: bool = False, occupied: tuple[int, ...] = (0, 1, 2)) -> str:
    text = (
        f"  SYNTH  SHELF  0001\n  Primary enclosure logical identifier (hex): {SHELF}\n"
        "Enclosure Status diagnostic page:\n  status descriptor list\n"
        "    Element type: Array device slot, subenclosure id: 0 [ti=0]\n"
    )
    for bay in range(BAYS):
        text += (
            f"      Element {bay} descriptor:\n        Predicted failure=0, Disabled=0, Swap=0, "
            f"status: {'OK' if bay in occupied else 'Not installed'}\n"
            f"        Ready to insert=0, RMV=0, Ident={int(lit)}, Report=0\n"
        )
    return text


class Pair:
    """The service, the pair behind it, and every SSH request as ``(host, command)``."""

    def __init__(
        self, directory: str, *, nodes: tuple[str, ...] = ("node-a", "node-b"), ssh: bool = True,
        extra_hosts: tuple[str, ...] = (), views: tuple[StorageViewConfig, ...] = (),
    ) -> None:
        self.rows = rest_rows(nodes)
        self.failing: dict[str, Exception] = {}
        # Per host: "ok", "down" (SSH refused), "no-ses" (no enclosure device),
        # "page-fails", or "gone" (a device it had no longer answers).
        self.node_state = {HOSTS[node]: "ok" for node in nodes} | {host: "ok" for host in extra_hosts}
        # The node that each address reaches, and how smartctl names a disk (None: its serial number).
        self.reaches = {host: node for node, host in HOSTS.items()}
        self.smart_identity: dict[str, str] | None = None
        self.lit: set[str] = set()
        self.occupied: tuple[int, ...] = (0, 1, 2)
        self.ssh_log: list[tuple[str | None, str]] = []
        profile = EnclosureProfileConfig(
            id="synthetic-4-bay", label="Synthetic bays", rows=1, columns=BAYS, slot_layout=[list(range(BAYS))],
        )
        system = SystemConfig(
            id="synthetic-qs", label="Synthetic QuantaStor", default_profile_id=profile.id,
            truenas=TrueNASConfig(
                platform="quantastor", host="https://qs.example.test", api_user="user", api_password="password",
            ),
            ssh=SSHConfig(
                enabled=ssh, host=HOSTS[nodes[0]], user="reader", extra_hosts=list(extra_hosts),
                ha_enabled=len(nodes) > 1,
                ha_nodes=[HANodeConfig(system_id=node, label=node, host=HOSTS[node]) for node in nodes]
                if len(nodes) > 1 else [],
            ),
            storage_views=list(views),
        )
        client = QuantastorRESTClient(system.truenas)
        client._request_json = self._rest  # type: ignore[method-assign]
        probe = AsyncMock()
        probe.run_planned_commands.return_value = [
            SSHCommandResult(command="synthetic-base", ok=True, stdout="", exit_code=0)
        ]
        self.service: InventoryService = build_inventory_service(
            Settings(systems=[system], profiles=[profile]), system, client, probe, directory,
        )
        self.cli: dict[str, list[dict[str, Any]]] = {}
        self.service._fetch_quantastor_cli_overlay = self._cli  # type: ignore[method-assign]
        self.service._run_ssh_command = self._ssh  # type: ignore[method-assign]
        self.service._ssh_probe_for_host = lambda _host: probe  # type: ignore[method-assign]
        self.service.require_bootstrap_writes = lambda: None  # type: ignore[method-assign]

    def _rest(self, endpoint: str, _params: Any = None, *, deadline=None) -> Any:
        failure = self.failing.get(endpoint)
        if isinstance(failure, Exception):
            raise failure
        return failure if failure is not None else self.rows.get(endpoint, [])

    def fail(self, *endpoints: str) -> None:
        for endpoint in endpoints:
            self.failing[endpoint] = TrueNASAPIError(f"synthetic {endpoint} failure", category="timeout")

    def name_disks_by_sas(self) -> None:
        """Let the enclosure alone place every disk, as SAS shelves do."""
        for row in self.rows["physicalDiskEnum"]:
            row["sasAddress"] = f"5000c5000000{int(row['id'][-1]) + 1:04x}"

    def add_boot_disk(self) -> None:
        self.rows["physicalDiskEnum"].append({
            "id": "node-a-boot", "storageSystemId": "node-a", "devicePath": "/dev/sdm",
            "serialNumber": "SANITIZED-QS-BOOT", "healthStatus": "ONLINE",
        })

    async def _cli(self, _raw: Any = None) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
        return dict(self.cli), []

    async def _ssh(self, command: str, host: str | None = None, **_kwargs: Any) -> SSHCommandResult:
        self.ssh_log.append((host, command))
        state = self.node_state[host or ""]

        def reply(stdout: str = "", *, ok: bool = True) -> SSHCommandResult:
            return SSHCommandResult(command=command, ok=ok, stdout=stdout, exit_code=0 if ok else 1)

        if state == "down":
            return SSHCommandResult(
                command=command, ok=False, exit_code=255, local_failure=SSHLocalFailure("connection_refused"),
            )
        if command == self.service._build_sg_ses_discovery_command():
            return reply("skipped-not-enclosure 3\n" if state in {"no-ses", "gone"} else "/dev/sg5\n")
        if "smartctl" in command:
            for disk in range(3) if host in self.reaches else ():
                if f"/dev/{device(self.reaches[host], disk)}" in command and " -j " in command:
                    identity = {"serial_number": serial(disk)} if self.smart_identity is None else self.smart_identity
                    return reply(json.dumps({
                        "device": {"protocol": "SCSI"}, **identity,
                        "smart_status": {"passed": True}, "power_on_time": {"hours": 100 + disk},
                        "temperature": {"current": 30 + disk},
                    }))
            return reply(ok=False)
        if "--clear=ident" in command:
            self.lit.discard(host or "")
            return reply()
        if "--set=ident" in command:
            self.lit.add(host or "")
            return reply()
        if "-p aes" in command:
            return reply(ok=False) if state in {"page-fails", "gone"} else reply(aes_page(self.occupied))
        if "-p ec" in command:
            return reply(ec_page((host or "") in self.lit, self.occupied))
        return reply()

    def smart_hosts(self) -> list[str | None]:
        """The hosts that got a smartctl command, in order, without repeats."""
        return list(dict.fromkeys(host for host, command in self.ssh_log if "smartctl" in command))
