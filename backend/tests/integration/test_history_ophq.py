"""What the history pages ask: a period by the person's own day, every video, and power that is a guess (OPHQ-350)."""

from datetime import datetime

import pytest
from sqlalchemy import select, text

from backend.app.core.database import _migrate_energy_estimated
from backend.app.models.print_log import PrintLogEntry

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def test_a_period_in_another_time_zone(async_client, db_session):
    for name, when in (
        ("before", datetime(2026, 12, 1, 5, 59)),
        ("first", datetime(2026, 12, 1, 6, 1)),
        ("last", datetime(2027, 1, 1, 5, 59)),
    ):
        db_session.add(PrintLogEntry(print_name=name, status="completed", created_at=when))
    await db_session.commit()
    # December in Chicago, as the page asks for it.
    answer = await async_client.get(
        "/api/v1/print-log/", params={"date_from": "2026-12-01T06:00:00.000Z", "date_to": "2027-01-01T05:59:59.999Z"}
    )
    assert answer.status_code == 200, answer.text
    assert sorted(e["print_name"] for e in answer.json()["items"]) == ["first", "last"]


async def test_only_the_prints_with_a_video(async_client, archive_factory, printer_factory):
    printer = await printer_factory()
    film = await archive_factory(printer.id, print_name="film", timelapse_path="archives/1/a.mp4")
    await archive_factory(printer.id, print_name="none")
    await archive_factory(printer.id, print_name="emptied", timelapse_path="")
    listed = (await async_client.get("/api/v1/archives/?has_timelapse=true&limit=500")).json()
    assert [a["id"] for a in listed] == [film.id]
    without = (await async_client.get("/api/v1/archives/?has_timelapse=false&limit=500")).json()
    assert sorted(a["print_name"] for a in without) == ["emptied", "none"]


async def test_power_that_was_a_guess_says_so_after_the_update(async_client, db_session, test_engine):
    db_session.add_all(
        [
            PrintLogEntry(print_name="guess", status="completed", duration_seconds=7200, energy_kwh=0.2),
            PrintLogEntry(print_name="read", status="completed", duration_seconds=7200, energy_kwh=0.431),
            PrintLogEntry(
                print_name="plug", status="completed", duration_seconds=7200, energy_kwh=0.2, energy_start_kwh=5.0
            ),
            PrintLogEntry(print_name="none", status="completed", duration_seconds=7200),
        ]
    )
    await db_session.commit()
    async with test_engine.begin() as conn:
        await conn.execute(text("UPDATE print_log_entries SET energy_estimated = NULL"))
        await _migrate_energy_estimated(conn)
        await _migrate_energy_estimated(conn)
    rows = (await db_session.execute(select(PrintLogEntry.print_name, PrintLogEntry.energy_estimated))).all()
    assert dict(map(tuple, rows)) == {"guess": True, "read": False, "plug": False, "none": False}
    stats = (await async_client.get("/api/v1/archives/stats")).json()
    assert stats["energy_estimated_prints"] == 1
