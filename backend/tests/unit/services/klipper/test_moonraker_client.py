"""Tests for MoonrakerClient transition detection + control surface.

These exercise the synchronous status-application and callback logic without
opening a websocket (no event loop / network needed).
"""

import asyncio
import json

from backend.app.services.klipper.moonraker_client import MoonrakerClient
from backend.app.services.printer_client import PrinterClient


def _client():
    events = {"start": [], "complete": [], "running": [], "layer": [], "bed": []}
    c = MoonrakerClient(
        ip_address="10.0.0.5",
        model="voron_2.4_350",
        serial_number="klipper:test",
        on_print_start=lambda d: events["start"].append(d),
        on_print_complete=lambda d: events["complete"].append(d),
        on_print_running_observed=lambda d: events["running"].append(d),
        on_layer_change=lambda n: events["layer"].append(n),
        on_bed_temp_update=lambda t: events["bed"].append(t),
    )
    return c, events


def test_satisfies_printer_client_protocol():
    c, _ = _client()
    assert isinstance(c, PrinterClient)


def test_print_start_transition_fires_callbacks():
    c, events = _client()
    # standby → printing
    c._apply_and_signal({"print_stats": {"state": "standby", "filename": ""}})
    c._apply_and_signal({"print_stats": {"state": "printing", "filename": "cube.gcode"}})
    assert len(events["start"]) == 1
    assert len(events["running"]) == 1
    assert events["start"][0]["filename"] == "cube.gcode"
    assert not events["complete"]


def test_print_complete_transition_includes_status_and_duration():
    c, events = _client()
    c._apply_and_signal({"print_stats": {"state": "printing", "filename": "cube.gcode", "print_duration": 100.0}})
    c._apply_and_signal({"print_stats": {"state": "complete", "filename": "cube.gcode", "print_duration": 3600.0}})
    assert len(events["complete"]) == 1
    done = events["complete"][0]
    assert done["status"] == "completed"
    assert done["print_duration"] == 3600.0
    assert done["filename"] == "cube.gcode"


def test_cancelled_maps_to_cancelled_status():
    c, events = _client()
    c._apply_and_signal({"print_stats": {"state": "printing", "filename": "x.gcode"}})
    c._apply_and_signal({"print_stats": {"state": "cancelled", "filename": "x.gcode"}})
    assert events["complete"][0]["status"] == "cancelled"


def test_error_maps_to_failed_status():
    c, events = _client()
    c._apply_and_signal({"print_stats": {"state": "printing", "filename": "x.gcode"}})
    c._apply_and_signal({"print_stats": {"state": "error", "filename": "x.gcode"}})
    assert events["complete"][0]["status"] == "failed"


def test_no_duplicate_start_on_repeated_printing_updates():
    c, events = _client()
    c._apply_and_signal({"print_stats": {"state": "printing", "filename": "x.gcode"}})
    c._apply_and_signal({"print_stats": {"state": "printing"}, "extruder": {"temperature": 210}})
    assert len(events["start"]) == 1  # only the first transition counts


def test_layer_and_bed_callbacks():
    c, events = _client()
    c._apply_and_signal(
        {
            "print_stats": {"state": "printing", "filename": "x.gcode", "info": {"current_layer": 5}},
            "heater_bed": {"temperature": 60.0, "target": 60.0},
        }
    )
    assert events["layer"] == [5]
    assert events["bed"] == [60.0]


def test_control_methods_return_false_when_not_connected():
    c, _ = _client()
    # No event loop / websocket attached → RPCs can't be scheduled, return False.
    assert c.pause_print() is False
    assert c.resume_print() is False
    assert c.stop_print() is False
    assert c.start_print("x.gcode") is False


def test_set_chamber_light_without_a_discovered_light_sends_nothing():
    c, _ = _client()
    sent = []
    c.send_gcode = lambda g: sent.append(g) or True  # type: ignore[method-assign]
    # Before discovery, and on a printer with no light, nothing is guessed.
    assert c.set_chamber_light(True) is False
    assert sent == []


def test_set_chamber_light_uses_the_printers_own_led():
    from backend.app.services.klipper.controls import discover

    c, _ = _client()
    sent = []
    c.send_gcode = lambda g: sent.append(g) or True  # type: ignore[method-assign]
    c.controls = discover(["led cavity_led", "output_pin e0_heat_sw"], {"led cavity_led": {"white_pin": "PA10"}})
    assert c.set_chamber_light(True) is True
    assert c.set_chamber_light(False) is True
    assert sent == ["SET_LED LED=cavity_led WHITE=1", "SET_LED LED=cavity_led WHITE=0"]


def test_nozzle_temperature_targets_the_tool_by_heater_name():
    from backend.app.services.klipper.controls import discover

    c, _ = _client()
    sent = []
    c.send_gcode = lambda g: sent.append(g) or True  # type: ignore[method-assign]
    c.controls = discover(["extruder", "extruder1", "extruder2", "extruder3"], {})
    assert c.tool_count == 4
    assert c.set_nozzle_temperature(220, 2) is True
    assert c.set_nozzle_temperature(0, 0) is True
    assert c.set_nozzle_temperature(200, 4) is False
    assert sent == [
        "SET_HEATER_TEMPERATURE HEATER=extruder2 TARGET=220",
        "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=0",
    ]


def test_level_uses_only_a_configured_levelling_module():
    from backend.app.services.klipper.controls import discover

    c, _ = _client()
    sent = []
    c.send_gcode = lambda g: sent.append(g) or True  # type: ignore[method-assign]
    c.controls = discover(["bed_mesh", "extruder"], {})
    assert c.level() is False
    c.controls = discover(["quad_gantry_level", "extruder"], {})
    assert c.level() is True
    assert sent == ["QUAD_GANTRY_LEVEL"]


def test_chamber_heats_only_a_heater_generic_from_the_config():
    from backend.app.services.klipper.controls import discover

    c, _ = _client()
    sent = []
    c.send_gcode = lambda g: sent.append(g) or True  # type: ignore[method-assign]
    c.controls = discover(["temperature_sensor cavity"], {})
    c._chamber_object = c.controls.chamber_object
    assert c.has_chamber_heater is False
    assert c.set_chamber_temperature(40) is False
    c.controls = discover(["heater_generic chamber"], {})
    c._chamber_object = c.controls.chamber_object
    assert c.has_chamber_heater is True
    assert c.set_chamber_temperature(40) is True
    assert sent == ["SET_HEATER_TEMPERATURE HEATER=chamber TARGET=40"]


# -- what the printer answers to a start (OPHQ-347) ---------------------------


class _Socket:
    """Takes what is sent and answers as Moonraker would."""

    def __init__(self, client, answer):
        self.client, self.answer, self.sent = client, answer, []

    async def send(self, raw):
        call = json.loads(raw)
        self.sent.append(call)
        if self.answer is not None:
            self.client._handle_message(json.dumps({"jsonrpc": "2.0", "id": call["id"], **self.answer}))


async def _start(answer, *, connected=True, timeout=2.0):
    c, _ = _client()
    c._loop = asyncio.get_running_loop()
    c._ws = _Socket(c, answer) if connected else None
    assert c.start_print("cube.gcode") is True
    return await c.start_refused(timeout)


async def test_a_start_the_printer_takes():
    assert await _start({"result": "ok"}) is None


async def test_a_start_the_printer_turns_down_gives_its_reason():
    said = "{'error': 'WebRequestError', 'message': 'Unable to open file'}"
    assert await _start({"error": {"code": 400, "message": said}}) == "Unable to open file"
    assert await _start({"error": {"code": 503, "message": "Klippy Host not connected"}}) == "Klippy Host not connected"


async def test_a_start_without_a_connection_or_an_answer():
    assert "not connected" in await _start(None, connected=False)
    assert await _start(None, timeout=0.05) is None  # no answer is no refusal


def test_klipper_restarted_under_a_print_ends_it():
    c, events = _client()
    c._apply_and_signal({"print_stats": {"state": "printing", "filename": "x.gcode"}, "webhooks": {"state": "ready"}})
    c._handle_message(json.dumps({"method": "notify_klippy_shutdown"}))
    c._apply_and_signal({"print_stats": {"state": "standby", "filename": ""}, "webhooks": {"state": "ready"}})
    assert [e["status"] for e in events["complete"]] == ["failed"]


def test_a_cancel_that_was_cleared_at_once_still_ends_the_print():
    c, events = _client()
    c._apply_and_signal({"print_stats": {"state": "printing", "filename": "x.gcode"}})
    c._apply_and_signal({"print_stats": {"state": "standby", "filename": ""}})
    assert [e["status"] for e in events["complete"]] == ["cancelled"]
