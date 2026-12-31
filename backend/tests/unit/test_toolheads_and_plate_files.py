"""Plates from the desktop app on printers that take plain G-code, and prints sent to other toolheads (OpenPrintHQ)."""

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services import plate_gcode, printer_hardware as hw
from backend.app.services.klipper.moonraker_client import MoonrakerClient
from backend.app.services.klipper.toolhead_filament import ToolheadFilamentTracker
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.utils.printer_models import has_nozzle_offsets

IDENTITY = list(range(4)) + [0] * 28
U1 = {
    "print_task_config": {
        "filament_type": ["PLA", "PLA", "PETG", "PLA"],
        "filament_sub_type": ["Matte", "NONE", "NONE", "Wood"],
        "filament_vendor": ["Snapmaker", "Generic", "Generic", "Snapmaker"],
        "filament_color_rgba": ["8C9099FF", "000000FF", "FFFFFFFF", "FEE5A5FF"],
        "filament_exist": [True, True, True, False],
        "extruder_map_table": IDENTITY,
        "auto_replenish_filament": True,
    }
}


def _u1(task=None):
    c = MoonrakerClient(ip_address="192.0.2.1", serial_number="U1TEST")
    c._toolhead_filament.detect_objects(["print_task_config", "filament_detect"])
    c._apply_and_signal(task or U1)
    c.sent = []
    c._send_rpc = lambda method, params=None, answer=None: c.sent.append((method, params)) or True
    return c


def _script(c):
    assert len(c.sent) == 1 and c.sent[0][0] == "printer.gcode.script"
    return c.sent[0][1]["script"].split("\n")


def _sliced(path, plates):
    with zipfile.ZipFile(path, "w") as z:
        for number, text in plates.items():
            z.writestr(f"Metadata/plate_{number}.gcode", text)
            z.writestr(f"Metadata/plate_{number}.gcode.md5", "x")
    return path


class TestPlateGcode:
    def test_the_plate_asked_for(self, tmp_path):
        f = _sliced(tmp_path / "a.gcode.3mf", {1: "G28 ; one", 3: "G28 ; three"})
        out = plate_gcode.extract(f, 3)
        assert out.read_text() == "G28 ; three" and out.suffix == ".gcode"
        out.unlink()

    def test_the_only_plate_whatever_its_number(self, tmp_path):
        """The app sends plate 4 in a file of its own, and the job says plate 1 or none."""
        f = _sliced(tmp_path / "a.gcode.3mf", {4: "G28"})
        for asked in (None, 1):
            out = plate_gcode.extract(f, asked)
            assert out.read_text() == "G28"
            out.unlink()

    def test_what_is_wrong_is_said(self, tmp_path):
        with pytest.raises(ValueError, match="no sliced plate"):
            plate_gcode.extract(_sliced(tmp_path / "a.gcode.3mf", {}))
        with pytest.raises(ValueError, match="no plate 2"):
            plate_gcode.extract(_sliced(tmp_path / "b.gcode.3mf", {1: "a", 3: "b"}), 2)
        (tmp_path / "c.gcode.3mf").write_text("no zip")
        with pytest.raises(ValueError, match="damaged"):
            plate_gcode.extract(tmp_path / "c.gcode.3mf")

    def test_names(self):
        assert plate_gcode.plain_name("Cube.gcode.3mf") == "Cube.gcode"
        assert plate_gcode.plain_name("Cube.gcode") == "Cube.gcode"
        assert not plate_gcode.is_sliced_3mf("Cube.3mf")


class TestToolMap:
    def test_the_map_and_the_settings_go_ahead_of_the_file(self):
        c = _u1()
        assert c.start_print("a.gcode", ams_mapping=[2, 0], bed_levelling="on", flow_cali="off", timelapse=True)
        assert _script(c) == [
            "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=0 MAP_EXTRUDER=2",
            "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=1 MAP_EXTRUDER=0",
            "SET_PRINT_USED_EXTRUDERS EXTRUDERS=0,2",
            "SET_PRINT_PREFERENCES BED_LEVEL=1 FLOW_CALIBRATE=0 TIME_LAPSE_CAMERA=1",
            'SDCARD_PRINT_FILE FILENAME="a.gcode"',
        ]

    def test_two_filaments_can_share_a_toolhead_and_an_unused_one_keeps_its_own(self):
        c = _u1()
        assert c.start_print("a.gcode", ams_mapping=[1, -1, 1, 3, 0])
        assert _script(c)[:6] == [
            "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=0 MAP_EXTRUDER=1",
            "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=1 MAP_EXTRUDER=1",
            "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=2 MAP_EXTRUDER=1",
            "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=3 MAP_EXTRUDER=3",
            "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=4 MAP_EXTRUDER=0",
            "SET_PRINT_USED_EXTRUDERS EXTRUDERS=0,1,3",
        ]

    def test_auto_leaves_the_printers_own_setting(self):
        c = _u1()
        assert c.start_print("a.gcode", bed_levelling="auto", flow_cali="auto")
        assert c.sent == [("printer.print.start", {"filename": "a.gcode"})]

    def test_a_toolhead_it_does_not_have_starts_nothing(self):
        c = _u1()
        assert c.start_print("a.gcode", ams_mapping=[4]) is False
        assert c.sent == []

    def test_firmware_without_the_table_prints_as_sliced(self):
        task = {k: v for k, v in U1["print_task_config"].items() if k != "extruder_map_table"}
        c = _u1({"print_task_config": task})
        assert c.state.raw_data["toolhead_map"] is False
        assert c.start_print("a.gcode", ams_mapping=[2])
        assert c.sent == [("printer.print.start", {"filename": "a.gcode"})]

    def test_other_klipper_printers_are_sent_the_file_alone(self):
        c = MoonrakerClient(ip_address="192.0.2.1", serial_number="VORON")
        sent = []
        c._send_rpc = lambda method, params=None, answer=None: sent.append((method, params)) or True
        assert c.start_print("a.gcode", ams_mapping=[1], bed_levelling="on", timelapse=True)
        assert sent == [("printer.print.start", {"filename": "a.gcode"})]
        assert ToolheadFilamentTracker().print_setup([1], {"timelapse": True}) == ""


class TestLoaded:
    def test_the_toolheads_and_what_is_in_them(self):
        state = _u1().state
        heads = hw.toolheads_from_state(state)
        assert [(h["id"], h["tray_type"]) for h in heads] == [(0, "PLA"), (1, "PLA"), (2, "PETG"), (3, "")]
        assert hw.loaded_extras(state) == {
            "auto_refill": True,
            "tool_map": True,
            "print_settings": {
                "timelapse": ["on", "off"],
                "bed_levelling": ["on", "off"],
                "flow_cali": ["on", "off"],
            },
        }

    def test_a_tool_changer_that_reports_no_filament(self):
        state = SimpleNamespace(raw_data={"klipper_controls": {"extruders": ["extruder", "extruder1"]}})
        assert hw.toolheads_from_state(state) == [{"id": 0}, {"id": 1}]
        assert hw.loaded_extras(state) == {"auto_refill": None, "tool_map": False}

    def test_other_printers_have_none(self):
        for raw in ({}, {"klipper_controls": {"extruders": ["extruder"]}}, {"vt_tray": [{"id": 254}]}):
            assert hw.toolheads_from_state(SimpleNamespace(raw_data=raw)) == []
        state = SimpleNamespace(raw_data={}, ams_filament_backup=True)
        assert hw.loaded_extras(state) == {"auto_refill": True}
        assert hw.toolheads_from_state(None) == [] and hw.loaded_extras(None) == {"auto_refill": None}

    def test_the_external_spool_of_each_hotend(self):
        """An H3C has nine, 247 to 255. The first two numbers are the ones every printer has."""
        trays = [{"id": n} for n in range(247, 256)]
        assert hw.further_externals(SimpleNamespace(raw_data={"vt_tray": trays})) == [2, 3, 4, 5, 6, 7, 8]
        assert [hw.external_tray_id(n) for n in (254, 255, 247, 253)] == [0, 1, 2, 8]
        assert hw.further_externals(SimpleNamespace(raw_data={"vt_tray": [{"id": 254}, {"id": 255}]})) == []

    def test_units_by_kind(self):
        units = [{"id": 0, "module_type": "n3f"}, {"id": "128", "module_type": "n3s"}, {"id": 1}]
        assert hw.unit_modules(SimpleNamespace(raw_data={"ams": units})) == {0: "n3f", 128: "n3s", 1: ""}


def _db(library_file):
    result = MagicMock()
    result.scalar_one_or_none.return_value = library_file
    return SimpleNamespace(execute=AsyncMock(return_value=result), commit=AsyncMock())


def _item(**more):
    base = {"id": 7, "printer_id": 9, "library_file_id": 3, "plate_id": 1, "ams_mapping": None}
    base |= {"filament_overrides": None, "bed_levelling": "auto", "flow_cali": "auto", "timelapse": False}
    return SimpleNamespace(**{**base, "status": "pending", "error_message": None, "started_at": None, **more})


@pytest.mark.asyncio
class TestStart:
    async def _klipper(self, tmp_path, item, state, name="Cube.gcode.3mf"):
        f = _sliced(tmp_path / "stored.3mf", {2: "; filament_type = PLA;PLA\nT1\n"})
        printer = SimpleNamespace(id=9, name="U1", ip_address="192.0.2.1", moonraker_port=7125, moonraker_api_key=None)
        got = {}

        async def upload(ip, port, path, remote_name, api_key):
            got["file"], got["name"], got["path"] = Path(path).read_text(), remote_name, path

        scheduler = PrintScheduler()
        scheduler._propagate_owner_to_printer_manager = AsyncMock()
        scheduler._power_off_if_needed = AsyncMock()
        with (
            patch("backend.app.services.klipper.moonraker_files.upload_gcode", upload),
            patch("backend.app.services.klipper.moonraker_files.file_info", AsyncMock(return_value=None)),
            patch("backend.app.services.print_scheduler.printer_manager") as pm,
        ):
            pm.get_status.return_value = state
            pm.start_print.return_value = True
            await scheduler._start_print_klipper(_db(SimpleNamespace(file_path=str(f), filename=name)), item, printer)
            return got, pm.start_print

    async def test_the_u1_gets_the_plates_gcode_the_map_and_the_settings(self, tmp_path):
        item = _item(ams_mapping=json.dumps([2, 0]), bed_levelling="on", timelapse=True)
        got, start = await self._klipper(tmp_path, item, _u1().state)
        assert got["name"] == "Cube.gcode" and got["file"].startswith("; filament_type")
        assert not Path(got["path"]).exists()
        assert item.status == "printing"
        start.assert_called_once_with(
            9, "Cube.gcode", ams_mapping=[2, 0], bed_levelling="on", flow_cali="auto", timelapse=True
        )

    async def test_nothing_is_moved_on_its_own(self, tmp_path):
        _, start = await self._klipper(tmp_path, _item(), _u1().state)
        assert start.call_args.kwargs["ams_mapping"] is None

    async def test_a_project_that_is_not_sliced_is_refused(self, tmp_path):
        item = _item()
        got, start = await self._klipper(tmp_path, item, _u1().state, name="Cube.3mf")
        assert item.status == "failed" and "sliced" in item.error_message
        assert not got and not start.called

    async def test_prusalink_gets_the_plates_gcode(self, tmp_path):
        f = _sliced(tmp_path / "stored.3mf", {1: "M862.3 P MK4S"})
        printer = SimpleNamespace(
            id=3,
            name="MK4S",
            ip_address="192.0.2.2",
            moonraker_port=80,
            moonraker_api_key=None,
            connection_type="prusalink",
        )
        got = {}

        async def upload(ip, port, path, remote_name, api_key, flavor, start_print):
            got.update(file=Path(path).read_text(), name=remote_name, start=start_print)

        scheduler = PrintScheduler()
        scheduler._propagate_owner_to_printer_manager = AsyncMock()
        scheduler._power_off_if_needed = AsyncMock()
        item = _item()
        with patch("backend.app.services.octoprint.octoprint_files.upload_gcode", upload):
            await scheduler._start_print_octoprint(
                _db(SimpleNamespace(file_path=str(f), filename="Part.gcode.3mf")), item, printer
            )
        assert item.status == "printing"
        assert got == {"file": "M862.3 P MK4S", "name": "Part.gcode", "start": True}


def test_where_nozzle_offsets_are_calibrated():
    assert all(has_nozzle_offsets(m) for m in ("H2C", "H2D", "X2D", "H3C", "N10", "P3C", "N11"))
    assert not any(has_nozzle_offsets(m) for m in ("P2S", "A1", "X1C", "H2S", None))
