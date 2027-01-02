"""A spool somebody picked prints the job whatever the printer calls its filament.

The file carries its own temperatures, so PLA in the slot of a PA11-CF plate is the user's choice to make. The pick
holds while that spool is there; another spool put in its place is still noticed.
"""

import json
from types import SimpleNamespace

import pytest

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services import filament_match as fm
from backend.app.services.print_scheduler import PrintScheduler, scheduler
from backend.app.services.queue_item_printer import drop_printer_resolved
from backend.tests.unit.test_filament_match import BLACK, RED, WHITE, _ams, _item, _Mgr, _printer, req, tray

PLATE = [req(1, "PA11-CF", BLACK)]
MANAGER = "backend.app.services.print_scheduler.printer_manager"


@pytest.fixture
def farm(monkeypatch):
    """Load spools on a printer: every place the engine asks sees them, and the plate needs PA11-CF."""

    async def reqs(db, item):
        return [dict(r) for r in PLATE]

    monkeypatch.setattr(scheduler, "_get_filament_requirements", reqs)

    def load(printer, *spools):
        manager = _Mgr({printer.id: _ams(*spools)})
        monkeypatch.setattr(MANAGER, manager)
        monkeypatch.setattr("backend.app.api.routes.filament_matching.printer_manager", manager)
        return manager

    return load


class TestPicks:
    def test_only_what_differs_is_kept(self):
        loaded = [tray(0, "PLA", RED), tray(1, "PA11-CF", BLACK)]
        need = [req(1, "PA11-CF", BLACK), req(2, "PA11-CF", BLACK), req(3, "PLA", RED)]
        assert fm.accepted_picks(need, loaded, [0, 1, 254]) == [
            {"slot_id": 1, "tray": 0, "wants": "PA11-CF", "has": "PLA"},
            {"slot_id": 3, "tray": 254, "wants": "PLA", "has": ""},
        ]
        assert fm.accepted_picks(need, loaded, None) == [] == fm.accepted_picks(need, loaded, [-1, 1, -1])

    def test_names_that_belong_together(self):
        """What the printer's screen calls PA-CF is the nearest to PA11-CF, so it fits without a pick too."""
        assert fm.match(PLATE, [tray(0, "PLA", BLACK), tray(1, "PA-CF", BLACK)]).mapping == [1]

    def test_matching_keeps_the_pick(self):
        loaded = [tray(0, "PLA", RED), tray(1, "PA-CF", BLACK)]
        accepted = fm.read_accepted(json.dumps(fm.accepted_picks(PLATE, loaded, [0])))
        for res in (
            fm.match(PLATE, loaded, accepted=accepted),
            fm.check_mapping(PLATE, loaded, [0], accepted=accepted),
        ):
            assert res.ok and res.mapping == [0] and res.slots[0].note == "picked by hand"
        assert not fm.check_mapping(PLATE, loaded, [0]).ok

    def test_another_spool_in_its_place_is_not_the_pick(self):
        accepted = {1: {"slot_id": 1, "tray": 0, "wants": "PA11-CF", "has": "PLA"}}
        assert not fm.match(PLATE, [tray(0, "TPU", RED)], accepted=accepted).ok
        assert fm.match(PLATE, [tray(0, "TPU", RED), tray(1, "PA11-CF", BLACK)], accepted=accepted).mapping == [1]

    @pytest.mark.parametrize("text", [None, "", "no json", "[1]", '[{"tray": 1}]', "{}"])
    def test_unreadable_is_no_pick(self, text):
        assert fm.read_accepted(text) == {}


class TestStart:
    """The check right before a print is sent."""

    async def _mapping(self, db, item, pid):
        return await scheduler._ensure_ams_mapping(db, pid, item)

    async def test_the_pick_prints(self, db_session, farm):
        printer = await _printer(db_session, "H3C")
        farm(printer, ("PLA", RED), ("PA-CF", BLACK))
        item = await _item(db_session, printer_id=printer.id, ams_mapping="[0]", filament_confirmed=True)
        # Without the pick on record the engine looks for a better spool, as it does for a mapping made elsewhere
        assert "PLA" in await scheduler.pick_gone(db_session, item, [0])
        item.filament_accepted = await scheduler.accepted_for(db_session, item, [0])
        assert json.loads(item.filament_accepted) == [{"slot_id": 1, "tray": 0, "wants": "PA11-CF", "has": "PLA"}]
        assert await scheduler.pick_gone(db_session, item, [0]) is None

    async def test_a_swapped_spool_is_noticed(self, db_session, farm):
        printer = await _printer(db_session, "H3C")
        farm(printer, ("PLA", RED))
        item = await _item(db_session, printer_id=printer.id, ams_mapping="[0]", filament_confirmed=True)
        item.filament_accepted = await scheduler.accepted_for(db_session, item, [0])
        farm(printer, ("TPU", RED))
        assert "TPU" in await scheduler.pick_gone(db_session, item, [0])
        farm(printer, ("PA11-CF", BLACK))  # the right one went in: fine again
        assert await scheduler.pick_gone(db_session, item, [0]) is None

    async def test_a_printer_that_names_no_material(self, db_session, farm):
        printer = await _printer(db_session, "MK4S")
        farm(printer)
        item = await _item(db_session, printer_id=printer.id, ams_mapping="[254]", filament_confirmed=True)
        assert await scheduler.accepted_for(db_session, item, [254]) is None
        assert await scheduler.pick_gone(db_session, item, [254]) is None

    async def test_an_external_spool_it_has_no_name_for(self, db_session, farm):
        printer = await _printer(db_session, "H2C")
        farm(printer, ("PLA", RED))
        item = await _item(db_session, printer_id=printer.id, ams_mapping="[254]", filament_confirmed=True)
        item.filament_accepted = await scheduler.accepted_for(db_session, item, [254])
        assert json.loads(item.filament_accepted)[0] == {"slot_id": 1, "tray": 254, "wants": "PA11-CF", "has": ""}
        assert await scheduler.pick_gone(db_session, item, [254]) is None

    async def test_a_job_matched_again_keeps_the_pick(self, db_session, farm, monkeypatch):
        """A reprint isn't confirmed: it is matched afresh, and lands on the same spool while that is there."""
        printer = await _printer(db_session, "H3C")
        farm(printer, ("PLA", RED), ("TPU", WHITE))
        monkeypatch.setattr(scheduler, "_is_printer_idle", lambda pid, require_plate_clear=True: True)
        picks = json.dumps([{"slot_id": 1, "tray": 0, "wants": "PA11-CF", "has": "PLA"}])
        item = await _item(db_session, printer_id=printer.id, ams_mapping="[0]", filament_accepted=picks)
        ctx = await scheduler._filament_context(db_session)
        assert await scheduler._hold_for_filament(db_session, item, printer.id, ctx) is False
        assert item.ams_mapping == "[0]" and item.filament_unmatched is None
        farm(printer, ("TPU", WHITE), ("TPU", WHITE))
        scheduler._filament_req_memo.clear()
        assert await scheduler._hold_for_filament(db_session, item, printer.id, ctx) is True
        assert item.waiting_reason.startswith("Filament doesn't match")

    def test_the_chamber_is_warmed_for_the_file(self, monkeypatch):
        """PLA loaded where PA11-CF was sliced: the chamber follows the plate, like the other temperatures."""
        status = _ams(("PLA", RED), ("ABS", WHITE))
        monkeypatch.setattr(MANAGER, _Mgr({1: status}))
        monkeypatch.setattr("backend.app.services.printer_manager.printer_manager", _Mgr({1: status}))
        item = PrintQueueItem(
            printer_id=1,
            ams_mapping="[0]",
            filament_accepted=json.dumps([{"slot_id": 1, "tray": 0, "wants": "PA11-CF", "has": "PLA"}]),
        )
        targets = {"PLA": 0, "PA11-CF": 60, "ABS": 50}
        s = PrintScheduler()
        monkeypatch.setattr(s, "_target_for_tray_type", lambda ftype, t: t.get(ftype or "", 0))
        assert s._derive_chamber_target(SimpleNamespace(id=1), targets, item) == 60
        item.filament_accepted = None
        assert s._derive_chamber_target(SimpleNamespace(id=1), targets, item) == 0


class TestRoutes:
    async def test_picked_when_queueing(self, async_client, db_session, farm, archive_factory):
        printer = await _printer(db_session, "H3C")
        await db_session.commit()
        farm(printer, ("PLA", RED))
        archive = await archive_factory(printer.id)
        body = {"printer_id": printer.id, "archive_id": archive.id, "ams_mapping": [0], "manual_start": True}
        r = await async_client.post("/api/v1/queue/", json=body)
        assert r.status_code == 200, r.text
        pick = [{"slot_id": 1, "tray": 0, "wants": "PA11-CF", "has": "PLA"}]
        job = r.json()
        assert job["filament_confirmed"] and job["filament_accepted"] == pick
        check = (await async_client.get(f"/api/v1/queue/{job['id']}/preflight")).json()
        assert "missing filament" not in json.dumps(check)

        # Another job's picks, given with its mapping: matched again, not confirmed
        again = await async_client.post(
            "/api/v1/queue/", json={**body, "filament_confirmed": False, "filament_accepted": pick}
        )
        assert again.status_code == 200, again.text
        assert not again.json()["filament_confirmed"] and again.json()["filament_accepted"] == pick

    async def test_picked_later_and_taken_back(self, async_client, db_session, farm):
        printer = await _printer(db_session, "H3C")
        await db_session.commit()
        farm(printer, ("PLA", RED), ("PA11-CF", BLACK))
        item = await _item(db_session, printer_id=printer.id)
        url = f"/api/v1/queue/{item.id}"
        assert (await async_client.patch(url, json={"ams_mapping": [0]})).json()["filament_accepted"][0]["has"] == "PLA"
        assert (await async_client.patch(url, json={"ams_mapping": [1]})).json()["filament_accepted"] == []
        r = await async_client.post(
            f"/api/v1/filament-matching/queue/{item.id}/mapping",
            json={"printer_id": printer.id, "slots": [{"slot_id": 1, "global_tray_id": 0}]},
        )
        assert r.status_code == 200, r.text
        await db_session.refresh(item)
        assert item.ams_mapping == "[0]" and fm.read_accepted(item.filament_accepted)[1]["has"] == "PLA"
        drop_printer_resolved(item)  # moved to another printer
        assert item.ams_mapping is None and item.filament_accepted is None
