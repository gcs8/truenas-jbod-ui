"""Render the shipping templates with synthetic Admin and inventory state."""
import json
import sys

from admin_service.services.account_bootstrap import _BOOTSTRAP_REFUSALS
from app.config import Settings
from app.models.domain import PlatformCapability
from app.services.public_demo_fixture import build_public_demo_snapshot_bundle, load_public_demo_fixture
from scripts.build_ui_crawl_fixture import ADMIN_BOOTSTRAP, live_snapshot, render_admin, render_main


def main():
    request = json.load(sys.stdin)
    if "grant" not in request:
        state = dict(ADMIN_BOOTSTRAP, systems=[], default_system_id=None, admin={}, ssh_keys=[])
        print(json.dumps({"state": state, "html": render_admin(state), "guidance": _BOOTSTRAP_REFUSALS}))
        return
    bundle = build_public_demo_snapshot_bundle(fixture=load_public_demo_fixture(), settings=Settings())
    snapshot = live_snapshot(bundle, platform=request["platform"], ssh=True)
    snapshot.selected_system_label = "Robot system"
    snapshot.systems = [option.model_copy(update={"label": snapshot.selected_system_label, "platform": request["platform"]})
                        for option in snapshot.systems if option.id == snapshot.selected_system_id]
    snapshot.capabilities["write_rules_installed"] = PlatformCapability(**request["grant"])
    print(json.dumps({
        "pages": {"ui:/": render_main(bundle, snapshot=snapshot, history_configured=False)},
        "api": {"ui:/api/inventory": snapshot.model_dump(mode="json"),
                "ui:/api/storage-views": bundle.storage_view_runtime.model_dump(mode="json")},
    }))


if __name__ == "__main__":
    main()
