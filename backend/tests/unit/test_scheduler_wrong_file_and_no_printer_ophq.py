"""What the scheduler does with rows that can't start as they stand (OPHQ-347 to 349)."""

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
from backend.app.core.database import Base, _migrate_plate_clear_default
from backend.app.models.library import LibraryFile
from backend.app.models.print_log import PrintLogEntry
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.waiting import waiting_on

SCHED = "backend.app.services.print_scheduler"


@pytest.fixture
async def farm():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        for pid, name, kind, model in ((1, "H2D", "bambu", "H2D"), (2, "U1", "klipper", "Snapmaker U1")):
            db.add(
                Printer(
                    id=pid,
                    name=name,
                    serial_number=name,
                    ip_address="10.0.0.1",
                    access_code="x",
                    connection_type=kind,
                    model=model,
                    is_active=True,
                )
            )
        await db.commit()
    yield SimpleNamespace(maker=maker, engine=engine)
    await engine.dispose()


async def _job(farm, *, sliced_for="H2D", position=1, **columns):
    async with farm.maker() as db:
        lib = LibraryFile(
            filename="job.gcode.3mf",
            file_path="/library/job.gcode.3mf",
            file_size=1,
            file_type="gcode.3mf",
            file_metadata={"sliced_for_model": sliced_for} if sliced_for else None,
        )
        db.add(lib)
        await db.flush()
        item = PrintQueueItem(status="pending", position=position, library_file_id=lib.id, **columns)
        db.add(item)
        await db.commit()
        return item.id


async def _look(farm, item_id):
    async with farm.maker() as db:
        return await db.scalar(select(PrintQueueItem).where(PrintQueueItem.id == item_id))


async def _pass(farm, *, awaiting=False, state="IDLE", raw=None):
    """One look at the queue with every printer free. Answers the jobs it would start."""
    sent = []
    scheduler = PrintScheduler()
    status = SimpleNamespace(state=state, connected=True, raw_data=raw or {}, hms_errors=[], nozzles=[])
    with (
        patch(f"{SCHED}.async_session", farm.maker),
        patch("backend.app.core.database.async_session", farm.maker),
        patch(f"{SCHED}.printer_manager.is_connected", MagicMock(return_value=True)),
        patch(f"{SCHED}.printer_manager.get_status", MagicMock(return_value=status)),
        patch(f"{SCHED}.printer_manager.is_awaiting_plate_clear", MagicMock(return_value=awaiting)),
        patch(f"{SCHED}.ha_sensor_manager.blocked_printers", AsyncMock(return_value={})),
        patch(f"{SCHED}.notification_service.on_queue_job_waiting", AsyncMock()),
        patch.object(scheduler, "_launch_uploads", MagicMock(side_effect=lambda ids, *a: sent.extend(ids))),
        patch.object(scheduler, "_ensure_ams_mapping", AsyncMock(return_value=None)),
        patch.object(scheduler, "_hold_for_filament", AsyncMock(return_value=False)),
        patch.object(scheduler, "_block_on_filament_deficit", AsyncMock(return_value=False)),
        patch.object(scheduler, "_block_on_unmatched_filament", AsyncMock(return_value=False)),
        patch.object(scheduler, "_check_auto_drying", AsyncMock()),
    ):
        await scheduler.check_queue()
    return sent


async def test_another_machines_file_never_starts_and_holds_nobody_up(farm):
    wrong = await _job(farm, printer_id=2)
    right = await _job(farm, printer_id=2, sliced_for="Snapmaker U1", position=2)

    assert await _pass(farm) == [right]

    row = await _look(farm, wrong)
    assert row.status == "pending"
    assert row.waiting_reason.startswith("The file was sliced for H2D, and U1 is a Snapmaker U1")
    assert waiting_on(row) == "hardware"


async def test_a_job_without_a_printer_says_so(farm):
    known = await _job(farm)
    unknown = await _job(farm, sliced_for=None, position=2)
    assert await _pass(farm) == []
    assert (await _look(farm, known)).waiting_reason == "No printer chosen. The file was sliced for H2D: choose one"
    assert "doesn't say which one" in (await _look(farm, unknown)).waiting_reason


async def test_a_printer_out_of_service_is_named(farm):
    async with farm.maker() as db:
        (await db.get(Printer, 1)).out_of_service = True
        await db.commit()
    job = await _job(farm, printer_id=1)
    assert await _pass(farm) == []
    assert (await _look(farm, job)).waiting_reason == "Out of service: H2D"


async def test_a_job_waits_for_a_cleared_plate_unless_that_is_off(farm):
    job = await _job(farm, printer_id=1)
    assert await _pass(farm, awaiting=True, state="FINISH") == []
    assert (await _look(farm, job)).waiting_reason == "Waiting for plate confirmation: H2D"
    async with farm.maker() as db:
        db.add(Settings(key="require_plate_clear", value="false"))
        await db.commit()
    assert await _pass(farm, awaiting=True, state="FINISH") == [job]


async def test_a_stopped_klipper_gets_no_job(farm):
    job = await _job(farm, printer_id=2, sliced_for="Snapmaker U1")
    assert await _pass(farm, raw={"klippy_alarm": "shutdown"}) == []
    assert (await _look(farm, job)).waiting_reason.startswith("Klipper has stopped on U1")
    assert await _pass(farm) == [job]


@pytest.mark.parametrize(("printers", "value"), [(True, "false"), (False, "true")])
async def test_the_first_start_writes_the_choice_down(farm, printers, value):
    async with farm.engine.begin() as conn:
        if not printers:
            await conn.execute(text("DELETE FROM printers"))
        await _migrate_plate_clear_default(conn)
        await _migrate_plate_clear_default(conn)
        rows = (await conn.execute(text("SELECT value FROM settings WHERE \"key\" = 'require_plate_clear'"))).all()
    assert [r[0] for r in rows] == [value]


async def test_a_choice_already_made_stays(farm):
    async with farm.engine.begin() as conn:
        await conn.execute(text("INSERT INTO settings (\"key\", value) VALUES ('require_plate_clear', 'true')"))
        await _migrate_plate_clear_default(conn)
        assert (await conn.execute(text("SELECT value FROM settings"))).scalars().all() == ["true"]


class TestNeverStarted:
    """A row 'printing' on a printer that stands still: what its state says may be about the print before."""

    async def _sweep(self, farm, *, printer_id=2, started=None, before=(), log=False):
        scheduler = PrintScheduler()
        now = datetime.now(timezone.utc)
        scheduler._watching_since = now - timedelta(hours=1)
        started = started or now - timedelta(minutes=10)
        job = await _job(farm, printer_id=printer_id, sliced_for=None)
        async with farm.maker() as db:
            row = await db.get(PrintQueueItem, job)
            row.status, row.started_at = "printing", started
            if log:
                db.add(
                    PrintLogEntry(printer_id=printer_id, status="completed", started_at=started.replace(tzinfo=None))
                )
            await db.commit()
        state = SimpleNamespace(state="IDLE", connected=True, raw_data={})
        with (
            patch(f"{SCHED}.async_session", farm.maker),
            patch("backend.app.core.database.async_session", farm.maker),
            patch(f"{SCHED}.printer_manager.get_status", MagicMock(return_value=state)),
        ):
            for seen in before:
                state.state = seen
                await scheduler._close_stranded_printing_items()
            state.state = "FINISH"
            scheduler._terminal_since[printer_id] = time.monotonic() - 1000
            await scheduler._close_stranded_printing_items()
        return await _look(farm, job)

    async def test_it_is_a_failure(self, farm):
        row = await self._sweep(farm)
        assert row.status == "failed" and "never started" in row.error_message

    async def test_one_that_was_seen_printing_is_closed_as_before(self, farm):
        assert (await self._sweep(farm, before=("RUNNING",))).status == "completed"

    async def test_one_the_printer_logged_is_closed_as_before(self, farm):
        assert (await self._sweep(farm, log=True)).status == "completed"

    async def test_nothing_is_claimed_about_a_start_nobody_watched(self, farm):
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        assert (await self._sweep(farm, started=old)).status == "completed"

    async def test_a_bambu_printer_keeps_its_own_watchdog(self, farm):
        assert (await self._sweep(farm, printer_id=1)).status == "completed"
