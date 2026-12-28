"""Alerts a printer clears by itself: which can be picked, when a pause is sent on, and when it is left alone."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.printer_alarm import AlarmAutoClearEvent, PrinterAlarm
from backend.app.services import alarm_feed as af, auto_clear as ac, hms_actions
from backend.app.services.hms_errors import describe_fault

CAMERA = "05008092"  # Toolhead Camera initialization failed
NOZZLE_CAMERA = "0C00010000020014"  # Nozzle Camera is malfunctioning
DRYING = "0702250000020001"  # AMS C uses printer power for drying
SILENT = ("0500060000020005", "0500060000020006")  # camera codes Bambu gives no text for
DOOR = "0300960000030001"
FEED = "0702220000020010"
RUNOUT = "07028011"
PLATE = "05008062"


def fault(full: str):
    n = int(full, 16)
    attr, code = (n >> 32, n & 0xFFFFFFFF) if len(full) == 16 else (n, n & 0xFFFF)
    severity = (code >> 16) if len(full) == 16 else {4: 1, 8: 2, 12: 3}[(code >> 12) & 0xF]
    return SimpleNamespace(
        attr=attr,
        code=f"0x{code:x}",
        severity=severity,
        full_code=full,
        description=describe_fault(full, "31B"),
        job_id="7",
    )


class BambuMQTTClient:
    """Stands in for the real one (source_of goes by class name): it keeps what it was told."""

    serial_number = "31B0TEST"

    def __init__(self, clock):
        self.clock, self.sent, self.control_sent = clock, [], {}

    def _say(self, what):
        self.sent.append(what)
        self.control_sent[what] = self.clock()
        return True

    def resume_print(self):
        return self._say("resume")

    def execute_hms_action(self, full, action, job_id=None):
        assert (action, job_id) == ("IGNORE_RESUME", "7") and len(full) == 8
        return self._say("ignore")


class Farm:
    """One H2C, driven by hand: every step moves the clock and passes the printer's report on, as main.py does."""

    def __init__(self, monkeypatch):
        self.t = 1000.0
        self.day = datetime(2026, 12, 26, 20, 0, 0)
        self.client = BambuMQTTClient(lambda: self.t)
        self.state = SimpleNamespace(
            connected=True, state="IDLE", hms_errors=[], raw_data={}, stg_cur=-1, subtask_name="Retraction"
        )
        self.told = []
        monkeypatch.setattr(ac, "_clock", lambda: self.t)
        monkeypatch.setattr(af, "_clock", lambda: self.t)
        monkeypatch.setattr(af, "_now", lambda: self.day + timedelta(seconds=self.t))
        monkeypatch.setattr(ac, "spawn_background_task", lambda coro, name=None: coro.close())
        from backend.app.services import printer_manager as pm
        from backend.app.services.notification_service import notification_service

        monkeypatch.setattr(pm.printer_manager, "get_status", lambda i: self.state)
        monkeypatch.setattr(pm.printer_manager, "get_client", lambda i: self.client)

        async def told(printer_id, name, kind, db, text, **kw):
            self.told.append(text)

        monkeypatch.setattr(notification_service, "on_printer_error", told)

    async def report(self, state=None, codes=None, after=0.0, stage=None):
        self.t += after
        if state:
            self.state.state = state
        if stage is not None:
            self.state.stg_cur = stage
        if codes is not None:
            self.state.hms_errors = [fault(c) for c in codes]
        await af.observe(10, self.state, self.client)
        await ac.observe(10, self.state, self.client)

    async def look(self, after=0.0):
        self.t += after
        await ac.check(10)

    async def to_the_pause(self, *more, start=("IDLE",), at=127.0, code=CAMERA):
        """A print as the H2C's go: the drying alert, the nozzle camera 43 seconds before the pause, then the pause."""
        await self.report("IDLE", [])
        await self.report("PREPARE", [*SILENT], after=5)
        await self.report("RUNNING", [*SILENT, DRYING], after=3)
        await self.report(codes=[*SILENT, DRYING, NOZZLE_CAMERA], after=at - 46)
        await self.report("PAUSE", [*SILENT, DRYING, NOZZLE_CAMERA, code, *more], after=43)


@pytest.fixture
async def farm(test_engine, monkeypatch):
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("backend.app.core.database.async_session", maker)
    af.reset()
    ac.reset()
    f = Farm(monkeypatch)
    f.maker = maker
    await ac.pick(10, "bambu", "0500_8092", True, "James")
    yield f
    af.reset()
    ac.reset()


async def events(farm) -> list[AlarmAutoClearEvent]:
    async with farm.maker() as db:
        return list((await db.execute(select(AlarmAutoClearEvent).order_by(AlarmAutoClearEvent.id))).scalars())


class TestWhatCanBePicked:
    @pytest.mark.parametrize("code", [c for s, c in ac.OFFERED if s == "bambu"])
    def test_bambus_own_window_offers_to_ignore_it(self, code):
        full = code.replace("_", "")
        assert full[4] == "8"  # a print_error that pauses
        assert any("IGNORE_RESUME" in d.get(full, []) for d in hms_actions._actions.values())
        assert describe_fault(full)

    @pytest.mark.parametrize(
        "code",
        [
            "0500_8061",  # no plate on the bed
            "0500_808C",  # plate crooked
            "0500_809B",  # plate may collide
            "0500_8053",  # wrong nozzle
            "0500_8081",  # hotend not installed
            "0500_8093",  # no silicone sleeve: heat
            "0500_808D",  # cutter
            "0500_809C",  # no text
            "0300_8003",  # spaghetti
            "0C00_803F",  # nozzle clump
            "0702_8011",  # runout
        ],
    )
    async def test_these_are_never_offered(self, farm, code):
        with pytest.raises(ValueError):
            await ac.pick(10, "bambu", code, True)

    def test_by_model(self):
        h2c, h2d = ac.offered_on("bambu", "31B8"), ac.offered_on("bambu", "0948")
        assert "0500_8092" in h2c and "0500_8062" in h2c and "0500_8092" in h2d
        assert ac.offered_on("bambu", "0398") == []  # an A1 reports none of them
        assert "0500_8092" in ac.offered_on("bambu", "32X8")  # an H3C, which Bambu's list of buttons leaves out
        assert ac.offered_on("klipper", None) == [] and ac.offered_on("prusalink", None) == []
        assert ac.offered_on("elegoo", None) == ["25"]


class TestTheH2C:
    async def test_the_camera_alert_is_cleared_and_the_print_goes_on(self, farm):
        await farm.to_the_pause()
        assert ac.expects(10, "bambu", "0500_8092")
        await farm.look(after=5)
        assert farm.client.sent == ["resume"]
        await farm.report("RUNNING", [*SILENT, DRYING, NOZZLE_CAMERA], after=9)
        [e] = await events(farm)
        assert (e.result, e.tries, e.job, e.why, e.code) == ("went_on", 1, "Retraction", None, "0500_8092")
        async with farm.maker() as db:
            row = (await db.execute(select(PrinterAlarm).where(PrinterAlarm.code == "0500_8092"))).scalar_one()
        assert row.dismissed_by == ac.BY
        for _ in range(4):
            await farm.look(after=30)
        assert farm.client.sent == ["resume"] and farm.told == []

    async def test_not_picked_is_left_alone(self, farm):
        await ac.pick(10, "bambu", "0500_8092", False)
        await farm.to_the_pause()
        await farm.look(after=5)
        assert farm.client.sent == [] and await events(farm) == []
        assert not ac.expects(10, "bambu", "0500_8092")

    async def test_three_tries_then_it_stays_up(self, farm):
        await farm.to_the_pause()
        await farm.look(after=5)
        for _ in range(3):
            await farm.look(after=10)  # sooner than every 30 seconds: nothing
        for _ in range(8):
            await farm.look(after=30)
        assert farm.client.sent == ["resume", "ignore", "resume"]
        [e] = await events(farm)
        assert (e.result, e.tries) == ("gave_up", 3) and "3 tries" in e.why
        assert farm.told and "Toolhead Camera" in farm.told[0]
        assert not ac.expects(10, "bambu", "0500_8092")

    async def test_tries_count_for_the_whole_print_and_start_again_with_the_next(self, farm):
        await farm.to_the_pause()
        for _ in range(3):
            await farm.look(after=5)
            await farm.report("RUNNING", [], after=5)
            await farm.report("PAUSE", [CAMERA], after=70)
        await farm.look(after=5)
        assert len(farm.client.sent) == 3
        assert [e.result for e in await events(farm)] == ["went_on", "went_on", "went_on", "gave_up"]
        await farm.report("FAILED", [], after=5)
        await farm.to_the_pause()
        await farm.look(after=5)
        assert len(farm.client.sent) == 4

    async def test_a_plate_alert_is_ignored_not_resumed(self, farm):
        await ac.pick(10, "bambu", "0500_8062", True)
        await farm.to_the_pause(code=PLATE)
        await farm.look(after=5)
        await farm.look(after=30)
        assert farm.client.sent == ["ignore", "ignore"]


class TestLeftAlone:
    async def left(self, farm, words: str):
        for _ in range(3):
            await farm.look(after=30)
        assert farm.client.sent == []
        [e] = await events(farm)
        assert e.result == "left_alone" and words in e.why, e.why
        assert len(farm.told) == 1

    async def test_a_pause_somebody_pressed(self, farm):
        await farm.report("RUNNING", [])
        await farm.report("PAUSE", [], after=60)
        await farm.look(after=30)
        assert farm.client.sent == [] and await events(farm) == []
        await farm.report(codes=[CAMERA], after=30)  # the camera gives up while it stands there
        await self.left(farm, "paused already")

    async def test_pause_or_stop_sent_from_the_hub(self, farm):
        await farm.report("RUNNING", [])
        farm.client.control_sent["pause"] = farm.t + 100
        await farm.report("PAUSE", [CAMERA], after=110)
        await self.left(farm, "Pause was pressed")

    async def test_stop_pressed_while_it_waits(self, farm, monkeypatch):
        await farm.to_the_pause()
        monkeypatch.setattr("backend.app.main._user_stopped_printers", {10})
        await self.left(farm, "Stop was pressed")

    async def test_another_alert_that_came_with_it(self, farm):
        await farm.report("RUNNING", [])
        await farm.report("PAUSE", [CAMERA, DRYING], after=120)
        await self.left(farm, "Another alert came with it")

    async def test_and_stays_left_when_that_one_goes(self, farm):
        await farm.to_the_pause("0702200000020021")
        await farm.look(after=5)
        await farm.report(codes=[*SILENT, DRYING, NOZZLE_CAMERA, CAMERA], after=20)
        await farm.look(after=30)
        assert farm.client.sent == []

    async def test_a_filament_runout_instead(self, farm):
        await farm.to_the_pause(code=RUNOUT)
        await farm.look(after=5)
        assert farm.client.sent == [] and await events(farm) == []

    async def test_a_runout_after_the_print_went_on(self, farm):
        await farm.to_the_pause()
        await farm.look(after=5)
        await farm.report("RUNNING", [DRYING], after=9)
        await farm.report("PAUSE", [DRYING, RUNOUT], after=34)
        await farm.look(after=5)
        await farm.look(after=30)
        assert farm.client.sent == ["resume"]

    async def test_an_open_door_however_long(self, farm):
        await farm.report("IDLE", [DOOR])
        await farm.report("RUNNING", [DOOR], after=5)
        await farm.report("PAUSE", [DOOR, CAMERA], after=120)
        await self.left(farm, "door")

    async def test_a_fatal_alert(self, farm):
        await farm.report("RUNNING", ["0300010000010001"])
        await farm.report("PAUSE", ["0300010000010001", CAMERA], after=120)
        await self.left(farm, "also reports")

    async def test_a_stage_with_its_own_cause(self, farm):
        await farm.report("RUNNING", [])
        await farm.report("PAUSE", [CAMERA], after=120, stage=34)
        await self.left(farm, "first layer error")

    async def test_later_than_the_start_of_the_print(self, farm):
        await farm.report("RUNNING", [])
        await farm.report("PAUSE", [CAMERA], after=21 * 60)
        await self.left(farm, "first 20 minutes")

    async def test_paused_before_the_engine_was_there(self, farm):
        await farm.report("PAUSE", [CAMERA])
        await self.left(farm, "didn't see the print stop")

    async def test_the_printer_on_hold(self, farm, monkeypatch):
        monkeypatch.setattr("backend.app.services.failure_detection.is_held", lambda i: True)
        await farm.to_the_pause()
        await self.left(farm, "on hold")

    async def test_nothing_is_sent_while_a_command_is_on_its_way(self, farm, monkeypatch):
        await farm.to_the_pause()
        monkeypatch.setattr("backend.app.services.bambu_signed_control.busy", lambda s: True)
        await farm.look(after=5)
        assert farm.client.sent == []
        monkeypatch.setattr("backend.app.services.bambu_signed_control.busy", lambda s: False)
        farm.client.resume_print()  # somebody pressed Resume themselves
        await farm.look(after=5)
        assert farm.client.sent == ["resume"]

    async def test_not_connected(self, farm):
        await farm.to_the_pause()
        farm.state.connected = False
        await farm.look(after=30)
        assert farm.client.sent == [] and await events(farm) == []


class TestStandingAlerts:
    async def test_cleared_on_the_hub_and_back_in_a_moment_is_still_standing(self, farm):
        await farm.report("RUNNING", [NOZZLE_CAMERA])
        await farm.report(codes=[], after=100)
        await farm.report(codes=[NOZZLE_CAMERA], after=15)
        await farm.report("PAUSE", [NOZZLE_CAMERA, CAMERA], after=4)
        await farm.look(after=5)
        assert farm.client.sent == ["resume"]

    async def test_away_for_long_is_a_new_one(self, farm):
        await farm.report("RUNNING", [DRYING])
        await farm.report(codes=[], after=10)
        await farm.report(codes=[], after=100)
        await farm.report("PAUSE", [DRYING, CAMERA], after=4)
        await farm.look(after=5)
        assert farm.client.sent == []

    async def test_another_camera_alert_never_counts(self, farm):
        await farm.report("RUNNING", [])
        await farm.report("PAUSE", [NOZZLE_CAMERA, CAMERA], after=120)
        await farm.look(after=5)
        assert farm.client.sent == ["resume"]

    async def test_a_maintenance_reminder_does_not_count(self, farm):
        await farm.to_the_pause("0501040000030004")
        await farm.look(after=5)
        assert farm.client.sent == ["resume"]


CUTTING_BASE = "0C00040000010014"  # Cutting Protection Base not detected: the same short code as the nozzle camera's


class TestAlertsThatStopNothing:
    """The nozzle camera alert: up from the first minute of every H2C print to its end, which prints on."""

    @pytest.fixture
    async def quiet(self, farm):
        await ac.pick(10, "bambu", NOZZLE_CAMERA, True, "James")
        return farm

    async def rows(self, farm, code="0C00_0014") -> list[PrinterAlarm]:
        async with farm.maker() as db:
            q = select(PrinterAlarm).where(PrinterAlarm.code == code).order_by(PrinterAlarm.id)
            return list((await db.execute(q)).scalars())

    def test_what_is_offered_is_about_a_camera_and_has_a_text(self):
        for (source, code), note in ac.STANDING.items():
            assert source == "bambu" and len(code) == 16 and code[8:12] in ("0002", "0003") and note
            assert "camera" in describe_fault(code).lower() and not ac._NEVER_WITH.search(describe_fault(code))
        assert not set(ac.STANDING) & set(ac.OFFERED)

    def test_by_model(self):
        assert NOZZLE_CAMERA in ac.offered_on("bambu", "31B8") and NOZZLE_CAMERA not in ac.offered_on("bambu", "0398")

    async def test_a_whole_print(self, quiet):
        farm = quiet
        await farm.to_the_pause()
        assert ac.hides(10, NOZZLE_CAMERA) and not ac.hides(10, CAMERA)
        await farm.look(after=5)
        await farm.report("RUNNING", [*SILENT, DRYING, NOZZLE_CAMERA], after=9)
        for _ in range(5):
            await farm.report(after=300)
        # The H2C drops it now and then, and it is the same alert again.
        await farm.report(codes=[*SILENT], after=5)
        await farm.report(codes=[*SILENT], after=40)
        await farm.report(codes=[*SILENT, NOZZLE_CAMERA], after=400)
        [row] = await self.rows(farm)
        assert row.dismissed_by == ac.BY and row.acknowledged_at and row.cleared_at is None
        assert farm.client.sent == ["resume"] and farm.told == []  # the one for the toolhead camera
        assert [(e.code, e.result) for e in await events(farm)] == [
            (NOZZLE_CAMERA, "cleared"),
            ("0500_8092", "went_on"),
        ]
        # The next print: a new alert, off the list again.
        await farm.report("FINISH", [], after=60)
        await farm.report(after=40)
        await farm.report("RUNNING", [NOZZLE_CAMERA], after=1000)
        assert [r.dismissed_by for r in await self.rows(farm)] == [ac.BY, ac.BY]
        assert [e.result for e in await events(farm)] == ["cleared", "went_on", "cleared"]

    async def test_not_picked_it_shows(self, farm):
        await farm.to_the_pause()
        [row] = await self.rows(farm)
        assert row.dismissed_at is None and not ac.hides(10, NOZZLE_CAMERA)

    async def test_picked_while_it_is_up_and_turned_off_again(self, farm):
        await farm.report("RUNNING", [NOZZLE_CAMERA])
        await ac.pick(10, "bambu", NOZZLE_CAMERA, True, "James")
        assert (await self.rows(farm))[0].dismissed_by == ac.BY
        await ac.pick(10, "bambu", NOZZLE_CAMERA, False, "James")
        assert (await self.rows(farm))[0].dismissed_at is None
        assert farm.client.sent == [] and farm.told == []

    async def test_somebody_cleared_it_first(self, farm):
        await farm.report("RUNNING", [NOZZLE_CAMERA])
        await af.dismiss([(await self.rows(farm))[0].id], "James")
        await ac.pick(10, "bambu", NOZZLE_CAMERA, True, "James")
        await ac.pick(10, "bambu", NOZZLE_CAMERA, False, "James")
        assert (await self.rows(farm))[0].dismissed_by == "James"

    async def test_another_alert_at_the_same_time_shows(self, quiet):
        await quiet.report("RUNNING", [NOZZLE_CAMERA, DRYING, DOOR])
        for code in ("0702_0001", "0300_0001"):
            assert (await self.rows(quiet, code))[0].dismissed_at is None

    async def test_an_alert_with_the_same_short_code_shows(self, quiet):
        await quiet.report("RUNNING", [CUTTING_BASE])
        assert not ac.hides(10, CUTTING_BASE)
        await quiet.report("FINISH", [], after=5)
        await quiet.report(after=40)
        await quiet.report("RUNNING", [NOZZLE_CAMERA], after=1000)
        await quiet.report(codes=[NOZZLE_CAMERA, CUTTING_BASE], after=60)  # beside it
        row = (await self.rows(quiet))[-1]
        assert row.dismissed_at is None and row.full_code == CUTTING_BASE and "Cutting" in row.message
        await quiet.report(codes=[NOZZLE_CAMERA], after=60)
        row = (await self.rows(quiet))[-1]
        assert row.dismissed_by == ac.BY and row.full_code == NOZZLE_CAMERA
        assert [e.result for e in await events(quiet)] == ["cleared"]

    async def test_a_pause_nothing_else_explains_shows_it(self, quiet):
        await quiet.report("RUNNING", [])
        await quiet.report(codes=[NOZZLE_CAMERA], after=80)
        await quiet.report("PAUSE", after=40)
        assert (await self.rows(quiet))[0].dismissed_at is not None  # the reason can come a moment later
        await quiet.report(after=11)
        assert (await self.rows(quiet))[0].dismissed_at is None and not ac.hides(10, NOZZLE_CAMERA)
        assert len(quiet.told) == 1 and quiet.client.sent == []
        await quiet.report(after=60)
        assert (await events(quiet))[-1].result == "left_alone" and len(await events(quiet)) == 2
        await quiet.report("RUNNING", after=60)
        assert (await self.rows(quiet))[0].dismissed_by == ac.BY and len(await events(quiet)) == 2

    async def test_and_in_a_print_started_right_after_the_last_one(self, quiet):
        await quiet.report("RUNNING", [NOZZLE_CAMERA])
        await quiet.report("FINISH", [], after=600)
        await quiet.report("RUNNING", [], after=46)
        await quiet.report(codes=[NOZZLE_CAMERA], after=10)
        assert (await self.rows(quiet))[-1].dismissed_by == ac.BY
        await quiet.report("PAUSE", after=20)
        await quiet.report(after=11)
        assert (await self.rows(quiet))[-1].dismissed_at is None and len(quiet.told) == 1

    async def test_a_pause_with_a_reason_of_its_own_does_not(self, quiet):
        await quiet.report("RUNNING", [NOZZLE_CAMERA])
        await quiet.report("PAUSE", after=30)
        await quiet.report(codes=[NOZZLE_CAMERA, RUNOUT], after=2)
        await quiet.report(after=60)
        await quiet.report(codes=[NOZZLE_CAMERA], after=5)  # its alert cleared from the list, the print still stands
        await quiet.report(after=60)
        assert (await self.rows(quiet))[0].dismissed_by == ac.BY and quiet.told == []

    async def test_a_pause_somebody_pressed_or_long_after_does_not(self, quiet):
        await quiet.report("RUNNING", [NOZZLE_CAMERA])
        quiet.client.control_sent["pause"] = quiet.t + 30
        await quiet.report("PAUSE", after=31)
        await quiet.report(after=60)
        assert (await self.rows(quiet))[0].dismissed_by == ac.BY
        quiet.client.control_sent.clear()
        await quiet.report("RUNNING", after=60)
        await quiet.report("PAUSE", after=600)
        await quiet.report(after=60)
        assert (await self.rows(quiet))[0].dismissed_by == ac.BY and quiet.told == []

    async def test_after_a_restart_of_the_engine(self, quiet):
        await quiet.report("RUNNING", [NOZZLE_CAMERA])
        af.reset()
        ac.reset()
        await quiet.report(after=60)
        assert (await self.rows(quiet))[0].dismissed_by == ac.BY and ac.hides(10, NOZZLE_CAMERA)
        assert len(await events(quiet)) == 1

    async def test_it_does_not_change_how_the_toolhead_camera_is_judged(self, quiet):
        await quiet.to_the_pause("0702200000020021")
        await quiet.look(after=5)
        assert quiet.client.sent == [] and (await events(quiet))[-1].why.startswith("The printer also reports: AMS C")


class TestRoutes:
    @pytest.fixture
    async def h2c(self, async_client, printer_factory, test_engine, monkeypatch):
        monkeypatch.setattr(
            "backend.app.core.database.async_session", async_sessionmaker(test_engine, expire_on_commit=False)
        )
        ac.reset()
        yield await printer_factory(name="H2C", serial_number="31B8AP000000001", model="H2C")
        ac.reset()

    async def test_turn_one_on_and_off(self, async_client, h2c, db_session):
        db_session.add(
            PrinterAlarm(
                printer_id=h2c.id, source="bambu", code="0500_8092", severity="serious", message="x", full_code=CAMERA
            )
        )
        await db_session.commit()
        url = f"/api/v1/printers/{h2c.id}/auto-clear"
        d = (await async_client.get(url)).json()
        assert d["window_minutes"] == 20 and d["every_seconds"] == 30 and d["max_tries"] == 3
        top = d["choices"][0]
        assert (top["code"], top["on"], top["seen"]) == ("0500_8092", False, 1)
        assert top["message"].startswith("Toolhead Camera initialization failed")
        assert not any(c["on"] for c in d["choices"]) and d["recent"] == [] and len(d["kept_out"]) > 5
        [alarm] = (await async_client.get("/api/v1/alarms")).json()
        assert alarm["clears_itself"] is False

        r = await async_client.put(url, json={"source": "bambu", "code": "0500_8092", "on": True, "by": "James"})
        assert r.status_code == 200 and [c["code"] for c in r.json()["choices"] if c["on"]] == ["0500_8092"]
        assert (await async_client.get("/api/v1/alarms")).json()[0]["clears_itself"] is True
        r = await async_client.put(url, json={"source": "bambu", "code": "0500_8092", "on": False})
        assert not any(c["on"] for c in r.json()["choices"])

    async def test_one_that_stops_nothing(self, async_client, h2c, db_session):
        for full in (NOZZLE_CAMERA, CUTTING_BASE):
            db_session.add(
                PrinterAlarm(
                    printer_id=h2c.id,
                    source="bambu",
                    code="0C00_0014",
                    severity="serious",
                    message=full,
                    full_code=full,
                )
            )
        await db_session.commit()
        url = f"/api/v1/printers/{h2c.id}/auto-clear"
        top = (await async_client.get(url)).json()["choices"][0]
        assert (top["code"], top["pauses"], top["seen"]) == (NOZZLE_CAMERA, False, 1)
        assert top["message"].startswith("Nozzle Camera is malfunctioning")
        alarms = {a["full_code"]: a for a in (await async_client.get("/api/v1/alarms")).json()}
        assert alarms[NOZZLE_CAMERA]["clears_itself"] is False
        assert alarms[NOZZLE_CAMERA]["auto_clear_code"] == NOZZLE_CAMERA
        assert alarms[CUTTING_BASE]["clears_itself"] is None and alarms[CUTTING_BASE]["auto_clear_code"] is None
        assert (
            await async_client.put(url, json={"source": "bambu", "code": "0C00_0014", "on": True})
        ).status_code == 422
        r = await async_client.put(url, json={"source": "bambu", "code": NOZZLE_CAMERA, "on": True, "by": "James"})
        assert [c["code"] for c in r.json()["choices"] if c["on"]] == [NOZZLE_CAMERA]

    async def test_refusals(self, async_client, h2c):
        url = f"/api/v1/printers/{h2c.id}/auto-clear"
        r = await async_client.put(url, json={"source": "bambu", "code": "0300_8003", "on": True})
        assert r.status_code == 422
        assert (await async_client.get("/api/v1/printers/999/auto-clear")).status_code == 404
