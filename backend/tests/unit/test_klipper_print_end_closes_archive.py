"""A Klipper print's end closes its archive and run.

Klipper / Moonraker printers have no 3MF pipeline, but a print they run still
gets an archive and a run at its start. Their end used to write a Print Log
entry and leave the archive ``printing``, so every reconnect reconciled it
again: one more log entry each time, and the plate-clear gate raised again
after the user had marked the bed clear (a U1 with 25 such archives lost its
Set ready within minutes).
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def _idle_state():
    return SimpleNamespace(
        state="IDLE",
        subtask_id="",
        subtask_name="",
        connected=True,
        raw_data={},
        progress=0.0,
        layer_num=0,
        total_layers=0,
        hms_errors=[],
    )


@pytest.fixture
def engine_patches(test_engine):
    """The completion path's outside world, with the test database behind it."""
    session_maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    pm = MagicMock()
    pm.get_status.return_value = _idle_state()
    pm.get_current_print_user.return_value = None
    pm.get_model.return_value = "U1"
    with (
        patch("backend.app.main.async_session", session_maker),
        patch("backend.app.core.database.async_session", session_maker),
        patch("backend.app.main.printer_manager", pm),
        patch("backend.app.main.ws_manager", MagicMock(send_print_complete=AsyncMock(), broadcast=AsyncMock())),
        patch("backend.app.main.notify_live_activities", MagicMock()),
        patch("backend.app.main._recover_fallback_from_cache_before_eviction", AsyncMock()),
        patch("backend.app.services.bed_ejection.maybe_start_after_print", AsyncMock()),
    ):
        yield pm, session_maker


async def _klipper_printer(printer_factory):
    return await printer_factory(name="u1", connection_type="klipper", model="U1")


@pytest.mark.asyncio
async def test_reconcile_closes_a_klipper_archive_once(engine_patches, printer_factory, archive_factory):
    """The first reconcile closes the stale archive; the next finds nothing."""
    from backend.app.main import reconcile_stale_active_prints
    from backend.app.models.archive import PrintArchive
    from backend.app.models.print_log import PrintLogEntry

    pm, session_maker = engine_patches
    printer = await _klipper_printer(printer_factory)
    started = datetime.now(timezone.utc) - timedelta(days=4)
    stale = await archive_factory(
        printer.id,
        filename="bust.gcode",
        print_name="bust",
        status="printing",
        started_at=started,
        with_run=False,
    )

    assert await reconcile_stale_active_prints(printer.id) == 1
    pm.set_awaiting_plate_clear.assert_called_once_with(printer.id, True)

    async with session_maker() as db:
        archive = await db.get(PrintArchive, stale.id)
        assert archive.status == "aborted"
        assert archive.failure_reason == "noStatusUpdate"
        entries = (await db.scalars(select(PrintLogEntry).where(PrintLogEntry.printer_id == printer.id))).all()
        assert [e.archive_id for e in entries] == [stale.id]

    # Set ready, then the printer reconnects: nothing is closed out again, so
    # the gate stays down.
    pm.set_awaiting_plate_clear.reset_mock()
    assert await reconcile_stale_active_prints(printer.id) == 0
    pm.set_awaiting_plate_clear.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_fills_a_klipper_archives_open_run(engine_patches, printer_factory, archive_factory):
    """A run opened at the start is filled in, not logged beside."""
    from backend.app.main import reconcile_stale_active_prints
    from backend.app.models.archive import PrintArchive
    from backend.app.models.print_log import RUN_OPEN, PrintLogEntry

    _pm, session_maker = engine_patches
    printer = await _klipper_printer(printer_factory)
    stale = await archive_factory(
        printer.id,
        filename="bust.gcode",
        print_name="bust",
        status="printing",
        started_at=datetime.now(timezone.utc) - timedelta(days=4),
        run_status=RUN_OPEN,
    )

    assert await reconcile_stale_active_prints(printer.id) == 1
    assert await reconcile_stale_active_prints(printer.id) == 0

    async with session_maker() as db:
        assert (await db.get(PrintArchive, stale.id)).status == "aborted"
        entries = (await db.scalars(select(PrintLogEntry).where(PrintLogEntry.printer_id == printer.id))).all()
        assert len(entries) == 1
        assert entries[0].archive_id == stale.id
        assert entries[0].status == "cancelled"


@pytest.mark.asyncio
async def test_live_klipper_end_closes_its_archive_and_queue_job(engine_patches, printer_factory, archive_factory):
    """A print seen to end closes the archive of its file and its queue job."""
    from backend.app.main import _close_out_print
    from backend.app.models.archive import PrintArchive
    from backend.app.models.print_queue import PrintQueueItem

    _pm, session_maker = engine_patches
    printer = await _klipper_printer(printer_factory)
    running = await archive_factory(
        printer.id,
        filename="bust.gcode",
        print_name="bust",
        status="printing",
        started_at=datetime.now(timezone.utc) - timedelta(hours=2),
        with_run=False,
    )
    async with session_maker() as db:
        item = PrintQueueItem(printer_id=printer.id, archive_id=running.id, status="printing")
        db.add(item)
        await db.commit()
        item_id = item.id

    await _close_out_print(printer.id, {"status": "completed", "filename": "bust.gcode", "print_duration": 7200})

    async with session_maker() as db:
        archive = await db.get(PrintArchive, running.id)
        assert archive.status == "completed"
        assert archive.failure_reason is None
        assert archive.completed_at is not None
        assert (await db.get(PrintQueueItem, item_id)).status == "completed"


@pytest.mark.asyncio
async def test_live_klipper_end_leaves_another_files_archive(engine_patches, printer_factory, archive_factory):
    """An end of one file does not close a printing archive of another."""
    from backend.app.main import _close_out_print
    from backend.app.models.archive import PrintArchive

    _pm, session_maker = engine_patches
    printer = await _klipper_printer(printer_factory)
    other = await archive_factory(
        printer.id, filename="other.gcode", print_name="other", status="printing", with_run=False
    )

    await _close_out_print(printer.id, {"status": "cancelled", "filename": "bust.gcode"})

    async with session_maker() as db:
        assert (await db.get(PrintArchive, other.id)).status == "printing"
