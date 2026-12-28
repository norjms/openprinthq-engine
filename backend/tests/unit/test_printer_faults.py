"""The printer's own code and words reach the alarm feed, for every transport that sends any."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from backend.app.services import alarm_feed as af
from backend.app.services.anycubic.anycubic_client import _said
from backend.app.services.bambu_mqtt import PrinterState
from backend.app.services.duet.status_map import apply_duet_status
from backend.app.services.elegoo.status_map import apply_cc2_status, apply_sdcp_status
from backend.app.services.klipper.moonraker_client import MoonrakerClient, exceptions_as_faults
from backend.app.services.octoprint.octoprint_client import PrusaLinkClient
from backend.app.services.octoprint.status_map import apply_octoprint_status


def alarms(state, source):
    return [(a.code, a.severity, a.message) for a in af.active_alarms(state, source)]


def klipper():
    c = MoonrakerClient(ip_address="10.0.0.5", model="voron_2.4_350", serial_number="klipper:test")
    c._apply_and_signal(
        {"webhooks": {"state": "ready", "state_message": "Printer is ready"}, "print_stats": {"state": "standby"}}
    )
    return c


class TestKlipper:
    def test_a_shutdown_gives_klippers_reason_and_lasts_until_it_is_ready(self):
        c = klipper()
        assert alarms(c.state, "klipper") == []
        c._handle_message(json.dumps({"jsonrpc": "2.0", "method": "notify_klippy_shutdown"}))
        assert [a[0] for a in alarms(c.state, "klipper")] == ["klippy_shutdown"]
        why = "MCU 'mcu' shutdown: Timer too close\nThis often indicates the host computer is overloaded."
        c._apply_and_signal({"webhooks": {"state": "shutdown", "state_message": why}})
        assert alarms(c.state, "klipper") == [("klippy_shutdown", "fatal", why)]
        c._apply_and_signal({"extruder": {"temperature": 25.0}})  # it still answers while it is shut down
        assert alarms(c.state, "klipper") == [("klippy_shutdown", "fatal", why)]
        c._apply_and_signal({"webhooks": {"state": "ready", "state_message": "Printer is ready"}})
        assert alarms(c.state, "klipper") == []

    def test_a_config_error_at_start(self):
        c = klipper()
        c._apply_and_signal(
            {"webhooks": {"state": "error", "state_message": "Section 'fan' is not a valid config section"}}
        )
        assert alarms(c.state, "klipper") == [("klippy_error", "fatal", "Section 'fan' is not a valid config section")]

    def test_a_console_error_explains_a_print_that_failed_without_a_message(self):
        c = klipper()
        say = lambda line: c._handle_message(json.dumps({"method": "notify_gcode_response", "params": [line]}))  # noqa: E731
        say("!! Must home axis first")
        assert alarms(c.state, "klipper") == []  # not printing: somebody's typing
        c._apply_and_signal({"print_stats": {"state": "printing", "filename": "x.gcode"}})
        say("// probe at 10,10 is z=0.1")
        say("!! Move out of range: 351.000 10.000 5.000 [0.000]")
        c._apply_and_signal({"print_stats": {"state": "error", "filename": "x.gcode", "message": ""}})
        assert alarms(c.state, "klipper")[0][2] == "Move out of range: 351.000 10.000 5.000 [0.000]"

    def test_creality_says_why_it_paused(self):
        c = klipper()
        c._apply_and_signal({"print_stats": {"state": "printing", "filename": "x.gcode"}})
        line = '{"code":"key835", "msg":"filament error", "values":[]}'
        c._handle_message(json.dumps({"method": "notify_gcode_response", "params": ["!! " + line]}))
        c._apply_and_signal({"print_stats": {"state": "paused"}})
        assert alarms(c.state, "klipper") == [("print_error", "serious", line)]
        c._apply_and_signal({"print_stats": {"state": "printing"}})
        c._apply_and_signal({"print_stats": {"state": "paused"}})  # paused by hand later on
        assert alarms(c.state, "klipper") == []

    def test_snapmaker_u1_exceptions(self):
        c = klipper()
        c._has_exceptions = True
        assert "exception_manager" in c._subscribe_objects()
        raised = [{"id": 523, "index": 1, "code": 0, "level": 2, "message": "e1 filament runout"}]
        c._apply_and_signal({"exception_manager": {"exceptions": raised}})
        assert alarms(c.state, "klipper") == [("0002-0523-0001-0000", "serious", "e1 filament runout")]
        c._apply_and_signal({"extruder": {"temperature": 25.0}})
        assert len(alarms(c.state, "klipper")) == 1
        c._apply_and_signal({"exception_manager": {"exceptions": []}})
        assert alarms(c.state, "klipper") == []
        assert exceptions_as_faults([{"id": "x"}, None, {"level": 3, "id": 526, "index": 0, "code": 2}]) == [
            {"code": "0003-0526-0000-0002", "message": None, "severity": "fatal"}
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "told,want",
    [
        ({"ok": False, "message": "Thermal error on the bed"}, "Thermal error on the bed"),
        ({"ok": True, "message": "OK"}, "The printer reports an error"),
        (None, "The printer reports an error"),
    ],
)
async def test_prusalink_message(told, want):
    printer = {"state": "ERROR", **({"status_printer": told} if told is not None else {})}

    class Http:
        async def get(self, url):
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"printer": printer})

    c = PrusaLinkClient(ip_address="10.0.0.6", serial_number="prusalink:test")
    apply_octoprint_status(c.state, *await c._fetch_status(Http()))
    assert alarms(c.state, "prusalink") == [("printer_error", "serious", want)]


def test_octoprint_words_its_error():
    s = PrinterState()
    said = "Error: Thermal Runaway, system stopped! Heater_ID: 0"
    apply_octoprint_status(s, {"state": {"text": said, "flags": {"error": True}}}, {})
    assert alarms(s, "octoprint") == [("printer_error", "serious", said)]
    apply_octoprint_status(s, {"state": {"text": "Operational", "flags": {"operational": True}}}, {})
    assert alarms(s, "octoprint") == []


def test_duet_heater_fault_and_message_box():
    s = PrinterState()
    apply_duet_status(s, {"heat": {"heaters": [{"state": "off"}, {"state": "fault"}]}, "state": {"status": "idle"}})
    assert alarms(s, "duet") == [("heater_fault_1", "fatal", "Heating fault on heater 1")]
    box = {"title": "Filament error", "message": "Extruder 0 reports noFilament"}
    apply_duet_status(s, {"heat": {"heaters": []}, "state": {"status": "paused", "messageBox": box}})
    assert alarms(s, "duet") == [("message_box", "warning", "Filament error Extruder 0 reports noFilament")]
    apply_duet_status(s, {"heat": {"heaters": []}, "state": {"status": "idle"}})
    assert alarms(s, "duet") == []


def test_elegoo_numbers():
    s = PrinterState()
    apply_sdcp_status(s, {"CurrentStatus": [0], "PrintInfo": {"Status": 0, "ErrorNumber": 3}})
    assert [a[0] for a in alarms(s, "elegoo")] == ["FILE-3"]
    apply_sdcp_status(s, {"CurrentStatus": [0], "PrintInfo": {"Status": 0, "ErrorNumber": 0}})
    assert alarms(s, "elegoo") == []
    apply_cc2_status(s, {"machine_status": {"status": 1, "exception_status": [109, 1026]}})
    assert [a[0] for a in alarms(s, "elegoo_cc2")] == ["109", "1026"]
    apply_cc2_status(s, {"machine_status": {"status": 1, "exception_status": []}})
    assert alarms(s, "elegoo_cc2") == []


def test_anycubic_words():
    assert _said("done") == "" and _said("filament broken") == "filament broken"


def test_a_bambu_code_without_text_is_not_left_bare():
    err = SimpleNamespace(attr=0x7F7F0000, code="0x7F7F", severity=2, message="", description=None, full_code=None)
    [a] = af.active_alarms(SimpleNamespace(connected=True, state="IDLE", hms_errors=[err], raw_data={}), "bambu")
    assert a.message == "Unknown error (code 7F7F-7F7F)"
