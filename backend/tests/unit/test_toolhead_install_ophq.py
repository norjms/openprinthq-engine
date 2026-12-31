"""A spool installed on a printer with a spool per toolhead (OpenPrintHQ)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from backend.app.services.klipper.moonraker_client import MoonrakerClient
from backend.app.services.klipper.toolhead_filament import ToolheadFilamentTracker
from backend.app.services.printer_hardware import slot_label, toolhead_count


def _tracker():
    tracker = ToolheadFilamentTracker()
    tracker.detect_objects(["print_task_config"])
    tracker.update({"print_task_config": {"filament_type": ["PLA", "NONE", "NONE", "NONE"]}})
    return tracker


def test_the_printer_is_told_what_is_in_the_toolhead():
    assert _tracker().install_gcode(2, "Polymaker", "ASA-CF", "Fiberon ASA-CF08", "855261FF") == (
        'SET_PRINT_FILAMENT_CONFIG CONFIG_EXTRUDER=2 VENDOR="Polymaker" FILAMENT_TYPE=ASA-CF '
        'FILAMENT_SUBTYPE="Fiberon ASA-CF08" COLOR_NUMS=1 COLORS=855261 MULTI_MODE=0 ALPHA=255 FORCE=1'
    )


def test_a_name_cannot_carry_gcode():
    out = _tracker().install_gcode(0, 'x"\nM112 ;', "PLA\nG28", "a\nM104 S300", "#112233")
    assert "\n" not in out and ";" not in out and out.count('"') == 4


def test_a_toolhead_it_does_not_have_and_no_color_say_nothing():
    assert _tracker().install_gcode(4, "x", "PLA", "", "112233") is None
    assert _tracker().install_gcode(0, "x", "PLA", "", "red") is None
    assert ToolheadFilamentTracker().install_gcode(0, "x", "PLA", "", "112233") is None


def test_nothing_is_sent_while_it_prints():
    client = SimpleNamespace(
        _prev_raw_state="printing", _toolhead_filament=_tracker(), send_gcode=MagicMock(return_value=True)
    )
    assert MoonrakerClient.set_toolhead_filament(client, 0, "x", "PLA", "", "112233") is False
    client._prev_raw_state = "standby"
    assert MoonrakerClient.set_toolhead_filament(client, 0, "x", "PLA", "", "112233") is True
    client.send_gcode.assert_called_once()


def test_each_toolhead_is_a_slot():
    state = SimpleNamespace(raw_data={"toolhead_filament": [{}, {}, {}, {}]})
    assert toolhead_count(state) == 4 and toolhead_count(None) == 0
    assert slot_label(255, 2, 1, 4) == "Toolhead 3"
    assert slot_label(255, 0) == "External"
