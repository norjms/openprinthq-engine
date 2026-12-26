"""No print from the external holder of a printer with a Filament Track Switch.

An H2C with the switch, the filament in its AMS HT and nothing on the external
holder. The printer went on reporting the filament last set on that holder, which
happened to be the file's exact red, so the job was sent there: 0700-5800-0002-000A
(external filament with the switch connected) and 07FE-8028 (failed to feed).

The trays below are what that printer reported.
"""

import copy
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.app.api.routes.print_queue import refuse_external_with_switch
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.utils.fts_routing import external_trays, switch_installed, usable_trays

H2C = {
    "ams": [
        {
            "id": 0,
            "ams_type": 3,
            "tray": [
                {"id": 0, "tray_type": "PLA", "tray_color": "D02727FF", "tray_info_idx": "GFA06"},
                {"id": 1, "tray_type": "PLA", "tray_color": "B5001180", "tray_info_idx": "GFA17"},
            ],
        },
        {
            "id": 2,
            "ams_type": 3,
            "tray": [
                {"id": 0, "tray_type": "PETG", "tray_color": "688197FF", "tray_info_idx": "GFG00"},
                {"id": 1, "tray_type": "PETG", "tray_color": "688197FF", "tray_info_idx": "GFG00"},
            ],
        },
        {
            "id": 128,
            "ams_type": 4,
            "tray": [{"id": 0, "tray_type": "PETG", "tray_color": "D02727FF", "tray_info_idx": "GFG99", "remain": -1}],
        },
    ],
    "vt_tray": [
        {"id": 254, "tray_type": "PETG", "tray_color": "F72323FF", "tray_info_idx": "GFG99", "remain": 0},
        {"id": 255, "tray_type": "", "tray_color": "00000000", "remain": 0},
    ],
    "ams_extruder_map": {},
}
RED = [
    {"slot_id": 1, "type": "PETG", "color": "#F72323", "tray_info_idx": "OFAC57mK", "used_grams": 1.2, "nozzle_id": 0}
]


def printer_state(switch=True, ams=None):
    raw = copy.deepcopy(H2C)
    if ams is not None:
        raw["ams"] = ams
    return SimpleNamespace(
        raw_data=raw,
        nozzles=[],
        connected=True,
        ams_filament_backup=None,
        fila_switch=SimpleNamespace(installed=switch),
    )


class Manager:
    def __init__(self, state):
        self.state = state

    def is_connected(self, pid):
        return True

    def get_status(self, pid):
        return self.state

    def last_known_trays(self, pid):
        return {}


@pytest.fixture
def farm(monkeypatch):
    scheduler = PrintScheduler()

    def use(state):
        monkeypatch.setattr("backend.app.services.print_scheduler.printer_manager", Manager(state))
        monkeypatch.setattr("backend.app.services.printer_manager.printer_manager", Manager(state))
        return scheduler

    async def reqs(db, item):
        return [dict(r) for r in RED]

    monkeypatch.setattr(scheduler, "_get_filament_requirements", reqs)
    return use


async def job(db, **more):
    printer = Printer(name="H2C", serial_number="switch", ip_address="192.0.2.60", model="H2C", access_code="0")
    db.add(printer)
    await db.flush()
    item = PrintQueueItem(status="pending", position=1, printer_id=printer.id, **more)
    db.add(item)
    await db.commit()
    return printer.id, item


def test_the_holder_counts_only_without_the_switch():
    assert external_trays(printer_state()) == [] and usable_trays(printer_state())["vt_tray"] == []
    without = printer_state(switch=False)
    assert [t["id"] for t in external_trays(without)] == [254, 255] and usable_trays(without) is without.raw_data
    assert not switch_installed(SimpleNamespace(raw_data={}, fila_switch=None))


def test_what_is_loaded(farm):
    trays = lambda state: [t["global_tray_id"] for t in farm(state)._build_loaded_filaments(state)]  # noqa: E731
    assert trays(printer_state()) == [0, 1, 8, 9, 128]
    assert trays(printer_state(switch=False)) == [0, 1, 8, 9, 128, 254]


def test_the_checks_before_a_start_look_past_the_holder(farm):
    pla_only = H2C["ams"][:1]
    red = [{"type": "PETG", "color": "#F72323", "force_color_match": True}]
    with_switch = farm(printer_state(ams=pla_only))
    assert with_switch._get_missing_filament_types(1, ["PETG"]) == ["PETG"]
    assert with_switch._get_missing_force_color_slots(1, red) and with_switch._count_override_color_matches(1, red) == 0
    assert with_switch._cached_filament_shortfall(1, ["PETG"], None) == ["PETG"]
    without = farm(printer_state(switch=False, ams=pla_only))
    assert without._get_missing_filament_types(1, ["PETG"]) == [] and not without._get_missing_force_color_slots(1, red)


async def test_the_job_goes_to_the_ams_ht(db_session, farm):
    """As the farm is set up here: any red PETG will do."""
    pid, item = await job(db_session, match_level="family")
    scheduler = farm(printer_state())
    assert (
        await scheduler._hold_for_filament(db_session, item, pid, await scheduler._filament_context(db_session))
        is False
    )
    assert json.loads(item.ams_mapping) == [128]


async def test_without_the_switch_the_external_spool_prints(db_session, farm):
    pid, item = await job(db_session)
    scheduler = farm(printer_state(switch=False, ams=[]))
    assert (
        await scheduler._hold_for_filament(db_session, item, pid, await scheduler._filament_context(db_session))
        is False
    )
    await scheduler._ensure_ams_mapping(db_session, pid, item)
    assert json.loads(item.ams_mapping) == [254]


@pytest.mark.parametrize("ams", [H2C["ams"][:1], []], ids=["other filament in the AMS", "nothing in the AMS"])
async def test_a_job_that_fits_only_the_holder_waits_and_says_why(db_session, farm, ams):
    pid, item = await job(db_session, ams_mapping="[254]")
    scheduler = farm(printer_state(ams=ams))
    assert (
        await scheduler._hold_for_filament(db_session, item, pid, await scheduler._filament_context(db_session)) is True
    )
    assert "filament 1 PETG #F72323" in item.waiting_reason
    assert "external spool can't print while the Filament Track Switch is connected" in item.waiting_reason


async def test_a_stored_mapping_to_the_holder_is_made_again(db_session, farm):
    pid, item = await job(db_session, ams_mapping="[254]", filament_confirmed=True)
    scheduler = farm(printer_state())
    assert "external spool" in await scheduler._stored_mapping_conflict(db_session, pid, item, [254])
    assert await scheduler._stored_mapping_conflict(db_session, pid, item, [128]) is None
    await scheduler._ensure_ams_mapping(db_session, pid, item)
    assert json.loads(item.ams_mapping) == [128]


def test_a_picked_mapping_to_the_holder_is_refused(farm):
    farm(printer_state())
    with pytest.raises(HTTPException) as refused:
        refuse_external_with_switch([-1, 254], 1)
    assert refused.value.status_code == 400 and "Pick a spool in an AMS" in refused.value.detail
    refuse_external_with_switch([128], 1)
    refuse_external_with_switch(None, 1)
    farm(printer_state(switch=False))
    refuse_external_with_switch([254], 1)
