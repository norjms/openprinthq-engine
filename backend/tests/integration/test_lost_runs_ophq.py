"""Prints no end will ever reach are closed (OPHQ-349)."""

from datetime import datetime

from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.archive import PrintArchive
from backend.app.models.print_log import INCLUDE_OPEN_RUNS, RUN_OPEN, PrintLogEntry
from backend.app.services.print_log import close_lost_runs

BEGAN = datetime(2026, 12, 11, 16, 44)


def _archive(name, printer_id):
    return PrintArchive(
        filename=name,
        file_path="",
        file_size=0,
        print_name=name,
        status="printing",
        printer_id=printer_id,
        started_at=BEGAN,
    )


async def _all(db):
    query = select(PrintLogEntry).execution_options(**{INCLUDE_OPEN_RUNS: True, "populate_existing": True})
    return {run.print_name: run for run in (await db.scalars(query)).all()}


async def test_prints_nobody_can_end(async_client: AsyncClient, db_session, printer_factory):
    here = await printer_factory(name="Here")
    now = await printer_factory(name="Prints now")
    of_removed, alive, before_runs = (
        _archive("removed.gcode", None),
        _archive("alive.gcode", here.id),
        _archive("old.gcode", None),
    )
    db_session.add_all([of_removed, alive, before_runs])
    await db_session.flush()

    def run(name, printer_id, archive_id):
        return PrintLogEntry(
            print_name=name,
            printer_id=printer_id,
            printer_name=name,
            archive_id=archive_id,
            status=RUN_OPEN,
            started_at=BEGAN,
        )

    db_session.add_all(
        [
            run("removed", 4711, of_removed.id),  # its printer was taken off the farm
            run("alive", here.id, alive.id),  # the reconcile's to judge
            run("deleted", here.id, None),  # its archive was deleted
            run("deleted, printing", now.id, None),
        ]
    )
    await db_session.commit()

    assert await close_lost_runs(db_session, {here.id}) == 3
    await db_session.commit()

    runs = await _all(db_session)
    assert {name: r.status for name, r in runs.items()} == {
        "removed": "aborted",
        "alive": RUN_OPEN,
        "deleted": "aborted",
        "deleted, printing": RUN_OPEN,
    }
    ended = runs["removed"]
    assert (ended.duration_seconds, ended.duration_unmeasured, ended.failure_reason) == (0, True, "noStatusUpdate")
    for archive in (of_removed, alive, before_runs):
        await db_session.refresh(archive)
    assert (of_removed.status, alive.status, before_runs.status) == ("aborted", "printing", "aborted")
    assert await close_lost_runs(db_session, {here.id}) == 0
