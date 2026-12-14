"""Run the UI with only the unrelated NAS WebSocket inventory feed stubbed.

The fixture has sshd and midclt, but no middleware WebSocket server. Keep
real SSH discovery, config reload, receipt reads, projection and routes.
"""
from app.main import app
from app.services.truenas_ws import TrueNASRawData, TrueNASWebsocketClient


async def empty_inventory(self):
    return TrueNASRawData(enclosures=[], disks=[], pools=[], disk_temperatures={}, smart_test_results=[])


TrueNASWebsocketClient.fetch_all = empty_inventory
__all__ = ["app"]
