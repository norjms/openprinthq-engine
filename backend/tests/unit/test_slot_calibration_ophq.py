"""The flow calibration a slot keeps when a spool without one is linked (OpenPrintHQ)."""

import pytest

from backend.app.services.printer_hardware import slot_label, unit_label
from backend.app.services.slicer_filament_resolver import slot_calibration

TRAY = {"tray_info_idx": "GFL99", "tray_color": "FF0000FF", "cali_idx": 7}


@pytest.mark.parametrize(
    ("tray", "idx", "color", "kept"),
    [
        (TRAY, "GFL99", "ff0000", 7),  # the same filament and color: nothing changes in the slot
        (TRAY, "GFL99", "00FF00FF", -1),  # another color is another spool
        (TRAY, "GFG99", "FF0000FF", -1),  # calibrations are filed under the filament
        ({**TRAY, "cali_idx": None}, "GFL99", "FF0000FF", -1),
        ({**TRAY, "cali_idx": "-1"}, "GFL99", "FF0000FF", -1),
        ({**TRAY, "tray_info_idx": ""}, "", "FF0000FF", -1),
        (None, "GFL99", "FF0000FF", -1),
        ({}, "GFL99", "FF0000FF", -1),
    ],
)
def test_kept_calibration(tray, idx, color, kept):
    assert slot_calibration(tray, idx, color) == kept


def test_a_rack_printers_holders_go_by_their_hotend():
    # Slot 0 is input 254 and slot 1 is input 255; 2 to 8 are 247 to 253.
    assert [slot_label(255, t, 2, 0, True) for t in (1, 0, 2, 8)] == [
        "External H1",
        "External H2",
        "External H9",
        "External H3",
    ]


def test_rack_units_have_names():
    assert [slot_label(32, 4), slot_label(33, 1), slot_label(2, 0), slot_label(128, 0)] == [
        "AMS 3H slot 5",
        "AMS-B slot 2",
        "AMS C slot 1",
        "HT 1",
    ]
    assert [unit_label(32), unit_label(33), unit_label(0)] == ["AMS 3H", "AMS-B", "AMS A"]
