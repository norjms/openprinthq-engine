"""Loaded spools reach the inventory (OpenPrintHQ).

A spool loaded on an external input (the H3C's TPU 2.85 mm on its hotend
rack), in a Snapmaker U1 toolhead, or in an AMS slot without an RFID tag never
showed in the Filament list: the Spoolman sync read only AMS units, never the
U1's toolheads, never created a spool without a tag, and stored every new
filament as 1.75 mm.
"""

from types import SimpleNamespace

import pytest

from backend.app import main
from backend.app.services.klipper.toolhead_filament import (
    ToolheadFilamentTracker,
    build_trays,
    card_uid_hex,
)
from backend.app.services.spoolman import AMSTray, SpoolmanClient, same_diameter, tray_diameter

# -- diameter ---------------------------------------------------------------


def test_tray_diameter_reads_the_preset_name():
    assert tray_diameter({"tray_id_name": "TPU 75A (2.85mm)"}) == 2.85
    assert tray_diameter({"tray_sub_brands": "TPU 75A 2.85 mm"}) == 2.85
    assert tray_diameter({"tray_sub_brands": "PLA Basic"}) == 1.75


def test_tray_diameter_prefers_the_field_and_reads_hundredths():
    assert tray_diameter({"tray_diameter": "2.85", "tray_sub_brands": "PLA"}) == 2.85
    assert tray_diameter({"tray_diameter": 285}) == 2.85


def test_same_diameter_treats_missing_as_175():
    assert same_diameter(None, 1.75)
    assert same_diameter(1.75, 1.75)
    assert not same_diameter(1.75, 2.85)
    assert same_diameter(2.85, 2.85)


# -- untagged spools --------------------------------------------------------


def _client():
    client = SpoolmanClient.__new__(SpoolmanClient)
    return client


def _tray(**kw):
    base = {
        "ams_id": 0,
        "tray_id": 1,
        "tray_type": "PLA",
        "tray_sub_brands": "PLA",
        "tray_color": "F95D73FF",
        "remain": -1,
        "tag_uid": "",
        "tray_uuid": "",
        "tray_info_idx": "",
        "tray_weight": 1000,
    }
    base.update(kw)
    return AMSTray(**base)


def _spool(spool_id, material="PLA", color="F95D73", diameter=1.75, remaining=500, tag=None):
    extra = {"tag": f'"{tag}"'} if tag else {}
    return {
        "id": spool_id,
        "remaining_weight": remaining,
        "extra": extra,
        "filament": {"material": material, "color_hex": color, "diameter": diameter},
    }


@pytest.mark.asyncio
async def test_untagged_slot_reuses_an_unlinked_spool_with_the_same_filament():
    spools = [
        _spool(1, remaining=0),
        _spool(2, remaining=300),
        _spool(3, remaining=900),  # linked elsewhere
        _spool(4, tag="ABCDEF0123456789", remaining=1000),  # tagged roll on the shelf
        _spool(5, color="000000", remaining=1000),
        _spool(6, diameter=2.85, remaining=1000),
    ]
    got = await _client().match_or_create_untagged(_tray(), spools, taken={3})
    assert got["id"] == 2


@pytest.mark.asyncio
async def test_untagged_slot_creates_a_spool_when_none_fits(monkeypatch):
    client = _client()
    calls = {}

    async def find_or_create_filament(**kw):
        calls["filament"] = kw
        return 42

    async def create_spool(**kw):
        calls["spool"] = kw
        return {"id": 99}

    monkeypatch.setattr(client, "find_or_create_filament", find_or_create_filament)
    monkeypatch.setattr(client, "create_spool", create_spool)
    tray = _tray(tray_type="TPU", tray_sub_brands="TPU 75A", tray_color="7CCC6CFF", diameter=2.85, brand="Bambu Lab")
    got = await client.match_or_create_untagged(tray, [_spool(1)], taken=set())
    assert got == {"id": 99}
    assert calls["filament"]["diameter"] == 2.85
    assert calls["filament"]["subtype"] == "75A"
    assert calls["filament"]["brand"] == "Bambu Lab"
    assert calls["spool"]["filament_id"] == 42


@pytest.mark.asyncio
async def test_untagged_slot_adds_nothing_when_auto_add_is_off(monkeypatch):
    client = _client()

    async def boom(**kw):
        raise AssertionError("must not create")

    monkeypatch.setattr(client, "find_or_create_filament", boom)
    assert await client.match_or_create_untagged(_tray(), [], taken=set(), auto_create=False) is None


# -- Snapmaker U1 toolheads -------------------------------------------------

_U1_TASK = {
    "filament_vendor": ["Snapmaker", "Snapmaker", "Snapmaker", "Snapmaker"],
    "filament_type": ["PLA", "PLA", "PLA", "PLA"],
    "filament_sub_type": ["SnapSpeed", "Matte", "SnapSpeed", "Matte"],
    "filament_color_rgba": ["39FF14FF", "000000FF", "E2DEDBFF", "E72F1DFF"],
    "filament_exist": [True, True, True, True],
}
_NO_CARD = {"MAIN_TYPE": "NONE", "VENDOR": "NONE", "DIAMETER": 0, "WEIGHT": 0, "CARD_UID": 0}
_U1_DETECT = {
    "info": [
        _NO_CARD,
        _NO_CARD,
        {
            "VENDOR": "Snapmaker",
            "MANUFACTURER": "Polymaker",
            "MAIN_TYPE": "PLA",
            "SUB_TYPE": "SnapSpeed",
            "ARGB_COLOR": 4293058267,
            "DIAMETER": 175,
            "WEIGHT": 500,
            "CARD_UID": [32, 97, 206, 226],
        },
        _NO_CARD,
    ]
}


def test_card_uid_hex():
    assert card_uid_hex([32, 97, 206, 226]) == "2061CEE2"
    assert card_uid_hex(0) == ""
    assert card_uid_hex([0, 0, 0, 0]) == ""


def test_u1_toolheads_become_trays():
    trays = build_trays(_U1_TASK, _U1_DETECT, {0: True, 1: True, 2: True, 3: False})
    assert [t["id"] for t in trays] == [0, 1, 2, 3]
    white = trays[2]
    assert white["tag_uid"] == "2061CEE2"
    assert white["tray_type"] == "PLA"
    assert white["tray_color"] == "E2DEDBFF"
    assert white["tray_sub_brands"] == "PLA SnapSpeed"
    assert white["tray_vendor"] == "Snapmaker"
    assert white["tray_diameter"] == 1.75
    assert white["tray_weight"] == 500
    assert white["exists"] is True
    assert trays[0]["tag_uid"] == "" and trays[0]["exists"] is True
    # An empty toolhead reads as an empty slot.
    assert trays[3]["exists"] is False and trays[3]["tray_type"] == ""


def test_loaded_names_the_brand_and_kind_of_a_toolheads_spool():
    from backend.app.api.routes.printer_hardware import _live_tray

    trays = build_trays(_U1_TASK, _U1_DETECT, {0: True, 1: True, 2: True, 3: False})
    state = SimpleNamespace(raw_data={"toolhead_filament": trays})
    white = _live_tray(state, 255, 2)
    assert (white["tray_type"], white["tray_vendor"], white["tray_subtype"]) == ("PLA", "Snapmaker", "SnapSpeed")
    empty = _live_tray(state, 255, 3)
    assert (empty["tray_type"], empty["tray_vendor"], empty["tray_subtype"]) == (None, None, None)


def test_tracker_fires_only_when_the_load_changes():
    tracker = ToolheadFilamentTracker()
    tracker.detect_objects(["print_task_config", "filament_detect", "filament_motion_sensor e0_filament", "extruder"])
    assert tracker.enabled
    subs = tracker.subscribe_objects()
    assert "print_task_config" in subs and "filament_motion_sensor e0_filament" in subs
    first = tracker.update({"print_task_config": _U1_TASK, "filament_detect": _U1_DETECT})
    assert first and len(first) == 4
    assert tracker.update({"print_task_config": {"filament_exist": [True, True, True, True]}}) is None
    changed = tracker.update({"filament_motion_sensor e0_filament": {"filament_detected": False}})
    assert changed and changed[0]["exists"] is False
    assert tracker.update({"extruder": {"temperature": 200}}) is None


def test_tracker_is_off_without_the_objects():
    tracker = ToolheadFilamentTracker()
    tracker.detect_objects(["extruder", "heater_bed"])
    assert tracker.subscribe_objects() == {}
    assert tracker.update({"print_task_config": _U1_TASK}) is None


def test_u1_tray_parses_with_its_tag_and_diameter():
    trays = build_trays(_U1_TASK, _U1_DETECT, {})
    tray = _client().parse_ams_tray(255, trays[2])
    assert tray.tag_uid == "2061CEE2"
    assert tray.diameter == 1.75
    assert tray.brand == "Snapmaker"
    assert not _client().is_bambu_lab_spool(tray.tray_uuid, tray.tag_uid)


# -- external inputs --------------------------------------------------------


def test_bambu_external_inputs_map_to_their_slots(monkeypatch):
    vt = [
        {"id": "248", "tray_type": "TPU", "tray_color": "7CCC6CFF", "tray_uuid": "260C718636C84477AADA9E28C12FF829"},
        {"id": "254", "tray_type": "PLA", "tray_color": "FFF144FF"},
        {"id": "12", "tray_type": "PLA"},
    ]
    status = SimpleNamespace(raw_data={"vt_tray": vt})
    monkeypatch.setattr(main.printer_manager, "get_status", lambda pid: status)
    trays = main._bambu_external_trays(8)
    assert [t["id"] for t in trays] == [3, 0]
    assert trays[0]["tray_uuid"] == "260C718636C84477AADA9E28C12FF829"
    assert "exists" not in trays[0]


def test_bambu_external_inputs_accept_a_single_tray(monkeypatch):
    status = SimpleNamespace(raw_data={"vt_tray": {"id": "255", "tray_type": "PETG", "tray_color": "FFFFFFFF"}})
    monkeypatch.setattr(main.printer_manager, "get_status", lambda pid: status)
    assert [t["id"] for t in main._bambu_external_trays(2)] == [1]


@pytest.mark.asyncio
async def test_on_ams_change_passes_the_external_inputs(monkeypatch):
    seen = {}
    status = SimpleNamespace(raw_data={"vt_tray": [{"id": "248", "tray_type": "TPU", "tray_color": "7CCC6CFF"}]})
    monkeypatch.setattr(main.printer_manager, "get_status", lambda pid: status)

    async def fake_sync(printer_id, ams_data, logger, printing_now=False, external=None, kind="external"):
        seen["external"] = external
        seen["kind"] = kind

    monkeypatch.setattr(main, "_sync_ams_to_spoolman", fake_sync)
    await main.on_ams_change(8, [])
    assert seen["kind"] == "external"
    assert [t["id"] for t in seen["external"]] == [3]


@pytest.mark.asyncio
async def test_toolhead_change_syncs_as_toolheads(monkeypatch):
    seen = {}
    monkeypatch.setattr(main.printer_manager, "get_status", lambda pid: SimpleNamespace(state="IDLE", raw_data={}))

    async def fake_sync(printer_id, ams_data, logger, printing_now=False, external=None, kind="external"):
        seen.update(pid=printer_id, ams=ams_data, external=external, kind=kind, printing=printing_now)

    monkeypatch.setattr(main, "_sync_ams_to_spoolman", fake_sync)
    await main.on_toolhead_filament_change(9, [{"id": 2}])
    assert seen == {"pid": 9, "ams": [], "external": [{"id": 2}], "kind": "toolhead", "printing": False}


# -- U1 usage goes to the toolhead the job used ------------------------------


def test_tracker_records_the_toolheads_a_job_used():
    tracker = ToolheadFilamentTracker()
    tracker.detect_objects(["print_task_config", "filament_detect"])
    tracker.update({"toolhead": {"extruder": "extruder2"}})
    tracker.start_job()
    tracker.update({"print_task_config": {"extruders_used": [False, False, False, False]}})
    assert tracker.job_toolheads() == [2]  # only the active toolhead was seen
    tracker.start_job()
    tracker.update({"toolhead": {"extruder": "extruder"}})
    tracker.update({"print_task_config": {"extruders_used": [False, True, False, True]}})
    assert tracker.job_toolheads() == [1, 3]  # the printer's own record wins


def _row(ams, tray, spool):
    return SimpleNamespace(ams_id=ams, tray_id=tray, spoolman_spool_id=spool)


def test_a_single_feed_printer_is_charged_as_before():
    from backend.app.services.external_usage import _pick

    assert _pick([_row(255, 0, 7)]).spoolman_spool_id == 7
    assert _pick([_row(255, 0, 7)], toolheads_used=[0]).spoolman_spool_id == 7


def test_a_toolhead_printer_charges_only_the_one_toolhead_used():
    from backend.app.services.external_usage import _pick

    rows = [_row(255, t, 20 + t) for t in range(4)]
    assert _pick(rows, toolheads_used=[2]).spoolman_spool_id == 22
    assert _pick(rows, toolheads_used=[1, 3]) is None
    assert _pick(rows, toolheads_used=None) is None
    assert _pick(rows, toolheads_used=[]) is None
