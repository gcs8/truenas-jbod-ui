"""Clearing a bay answers "ok" and says whether there was an assignment to remove."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app import main as app_main
from app import routes as app_routes
from app.models.domain import InventorySnapshot


class MappingClearResultTests(unittest.TestCase):
    def test_clear_answers_ok_and_says_whether_an_assignment_was_removed(self) -> None:
        clear_route = next(
            route
            for route in app_main.app.routes
            if getattr(route, "path", "") == "/api/slots/{slot}/mapping"
            and "DELETE" in (getattr(route, "methods", None) or set())
        )
        for cleared in (True, False):
            with self.subTest(cleared=cleared):
                service = Mock()
                service.system.id = "system-a"
                service.system.truenas.platform = "core"
                service.clear_mapping = AsyncMock(return_value=cleared)
                service.get_snapshot = AsyncMock(
                    return_value=InventorySnapshot(slots=[], refresh_interval_seconds=30, selected_enclosure_id="enc-a")
                )
                registry = Mock()
                registry.get_service.return_value = service
                with (
                    patch.object(app_routes, "get_inventory_registry", return_value=registry),
                    patch.object(app_routes, "ensure_slot_bounds"),
                    patch.object(app_routes, "add_perf_metadata"),
                ):
                    response = asyncio.run(
                        clear_route.endpoint(
                            slot=2,
                            system_id="system-a",
                            enclosure_id="enc-a",
                            expected_revision="b" * 64,
                        )
                    )
                payload = json.loads(response.body)
                self.assertEqual(response.status_code, 200)
                # The page reads "ok": false as a failed request, whatever the status is.
                self.assertIs(payload["ok"], True)
                self.assertIs(payload.get("cleared"), cleared)
                self.assertIn("snapshot", payload)


if __name__ == "__main__":
    unittest.main()
