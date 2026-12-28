from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from functools import partial

from app.config import Settings, SystemConfig
from app.services.inventory import InventoryService
from app.services.mapping_store import MappingStore
from app.services.parsers import normalize_device_name, parse_smart_test_results
from app.services.profile_registry import ProfileRegistry
from app.services.proxmox_api import ProxmoxClient
from app.services.quantastor_api import QuantastorRESTClient
from app.services.quantastor_smart import is_placeholder_lun
from app.services.sas_fabric_alias_store import SasFabricAliasStore
from app.services.ssh_probe import SSHConnectionBudget, SSHProbe, ssh_connect_options
from app.services.slot_detail_store import SlotDetailStore
from app.services.storage_views import printed_bay_of_shelf
from app.services.supermicro_bmc import SupermicroBMCService
from app.services.truenas_ws import TrueNASWebsocketClient, build_websocket_url
from app.services.truenas_ws import normalize_disk_inventory_rows


logger = logging.getLogger(__name__)


async def _collect_overview(service: InventoryService):
    async with asyncio.timeout(60), service.truenas_client._session() as ws:
        call = partial(service.truenas_client._call, ws)

        async def identities():
            names = {}
            for row in normalize_disk_inventory_rows(await call("disk.query", [[]])):
                name = (normalize_device_name(row.get("name") or row.get("devname")) or "").lower()
                serial = row.get("serial")
                names[name] = serial.strip() if name not in names and isinstance(serial, str) else ""
            return names

        before = await identities()
        results = await service.truenas_client._fetch_smart_test_results(call)
        if not results:  # No replacement evidence, including SCALE without this method.
            return
        after = await identities()
    stamp = datetime.now(timezone.utc).isoformat(timespec="minutes")
    answers = {}
    for name, row in parse_smart_test_results(results).items():
        serial = before.get(name, "")
        detail = ": ".join(filter(None, [row["description"], row["status_verbose"] or row["status"]]))
        if detail and not is_placeholder_lun(serial) and serial == after.get(name):
            hours = f" (@ {row['lifetime']}h)" if type(row["lifetime"]) is int else ""
            answers[name, serial] = f"Overview {stamp}: {detail}{hours}"
    service.test_overview = answers or service.test_overview


def _same_account(one, other) -> bool:
    """Certainly one appliance and one account. The TLS name can lead a shared address to another appliance."""
    return other.platform in {"core", "scale"} and build_websocket_url(one.host) == build_websocket_url(other.host) and all(
        getattr(one, field) == getattr(other, field) for field in ("api_key", "api_user", "api_password", "tls_server_name"))


async def read_due_overviews(registry, history):
    for key, service in list(registry()._services.items()):
        if service.system.truenas.platform not in {"core", "scale"} or service._source_bundle is None:
            continue
        limiter = service.truenas_client.call_limiter

        def busy():
            return (limiter.overview or limiter.active or asyncio.get_running_loop().time() < limiter.overview_due.get(key, 0)
                    or service._source_bundle_lock.locked() or service._snapshot_activity or service._snapshot_refresh_tasks
                    or service._core_api_inventory_tasks or service._source_bundle_refresh_task
                    or service._smart_batch_tasks or service._smart_load_tasks or service._smart_refresh_tasks)

        if (busy() or (await history().get_status())["collector"].get("collection_running")
                or registry()._services.get(key) is not service or busy()):
            continue
        limiter.overview_due[key] = asyncio.get_running_loop().time() + 6 * 3600
        before = service.test_overview
        limiter.overview = asyncio.create_task(_collect_overview(service))
        try:
            await limiter.overview
        finally:
            limiter.overview = None
            if registry()._services.get(key) is not service:  # Settings reloaded meanwhile: ask again soon.
                limiter.overview_due.pop(key, None)
        if service.test_overview is before:
            continue
        for name, other in registry()._services.items():
            if _same_account(service.system.truenas, other.system.truenas):
                other.test_overview = service.test_overview.copy()
                limiter.overview_due[name] = asyncio.get_running_loop().time() + 6 * 3600


async def run_overviews(registry, history):
    while True:
        await asyncio.sleep(30)
        try:
            await read_due_overviews(registry, history)
        except Exception as exc:
            logger.warning("Self-test overview unavailable (%s).", type(exc).__name__)


class SystemNotConfiguredError(LookupError):
    """Raised when an explicitly selected system is not configured."""

    def __init__(self, system_id: str) -> None:
        self.system_id = system_id
        super().__init__(f'No system named "{system_id}" is configured.')


class InventoryRegistry:
    """Create and reuse one inventory service per configured system."""

    def __init__(
        self,
        settings: Settings,
        *,
        previous: InventoryRegistry | None = None,
        ssh_idle_seconds: float = 0.0,
    ) -> None:
        """Build the registry for ``settings``.

        ``previous`` is the registry of the settings this replaces after a
        config reload (#432). Its data stores are reused when their files did
        not move, and each system's new service takes over the previous
        service's appliance answers when the connection settings are the same,
        so a rename does not re-query every appliance.

        ``ssh_idle_seconds`` keeps each host's last SSH connection open that
        long for the next call. Only a registry that outlives one request
        should set it; a per-request registry would just leave it idle.
        """
        self.settings = settings
        self.ssh_idle_seconds = ssh_idle_seconds
        self._ssh_budget = previous._ssh_budget if previous is not None else SSHConnectionBudget()
        reuse_stores = previous is not None and previous.settings.paths == settings.paths
        if reuse_stores:
            assert previous is not None
            self.mapping_store = previous.mapping_store
            self.sas_fabric_alias_store = previous.sas_fabric_alias_store
            self.slot_detail_store = previous.slot_detail_store
        else:
            self.mapping_store = MappingStore(settings.paths.mapping_file)
            self.sas_fabric_alias_store = SasFabricAliasStore(settings.paths.sas_fabric_alias_file)
            self.slot_detail_store = SlotDetailStore(settings.paths.slot_detail_cache_file)
        self.profile_registry = ProfileRegistry(settings)
        system_ids = {system.id for system in settings.systems}
        if previous is None or {system.id for system in previous.settings.systems} != system_ids:
            removed = self.slot_detail_store.prune_unknown_systems(system_ids)
            if removed:
                logger.info("Pruned %d stale slot-detail cache rows for unknown systems.", removed)
        self._services: dict[str, InventoryService] = {}
        # Services of the replaced settings not yet taken over, one level deep
        # so a chain of reloads never keeps old registries alive.
        self._predecessors: dict[str, InventoryService] = {}
        if previous is not None:
            self._predecessors = {
                system_id: service
                for system_id, service in {**previous._predecessors, **previous._services}.items()
                if system_id in system_ids
            }

    def get_system(self, system_id: str | None) -> SystemConfig:
        selected_id = self.settings.default_system_id if system_id is None else system_id
        for system in self.settings.systems:
            if system.id == selected_id:
                return system
        if system_id is not None:
            raise SystemNotConfiguredError(system_id)
        return next(system for system in self.settings.systems if system.id == self.settings.default_system_id)

    def has_system(self, system_id: str) -> bool:
        return any(system.id == system_id for system in self.settings.systems)

    def peek_service(self, system_id: str) -> InventoryService | None:
        """Return the service whose cache answers for ``system_id``, building none.

        After a reload that is the replaced settings' service until the system
        is opened again, but only while its snapshots would carry over.
        """

        service = self._services.get(system_id)
        if service is not None:
            return service
        predecessor = self._predecessors.get(system_id)
        if predecessor is None or not self.has_system(system_id):
            return None
        return predecessor if self._snapshots_still_valid(predecessor, self.get_system(system_id)) else None

    def printed_bay(self, system_id: str, slot: int, enclosure_id: str) -> str | None:
        """The number printed on a bay of any configured system, without starting its service (#2061)."""
        if not self.has_system(system_id):
            return None
        service = self.peek_service(system_id)
        if service is not None:
            return service.printed_bay(slot, enclosure_id)
        return printed_bay_of_shelf(self.profile_registry, self.get_system(system_id), slot, enclosure_id, {})

    def get_service(self, system_id: str | None) -> InventoryService:
        system = self.get_system(system_id)
        service = self._services.get(system.id)
        if service is None:
            if system.truenas.platform == "proxmox":
                api_client = ProxmoxClient(system.truenas)
            elif system.truenas.platform == "quantastor":
                api_client = QuantastorRESTClient(system.truenas)
            else:
                api_client = TrueNASWebsocketClient(system.truenas, system_id=system.id)
            service = InventoryService(
                settings=self.settings,
                system=system,
                truenas_client=api_client,
                ssh_probe=SSHProbe(
                    system.ssh, idle_seconds=self.ssh_idle_seconds, budget=self._ssh_budget,
                    **ssh_connect_options(self.settings.app),
                ),
                bmc_service=SupermicroBMCService(system.bmc) if system.bmc.enabled else None,
                mapping_store=self.mapping_store,
                profile_registry=self.profile_registry,
                slot_detail_store=self.slot_detail_store,
                sas_fabric_alias_store=self.sas_fabric_alias_store,
            )
            predecessor = self._predecessors.pop(system.id, None)
            if predecessor is not None:
                service.adopt_caches_from(
                    predecessor,
                    keep_snapshots=self._snapshots_still_valid(predecessor, system),
                )
            self._services[system.id] = service
        return service

    def _snapshots_still_valid(self, predecessor: InventoryService, system: SystemConfig) -> bool:
        """True when nothing a cached snapshot of ``system`` was built from changed.

        The list of system names in each snapshot is refreshed when it is
        carried over, so renaming one system keeps the others' snapshots.
        """
        previous_settings = predecessor.settings
        return (
            predecessor.system == system
            and previous_settings.layout == self.settings.layout
            and previous_settings.profiles == self.settings.profiles
            and [item.id for item in previous_settings.systems] == [item.id for item in self.settings.systems]
        )

    async def prewarm_all(self, *, warm_smart: bool = False) -> None:
        systems = self.settings.systems
        # Limit concurrent startup reads across appliances.
        semaphore = asyncio.Semaphore(4)

        async def _warm_one(system_id: str) -> None:
            async with semaphore:
                await self.get_service(system_id).prewarm_cache(warm_smart=warm_smart)

        results = await asyncio.gather(*(_warm_one(system.id) for system in systems), return_exceptions=True)
        for system, result in zip(systems, results):
            if isinstance(result, BaseException):
                logger.warning("Startup inventory prewarm failed for system %s (%s).", system.id, type(result).__name__)
