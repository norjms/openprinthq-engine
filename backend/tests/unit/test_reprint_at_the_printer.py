"""A print started again on the printer's own screen (OpenPrintHQ): which slot feeds it, and a start the engine missed."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app import main
from backend.app.models.archive import PrintArchive
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.services import spool_assignment_notifications as notices
from backend.app.services.bambu_mqtt import ams_ht_trays_in_mapping, url_without_query
from backend.tests.unit.test_h3c_ams3h import _client, _frame


def test_an_ams_ht_in_a_reprints_mapping():
    """An H2C reprint from its AMS-HT was announced as [512], which no spool is assigned to."""
    assert ams_ht_trays_in_mapping([512]) == [128]
    assert ams_ht_trays_in_mapping([-1, 2, 516, 40, 253, 128]) == [-1, 2, 129, 40, 253, 128]
    assert ams_ht_trays_in_mapping(None) is None


def test_a_signed_address_is_logged_without_its_signature():
    assert url_without_query("https://a.example/f.3mf?X-Amz-Signature=s") == "https://a.example/f.3mf"
    assert url_without_query("file:///userdata/model/history/a.gcode.3mf").endswith("a.gcode.3mf")


class TestWhatFeedsARackPrinter:
    def _fed(self, slot, snow):
        frame = _frame()
        frame["ams"]["tray_now"] = str(slot)
        frame["device"]["extruder"]["info"][0]["snow"] = snow
        client = _client()
        client._process_message({"print": frame})
        return client

    def test_a_spool_holder_is_not_the_first_slot_of_the_ams(self):
        assert self._fed(0, (253 << 8) | 0).state.tray_now == 253

    def test_the_ams_own_slots_stay(self):
        assert self._fed(0, 32 << 8).state.tray_now == 28
        assert self._fed(3, (32 << 8) | 3).state.tray_now == 31

    def test_a_regular_ams_and_an_ams_ht_on_an_input(self):
        assert self._fed(2, (1 << 8) | 2).state.tray_now == 6
        assert self._fed(0, 128 << 8).state.tray_now == 128

    def test_an_old_word_of_the_nozzle_does_not_count_for_another_slot(self):
        client = self._fed(0, 253 << 8)
        client._process_message({"print": {"ams": {"tray_now": "4"}}})
        assert client.state.tray_now == 32
        client._process_message({"print": {"ams": {"tray_now": "0"}}})
        assert client.state.tray_now == 253

    def test_nothing_loaded_stays_nothing(self):
        assert self._fed(255, 65535).state.tray_now == 255


@pytest.fixture
async def farm(db_session):
    db_session.add(Printer(id=1, name="P3C", serial_number="SN1", ip_address="192.0.2.1", access_code="1"))
    db_session.add(
        Printer(
            id=2, name="MK4S", serial_number="SN2", ip_address="192.0.2.2", access_code="", connection_type="prusalink"
        )
    )
    await db_session.commit()
    maker = MagicMock()
    maker.return_value.__aenter__ = AsyncMock(return_value=db_session)
    maker.return_value.__aexit__ = AsyncMock(return_value=False)
    return maker


JOB = {"filename": "/data/Metadata/plate_1.gcode", "subtask_name": "Coin jig"}


class TestAStartTheEngineMissed:
    async def _look(self, maker, *, data=JOB, **status):
        state = SimpleNamespace(
            **{"connected": True, "state": "RUNNING", "subtask_name": "Coin jig", "subtask_id": "0", **status}
        )
        start = AsyncMock()
        with (
            patch.object(main, "_LATE_START_WAIT_S", 0),
            patch.object(main, "async_session", maker),
            patch.object(main, "on_print_start", start),
            patch.object(main.printer_manager, "get_status", return_value=state),
        ):
            taken = await main._archive_start_seen_late(1, data)
        assert taken is bool(start.await_count)
        return start

    async def test_is_taken_up_without_the_plate_check(self, farm):
        start = await self._look(farm)
        assert start.await_args.args == (1, {**JOB, "already_running": True})

    async def test_not_the_print_that_was_running_before_the_restart(self, farm, db_session):
        db_session.add(PrintArchive(printer_id=1, filename="a", file_path="", file_size=0, status="printing"))
        await db_session.commit()
        (await self._look(farm)).assert_not_awaited()

    async def test_not_a_job_already_in_the_history(self, farm, db_session):
        db_session.add(
            PrintArchive(
                printer_id=1, filename="a", file_path="", file_size=0, status="completed", subtask_id="77"
            )
        )
        await db_session.commit()
        (await self._look(farm, subtask_id="77")).assert_not_awaited()
        (await self._look(farm, subtask_id="78")).assert_awaited_once()

    async def test_not_when_the_print_is_over_or_another_one(self, farm):
        (await self._look(farm, state="FINISH")).assert_not_awaited()
        (await self._look(farm, subtask_name="Lid")).assert_not_awaited()
        (await self._look(farm, connected=False)).assert_not_awaited()

    async def test_not_the_printers_own_job(self, farm):
        own = {"filename": "/usr/etc/print/auto_cali_for_user.gcode", "subtask_name": "Coin jig"}
        (await self._look(farm, data=own)).assert_not_awaited()

    async def test_not_where_prints_are_not_kept(self, farm, db_session):
        db_session.add(Settings(key="auto_archive", value="false"))
        await db_session.commit()
        (await self._look(farm)).assert_not_awaited()


class TestAPrinterWithoutASpool:
    async def _start(self, maker, printer_id, data=None, vt_tray=None):
        told = AsyncMock()
        state = SimpleNamespace(raw_data={"vt_tray": vt_tray or []})
        with (
            patch.object(notices, "async_session", maker),
            patch.object(notices.printer_manager, "get_status", return_value=state),
            patch.object(notices.ws_manager, "send_missing_spool_assignment", new=AsyncMock()),
            patch.object(notices.notification_service, "on_print_missing_spool_assignment", new=told),
        ):
            await notices.notify_missing_spool_assignments_on_print_start(printer_id, data or {}, MagicMock())
        return [slot["slot"] for call in told.await_args_list for slot in call.kwargs["missing_slots"]]

    async def _assign(self, db, printer_id):
        db.add(Settings(key="spoolman_enabled", value="true"))
        db.add(SpoolmanSlotAssignment(printer_id=printer_id, ams_id=255, tray_id=0, spoolman_spool_id=5))
        await db.commit()

    async def test_is_said_when_a_print_starts(self, farm, db_session):
        await self._assign(db_session, 1)
        assert await self._start(farm, 2) == ["Spool holder"]
        assert await self._start(farm, 2, vt_tray=[{"id": 0}, {"id": 1}]) == ["Toolheads"]

    async def test_not_with_a_spool_nor_on_a_farm_without_spools(self, farm, db_session):
        assert await self._start(farm, 2) == []
        await self._assign(db_session, 2)
        assert await self._start(farm, 2) == []

    async def test_a_bambu_without_a_mapping_says_nothing(self, farm, db_session):
        await self._assign(db_session, 2)
        assert await self._start(farm, 1) == []
