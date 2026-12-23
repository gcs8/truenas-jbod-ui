"""Redfish fields the BMC reader consumes are type-checked (Refs #1312).

A Redfish resource that is a JSON object but carries a wrong-typed field the
reader uses must end as the typed ``response_invalid`` failure and the fixed
BMC warning, never as an internal error. Synthetic in-memory replies only.
"""

from __future__ import annotations

import http.client
import io
import json
import socket
import unittest
from email.message import Message
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError

from app.config import BMCConfig
from app.services.supermicro_bmc import BMCInventory, SupermicroBMCService
from app.services.truenas_ws import (
    LOCAL_FAILURE_CATEGORY,
    LocalServiceError,
    TrueNASAPIError,
    classify_remote_failure,
    is_local_failure_message,
)

SYSTEM_PATH = "/redfish/v1/Systems/1"
STORAGE_PATH = "/redfish/v1/Systems/1/Storage"
SIMPLE_STORAGE_1 = "/redfish/v1/Systems/1/SimpleStorage/1"
SIMPLE_STORAGE_2 = "/redfish/v1/Systems/1/SimpleStorage/2"
REDFISH_UNAVAILABLE = "BMC Redfish inventory unavailable."
FALLBACK_UNUSABLE = "BMC Redfish storage fallback returned an unusable response."


class _Response:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self, *_args: object) -> bytes:
        return self._body


class _RedfishOpener:
    """Answers each Redfish path from an in-memory table of JSON objects."""

    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies
        self.paths: list[str] = []

    def open(self, request, timeout=None) -> _Response:  # noqa: ARG002 - opener signature
        path = request.full_url.split("://", 1)[1].split("/", 1)[1]
        path = "/" + path
        self.paths.append(path)
        if path not in self.replies:
            raise OSError("synthetic: no such resource")
        return _Response(json.dumps(self.replies[path]).encode("utf-8"))


def _service() -> SupermicroBMCService:
    return SupermicroBMCService(
        BMCConfig(enabled=True, host="bmc.example.test", username="synthetic-user", password="synthetic-password")
    )


class RedfishSystemFieldTypeTests(unittest.TestCase):
    def _fetch(self, system: dict[str, Any]):
        service = _service()
        opener = _RedfishOpener({SYSTEM_PATH: system, STORAGE_PATH: {}})
        with (
            patch.object(service, "_build_https_opener", return_value=opener),
            patch.object(service, "_populate_web_inventory"),
        ):
            return service.fetch_inventory()

    def test_wrong_typed_system_text_field_is_response_invalid(self) -> None:
        for key, value in (("Model", []), ("SerialNumber", 5), ("IndicatorLED", {"x": 1}), ("Model", True)):
            with self.subTest(key=key, value=value):
                system: dict[str, Any] = {"Model": "synthetic-model", "SerialNumber": "SYN-0001", "IndicatorLED": "Off"}
                system[key] = value
                with self.assertLogs("app.services.supermicro_bmc", level="WARNING") as logs:
                    inventory = self._fetch(system)
                self.assertEqual(inventory.warnings, [REDFISH_UNAVAILABLE])
                self.assertIs(inventory.source_details["redfish_ok"], False)
                self.assertIsNone(inventory.system_model)
                self.assertTrue(any("category=response_invalid" in line for line in logs.output), logs.output)

    def test_reader_raises_typed_response_invalid(self) -> None:
        service = _service()
        opener = _RedfishOpener({SYSTEM_PATH: {"Model": []}, STORAGE_PATH: {}})
        with patch.object(service, "_build_https_opener", return_value=opener):
            with self.assertRaises(TrueNASAPIError) as caught:
                service._populate_redfish_inventory(BMCInventory())
        self.assertEqual(caught.exception.category, "response_invalid")
        self.assertEqual(classify_remote_failure(caught.exception)[0], "response_invalid")

    def test_valid_and_absent_text_fields_are_kept(self) -> None:
        inventory = self._fetch({"Model": " synthetic-model ", "SerialNumber": None})
        self.assertEqual(inventory.warnings, [])
        self.assertEqual(inventory.system_model, "synthetic-model")
        self.assertIsNone(inventory.system_serial)
        self.assertIsNone(inventory.system_indicator_led)
        self.assertIs(inventory.source_details["redfish_ok"], True)


class RedfishSimpleStorageFallbackTypeTests(unittest.TestCase):
    def _fetch(self, first: Any, second: Any | None = None):
        service = _service()
        replies: dict[str, Any] = {SYSTEM_PATH: {"Model": "synthetic-model"}, STORAGE_PATH: {}, SIMPLE_STORAGE_1: first}
        if second is not None:
            replies[SIMPLE_STORAGE_2] = second
        opener = _RedfishOpener(replies)
        with (
            patch.object(service, "_build_https_opener", return_value=opener),
            patch.object(service, "_populate_web_inventory", side_effect=TrueNASAPIError("synthetic web failure")),
            self.assertLogs("app.services.supermicro_bmc", level="WARNING"),
        ):
            return service.fetch_inventory()

    @staticmethod
    def _device(name: str, **overrides: Any) -> dict[str, Any]:
        device = {"Name": name, "Manufacturer": "Synthetic", "Model": "SYN-DISK", "Status": {"Health": "OK"}}
        device.update(overrides)
        return device

    def test_wrong_typed_fallback_member_is_reported_and_other_path_kept(self) -> None:
        good = {"Description": "SATA", "Devices": [self._device("Physical Drive 3")]}
        bad_cases = (
            {"Devices": "not-a-collection"},
            {"Devices": {"Name": "Physical Drive 1"}},
            {"Description": ["SATA"], "Devices": [self._device("Physical Drive 1")]},
            {"Devices": [self._device("Physical Drive 1", Model=[])]},
            {"Devices": [self._device("Physical Drive 1", Name=7)]},
            {"Devices": [self._device("Physical Drive 1", Status={"Health": 5})]},
            {"Devices": [self._device("Physical Drive 1"), self._device("Physical Drive 2", Manufacturer={})]},
        )
        for bad in bad_cases:
            with self.subTest(bad=bad):
                inventory = self._fetch(bad, good)
                self.assertIn(FALLBACK_UNUSABLE, inventory.warnings)
                # The unusable resource adds no partial drives; the usable one is kept.
                self.assertEqual([drive.slot_number for drive in inventory.drives], [3])
                self.assertEqual(inventory.drives[0].model, "SYN-DISK")

    def test_valid_fallback_devices_are_read(self) -> None:
        inventory = self._fetch(
            {"Description": "SATA", "Devices": [self._device("Physical Drive 1", Status=None), "skipped", None]},
            {"Devices": None},
        )
        self.assertNotIn(FALLBACK_UNUSABLE, inventory.warnings)
        self.assertEqual(len(inventory.drives), 1)
        drive = inventory.drives[0]
        self.assertEqual((drive.slot_number, drive.vendor, drive.model, drive.health, drive.interface_type),
                         (1, "Synthetic", "SYN-DISK", None, "SATA"))


class _HTTPErrorOpener:
    """Fails every request through the real ``HTTPError`` branch with one synthetic JSON body."""

    def __init__(self, code: int, body: Any) -> None:
        self.code = code
        self.body = json.dumps(body).encode("utf-8")

    def open(self, request, timeout=None):  # noqa: ARG002 - opener signature
        raise HTTPError(request.full_url, self.code, "synthetic", Message(), io.BytesIO(self.body))


class RedfishHTTPErrorMessageTypeTests(unittest.TestCase):
    MALFORMED_MESSAGES = ([], ["synthetic"], {}, {"text": "synthetic"}, 0, 7, 1.5, True, False)

    def _service_with(self, body: Any, code: int = 500):
        service = _service()
        return service, _HTTPErrorOpener(code, body)

    def test_wrong_typed_error_message_keeps_typed_http_failure(self) -> None:
        for message in self.MALFORMED_MESSAGES:
            with self.subTest(message=message):
                service, opener = self._service_with({"error": {"message": message}})
                with patch.object(service, "_build_https_opener", return_value=opener):
                    with self.assertRaises(TrueNASAPIError) as caught:
                        service._redfish_get_json(SYSTEM_PATH)
                self.assertEqual(caught.exception.category, "remote_error")
                self.assertEqual(caught.exception.code, 500)
                self.assertIsNone(caught.exception.reason)

    def test_wrong_typed_error_message_ends_as_fixed_inventory_warning(self) -> None:
        for message in self.MALFORMED_MESSAGES:
            with self.subTest(message=message):
                service, opener = self._service_with({"error": {"message": message}})
                with (
                    patch.object(service, "_build_https_opener", return_value=opener),
                    patch.object(service, "_populate_web_inventory"),
                    self.assertLogs("app.services.supermicro_bmc", level="WARNING") as logs,
                ):
                    inventory = service.fetch_inventory()
                self.assertEqual(inventory.warnings, [REDFISH_UNAVAILABLE])
                self.assertIs(inventory.source_details["redfish_ok"], False)
                self.assertTrue(any("category=remote_error" in line for line in logs.output), logs.output)

    def test_string_error_message_is_still_the_reason(self) -> None:
        service, opener = self._service_with({"error": {"message": " synthetic failure "}})
        with patch.object(service, "_build_https_opener", return_value=opener):
            with self.assertRaises(TrueNASAPIError) as caught:
                service._redfish_get_json(SYSTEM_PATH)
        self.assertEqual(caught.exception.category, "remote_error")
        self.assertEqual(caught.exception.reason, "synthetic failure")
        service, opener = self._service_with({"error": {"message": "synthetic failure"}})
        with (
            patch.object(service, "_build_https_opener", return_value=opener),
            patch.object(service, "_populate_web_inventory"),
            self.assertLogs("app.services.supermicro_bmc", level="WARNING"),
        ):
            inventory = service.fetch_inventory()
        self.assertEqual(inventory.warnings, [REDFISH_UNAVAILABLE])


class _FailingOpener:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def open(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self._exc


class BMCProtocolFailureTests(unittest.TestCase):
    """Malformed HTTP replies and unreadable Content-Length classify as response_invalid (#1953)."""

    PROTOCOL_ERRORS = (
        ("incomplete_read", http.client.IncompleteRead(b'{"Model":')),
        ("bad_status_line", http.client.BadStatusLine("garbage")),
    )
    LENGTH_ERROR = ValueError("Exceeds the limit (4300 digits) for integer string conversion")

    def _service(self, host: str = "bmc.example.test") -> SupermicroBMCService:
        return SupermicroBMCService(
            BMCConfig(enabled=True, host=host, username="synthetic-user", password="synthetic-password")
        )

    def test_redfish_protocol_errors_fall_back_to_web_inventory(self) -> None:
        for label, exc in self.PROTOCOL_ERRORS:
            with self.subTest(case=label):
                service = self._service()
                web_called: list[bool] = []
                with (
                    patch.object(service, "_build_https_opener", return_value=_FailingOpener(exc)),
                    patch.object(
                        service, "_populate_web_inventory", side_effect=lambda _inv: web_called.append(True)
                    ),
                    self.assertLogs("app.services.supermicro_bmc", level="WARNING") as logs,
                ):
                    inventory = service.fetch_inventory()
                self.assertEqual(web_called, [True])
                self.assertEqual(inventory.warnings, [REDFISH_UNAVAILABLE])
                self.assertIs(inventory.source_details["redfish_ok"], False)
                self.assertTrue(any("category=response_invalid" in line for line in logs.output), logs.output)

    def test_web_protocol_errors_are_classified_and_trigger_simple_storage_fallback(self) -> None:
        for label, exc in self.PROTOCOL_ERRORS:
            opener = _FailingOpener(exc)
            service = self._service()
            calls = (
                ("login", lambda: service._open_web_session()),
                ("post", lambda: service._post_web_text(opener, "/cgi/op.cgi", {"op": "misc_uid"}, csrf="tok", referer="https://bmc.example.test/")),
                ("fetch", lambda: service._fetch_web_text(opener, "https://bmc.example.test/cgi/url_redirect.cgi")),
                ("identify", lambda: service.set_drive_identify(0, 1, True)),
            )
            with patch.object(service, "_build_https_opener", return_value=opener):
                for name, call in calls:
                    with self.subTest(case=label, call=name):
                        with self.assertRaises(TrueNASAPIError) as caught:
                            call()
                        self.assertEqual(caught.exception.category, "response_invalid")
            fallback_called: list[bool] = []
            with (
                patch.object(service, "_populate_redfish_inventory"),
                patch.object(service, "_build_https_opener", return_value=opener),
                patch.object(
                    service,
                    "_populate_redfish_simple_storage_fallback",
                    side_effect=lambda _inv: fallback_called.append(True),
                ),
                self.assertLogs("app.services.supermicro_bmc", level="WARNING"),
            ):
                inventory = service.fetch_inventory()
            self.assertEqual(fallback_called, [True])
            self.assertIs(inventory.source_details["web_xml_ok"], False)

    def _stub_getresponse(self, exc: BaseException):
        return (
            patch.object(http.client.HTTPSConnection, "connect", lambda _self: None),
            patch.object(http.client.HTTPConnection, "connect", lambda _self: None),
            patch.object(http.client.HTTPConnection, "request", lambda _self, *_a, **_k: None),
            patch.object(http.client.HTTPConnection, "getresponse", side_effect=exc),
        )

    def test_unreadable_content_length_falls_back_on_https_and_http(self) -> None:
        for host in ("bmc.example.test", "http://bmc.example.test"):
            with self.subTest(host=host):
                service = self._service(host)
                web_called: list[bool] = []
                p1, p2, p3, p4 = self._stub_getresponse(self.LENGTH_ERROR)
                with (
                    p1,
                    p2,
                    p3,
                    p4,
                    patch.object(
                        service, "_populate_web_inventory", side_effect=lambda _inv: web_called.append(True)
                    ),
                    self.assertLogs("app.services.supermicro_bmc", level="WARNING") as logs,
                ):
                    inventory = service.fetch_inventory()
                self.assertEqual(web_called, [True])
                self.assertEqual(inventory.warnings, [REDFISH_UNAVAILABLE])
                self.assertIs(inventory.source_details["redfish_ok"], False)
                self.assertTrue(any("category=response_invalid" in line for line in logs.output), logs.output)

                opener = service._build_https_opener()
                scheme = "http" if host.startswith("http://") else "https"
                p1, p2, p3, p4 = self._stub_getresponse(self.LENGTH_ERROR)
                with p1, p2, p3, p4:
                    for name, call in (
                        ("login", lambda: service._open_web_session()),
                        ("post", lambda: service._post_web_text(opener, "/cgi/op.cgi", {"op": "misc_uid"}, csrf="tok", referer=f"{scheme}://bmc.example.test/")),
                        ("fetch", lambda: service._fetch_web_text(opener, f"{scheme}://bmc.example.test/cgi/url_redirect.cgi")),
                    ):
                        with self.subTest(host=host, call=name):
                            with self.assertRaises(TrueNASAPIError) as caught:
                                call()
                            self.assertEqual(caught.exception.category, "response_invalid")

    def test_value_error_while_sending_still_escapes(self) -> None:
        service = self._service()
        with (
            patch.object(http.client.HTTPSConnection, "connect", lambda _self: None),
            patch.object(http.client.HTTPConnection, "request", side_effect=ValueError("bad header")),
        ):
            with self.assertRaises(ValueError):
                service._redfish_get_json(SYSTEM_PATH)

    def test_working_bmc_host_urls_are_accepted(self) -> None:
        class _BytesSocket:
            def __init__(self, payload: bytes) -> None:
                self._buf = io.BytesIO(payload)

            def makefile(self, _mode: str) -> io.BytesIO:
                return self._buf

        def make_ok(body: bytes):
            raw = (
                f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n"
                f"Set-Cookie: SID=synthetic; Path=/\r\n\r\n"
            ).encode("latin-1") + body

            def fake_getresponse(_self):
                resp = http.client.HTTPResponse(_BytesSocket(raw))
                resp.begin()
                return resp

            return fake_getresponse

        working_hosts = (
            "http://192.0.2.5:",
            "https://192.0.2.5:",
            "http://192.0.2.5:/",
            "http://bmc.example.test:",
            "bmc.example.test:",
            "http://[::1]:",
            "http://büro-bmc.example.test",
            "https://büro-bmc.example.test:8443",
            "büro-bmc.example.test",
            "http://münchen.example.test:",
            "https://[2001:db8::1]:8443",
            "https://bmc.example.test/proxy/bmc1?target=1",
        )
        with (
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS called")),
            patch.object(socket, "create_connection", side_effect=AssertionError("connect called")),
            patch.object(http.client.HTTPConnection, "connect", lambda _self: None),
            patch.object(http.client.HTTPSConnection, "connect", lambda _self: None),
            patch.object(http.client.HTTPConnection, "send", lambda _self, _data: None),
            patch.object(http.client.HTTPSConnection, "send", lambda _self, _data: None),
        ):
            for host in working_hosts:
                with self.subTest(host=host):
                    service = self._service(host)
                    with patch.object(http.client.HTTPConnection, "getresponse", make_ok(b'{"Model": "SYNTH"}')):
                        self.assertEqual(service._redfish_get_json(SYSTEM_PATH), {"Model": "SYNTH"})
                    page = b'SmcCsrfInsert("CSRF-TOKEN", "tok-1")'
                    xml_ok = b'<IPMI><RESULT STATUS="SUCCESS"/></IPMI>'
                    with patch.object(http.client.HTTPConnection, "getresponse", make_ok(page)):
                        opener, csrf = service._open_web_session()
                        self.assertIsNotNone(opener)
                        self.assertEqual(csrf, "tok-1")
                    replies = iter((page, page, xml_ok))
                    with patch.object(
                        http.client.HTTPConnection,
                        "getresponse",
                        lambda _self: make_ok(next(replies))(_self),
                    ):
                        service.set_drive_identify(0, 1, True)

    def test_malformed_bmc_host_url_reports_local_configuration_error(self) -> None:
        bad_hosts = (
            "https://[::1",
            "https://[2001:db8::1",
            "https://[zz]",
            "http://::1:8080",
            "https://",
            "https:///path",
            "https://bmc..example.test",
            "https://bmc\u200b.example.test",
            "https://bmc\x00.example.test",
            "https://bmc\x7f.example.test",
            "https://bmc\x80.example.test",
            "https://bmc\xa0.example.test",
            "http://bmc.example.test/büro",
            "http://bmc.example.test/?q=büro",
            "http://日本語.example.test",
            "ftp://bmc.example.test",
            "https://bmc.example.test:abc",
            "https://bmc.example.test:99999",
            "https://bmc.example.test:0",
            "https://bmc.example.test/bad space",
            "bmc example",
        )
        with (
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS called")),
            patch.object(socket, "create_connection", side_effect=AssertionError("connect called")),
        ):
            for host in bad_hosts:
                with self.subTest(host=host):
                    service = self._service(host)
                    web_called: list[bool] = []
                    with patch.object(
                        service, "_populate_web_inventory", side_effect=lambda _inv: web_called.append(True)
                    ):
                        with self.assertRaises(LocalServiceError) as caught:
                            service.fetch_inventory()
                    self.assertEqual(str(caught.exception), "BMC host URL is invalid.")
                    self.assertNotIn(host, str(caught.exception))
                    self.assertEqual(classify_remote_failure(caught.exception), (LOCAL_FAILURE_CATEGORY, None))
                    self.assertTrue(is_local_failure_message(caught.exception))
                    self.assertEqual(web_called, [])

                    opener = service._build_https_opener()
                    for name, call in (
                        ("redfish", lambda: service._redfish_get_json(SYSTEM_PATH)),
                        ("login", lambda: service._open_web_session()),
                        ("post", lambda: service._post_web_text(opener, "/cgi/op.cgi", {"op": "misc_uid"}, csrf="tok", referer=f"{host}/")),
                        ("fetch", lambda: service._fetch_web_text(opener, f"{host}/cgi/url_redirect.cgi")),
                        ("identify", lambda: service.set_drive_identify(0, 1, True)),
                    ):
                        with self.subTest(host=host, call=name):
                            with self.assertRaises(LocalServiceError) as caught:
                                call()
                            self.assertEqual(str(caught.exception), "BMC host URL is invalid.")
                            self.assertNotIn(host, str(caught.exception))
                            self.assertEqual(classify_remote_failure(caught.exception), (LOCAL_FAILURE_CATEGORY, None))

    def test_bad_bmc_redirect_stays_a_bmc_fault(self) -> None:
        class _BytesSocket:
            def __init__(self, payload: bytes) -> None:
                self._buf = io.BytesIO(payload)

            def makefile(self, _mode: str) -> io.BytesIO:
                return self._buf

        def make_redirect(location: str):
            raw = (
                f"HTTP/1.1 302 Found\r\n"
                f"Location: {location}\r\n"
                f"Content-Length: 0\r\n\r\n"
            ).encode("latin-1")

            def fake_getresponse(_self):
                resp = http.client.HTTPResponse(_BytesSocket(raw))
                resp.begin()
                return resp

            return fake_getresponse

        cases = (
            ("https://bmc.example.test:badport/redfish/v1/Systems/1", "remote_error", 302, None),
            ("https://bmc.example.test/bad space", "remote_error", 302, None),
            ("https://bmc.example.test/bad\x7fpath", "remote_error", 302, None),
            ("https://[::1/x", "remote_error", 302, None),
            ("http://[zz]/x", "remote_error", 302, None),
            (
                "https://bmc.example.test/next",
                "response_invalid",
                None,
                http.client.InvalidURL("URL can't contain control characters"),
            ),
        )
        orig_putrequest = http.client.HTTPSConnection.putrequest
        for location, expected_category, expected_code, hop_error in cases:
            with self.subTest(location=location, hop_error=type(hop_error).__name__ if hop_error else None):
                service = self._service("https://bmc.example.test")

                def make_putrequest(err: BaseException | None):
                    calls = 0

                    def spy_putrequest(conn, method, url, *args, **kwargs):
                        nonlocal calls
                        calls += 1
                        if err is not None and calls == 2:
                            raise err
                        return orig_putrequest(conn, method, url, *args, **kwargs)

                    return spy_putrequest

                with (
                    patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS called")),
                    patch.object(socket, "create_connection", side_effect=AssertionError("connect called")),
                    patch.object(http.client.HTTPSConnection, "connect", lambda _self: None),
                    patch.object(http.client.HTTPSConnection, "send", lambda _self, _data: None),
                    patch.object(http.client.HTTPSConnection, "putrequest", make_putrequest(hop_error)),
                    patch.object(http.client.HTTPConnection, "getresponse", make_redirect(location)),
                ):
                    with self.assertRaises(TrueNASAPIError) as caught:
                        service._redfish_get_json(SYSTEM_PATH)
                    self.assertNotIsInstance(caught.exception, LocalServiceError)
                    self.assertEqual(caught.exception.category, expected_category)
                    self.assertEqual(caught.exception.code, expected_code)

                if location in ("https://[::1/x", "http://[zz]/x"):
                    with (
                        patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS called")),
                        patch.object(socket, "create_connection", side_effect=AssertionError("connect called")),
                        patch.object(http.client.HTTPSConnection, "connect", lambda _self: None),
                        patch.object(http.client.HTTPSConnection, "send", lambda _self, _data: None),
                        patch.object(http.client.HTTPConnection, "getresponse", make_redirect(location)),
                    ):
                        for op_name, call in (
                            ("login", lambda: service._open_web_session()),
                            ("identify", lambda: service.set_drive_identify(0, 1, True)),
                        ):
                            with self.subTest(location=location, op=op_name):
                                with self.assertRaises(TrueNASAPIError) as caught:
                                    call()
                                self.assertNotIsInstance(caught.exception, LocalServiceError)
                                self.assertEqual(caught.exception.category, "remote_error")
                                self.assertEqual(caught.exception.code, 302)

                web_called: list[bool] = []
                with (
                    patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS called")),
                    patch.object(socket, "create_connection", side_effect=AssertionError("connect called")),
                    patch.object(http.client.HTTPSConnection, "connect", lambda _self: None),
                    patch.object(http.client.HTTPSConnection, "send", lambda _self, _data: None),
                    patch.object(http.client.HTTPSConnection, "putrequest", make_putrequest(hop_error)),
                    patch.object(http.client.HTTPConnection, "getresponse", make_redirect(location)),
                    patch.object(
                        service, "_populate_web_inventory", side_effect=lambda _inv: web_called.append(True)
                    ),
                    self.assertLogs("app.services.supermicro_bmc", level="WARNING") as logs,
                ):
                    inventory = service.fetch_inventory()
                self.assertEqual(web_called, [True])
                self.assertEqual(inventory.warnings, [REDFISH_UNAVAILABLE])
                self.assertIs(inventory.source_details["redfish_ok"], False)
                self.assertTrue(any(f"category={expected_category}" in line for line in logs.output), logs.output)


if __name__ == "__main__":
    unittest.main()
