"""A made-up Supermicro BMC on a local socket, with its web sessions counted. Synthetic data only."""

from __future__ import annotations

import contextlib
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

from app.config import BMCConfig

STORAGE_PAGE = '<script>SmcCsrfInsert ("CSRF-TOKEN", "synthetic-token");</script>'
DRIVES = "Get_BrcmStorCtrlPhyDrvInfo.XML"


def drive(slot: int, *, serial: str | None = None) -> str:
    return (f'<HDD Vendor="SYNTHETIC" ModelName="SYN-DISK" SN="{serial or f"SANITIZED-{slot}"}" '
            f'Status="1" SlotNumber="{slot:x}" EnclosureID="fc"/>')


class FakeBMC:
    """``controllers`` is the disk list of each RAID controller; None is a controller without a list in its reply."""

    def __init__(self, controllers: list[list[int] | None], *, redfish_devices: list[dict[str, Any]] | None = None) -> None:
        self.controllers, self.redfish_devices = controllers, redfish_devices
        # Operation or path -> HTTP status, the body to send instead, seconds to wait, or None to hang up.
        self.fail: dict[str, Any] = {}
        self.sign_out_delay = 0.0
        self.uid = False
        self.sessions: set[str] = set()
        self.opened = self.most_open = 0
        self.operations: list[str] = []
        self.lights: list[tuple[str, str]] = []  # (controller,index) and on or off, as sent
        self.release = threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:
                fake.answer(self, {})

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                fake.answer(self, {key: values[0] for key, values in parse_qs(body).items()})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    def config(self) -> BMCConfig:
        return BMCConfig(enabled=True, host=f"http://127.0.0.1:{self.server.server_port}", username="synthetic",
                         password="synthetic", timeout_seconds=5)

    def answer(self, request: BaseHTTPRequestHandler, form: dict[str, str]) -> None:
        path = request.path.split("?")[0]
        name = form.get("op", path)
        self.operations.append(name)
        session = (request.headers.get("Cookie") or "").removeprefix("SID=")
        cookie = None
        if path == "/cgi/login.cgi":
            cookie = uuid.uuid4().hex
            self.sessions.add(cookie)
            self.opened += 1
            self.most_open = max(self.most_open, len(self.sessions))
        elif path == "/cgi/logout.cgi" and name not in self.fail:
            self.release.wait(self.sign_out_delay)
            self.sessions.discard(session)
        outcome = self.fail.get(name, self.fail.get(f"{name} {form.get('r', '')}".strip(), 200))
        if outcome is None:
            request.close_connection = True
            return
        if isinstance(outcome, float):
            self.release.wait(outcome)
        status = outcome if isinstance(outcome, int) else 200
        if path.startswith("/cgi/") and path != "/cgi/login.cgi" and session not in self.sessions and "logout" not in path:
            status = 401
        body = outcome if isinstance(outcome, str) else self.body(path, form)
        if body is None and status == 200:
            status = 404
        data = (body or "").encode()
        request.send_response(status)
        if cookie:
            request.send_header("Set-Cookie", f"SID={cookie}")
        request.send_header("Content-Length", str(len(data)))
        with contextlib.suppress(OSError):  # The client may have stopped waiting.
            request.end_headers()
            request.wfile.write(data)

    def body(self, path: str, form: dict[str, str]) -> str | None:
        operation = form.get("op")
        if path == "/redfish/v1/Systems/1":
            return json.dumps({"Model": "SYNTHETIC-HOST"})
        if path == "/redfish/v1/Systems/1/SimpleStorage/1" and self.redfish_devices is not None:
            return json.dumps({"Devices": self.redfish_devices})
        if path.startswith("/redfish/"):
            return None
        if operation == "misc_uid":
            self.uid = form["uid_setting"] == "1"
            return "ok"
        if operation == "Get_BrcmStorCtrlAttr.XML":
            return f'<IPMI><BrcmStorCtrlAttr ctrl_found_num="{len(self.controllers)}"/></IPMI>'
        if operation == "GET_UID_STATUS.XML":
            return f'<IPMI><UID_INFO uid_status="{int(self.uid)}"/></IPMI>'
        if operation == "Set_BrcmStorCtrlPhyDrvLocate.XML":
            self.lights.append((form["r"], form["active"]))
            return '<IPMI><RESULT STATUS="SUCCESS"/></IPMI>'
        if operation == DRIVES:
            slots = self.controllers[int(form["r"].strip("()").split(",")[0])]
            return "<IPMI/>" if slots is None else f"<IPMI><HDDInfo>{''.join(map(drive, slots))}</HDDInfo></IPMI>"
        return "<IPMI/>" if operation else STORAGE_PAGE
