"""queue_fewest_failures: of the printers a job may go to, one that fails more is taken last (OPHQ-323)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.app.core.database import Base
from backend.app.models.print_log import PrintLogEntry
from backend.app.models.printer import Printer
from backend.app.models.printer_group import PrinterGroup
from backend.app.models.settings import Settings
from backend.app.services import printer_failures
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.printer_failures import Record

HOUR = 3600


async def _farm(log, on=True, order=None, priorities=None):
    """Three X1Cs; 1 has the fewest hours, so it is taken first unless something else decides."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    async with session_maker() as db:
        printers = [
            Printer(
                id=i,
                name=f"X1C-{i}",
                serial_number=f"X1C000{i}",
                ip_address=f"192.0.2.{i}",
                access_code="x",
                model="X1C",
                is_active=True,
                runtime_seconds=i * 10 * HOUR,
                dispatch_priority=(priorities or {}).get(i),
            )
            for i in (1, 2, 3)
        ]
        db.add_all(printers)
        db.add(PrinterGroup(id=1, name="Shelf", name_key="shelf", printers=printers))
        if on is not None:
            db.add(Settings(key="queue_fewest_failures", value="true" if on else "false"))
        if order:
            db.add(Settings(key="model_dispatch_order", value=order))
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for printer_id, material, status, count, days_ago in log:
            db.add_all(
                PrintLogEntry(
                    printer_id=printer_id,
                    filament_type=material,
                    status=status,
                    created_at=now - timedelta(days=days_ago),
                )
                for _ in range(count)
            )
        await db.commit()
    return engine, SimpleNamespace(session_maker=session_maker)


async def _pick(log, exclude=(), group=False, materials=("PLA",), short=(), missing=(), **farm):
    engine, ctx = await _farm(log, **farm)
    scheduler = PrintScheduler()
    why: dict[int, str] = {}

    async def is_short(printer_id):
        return printer_id in short

    try:
        with (
            patch("backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=True)),
            patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
            patch.object(
                scheduler, "_get_missing_filament_types", lambda pid, types: list(types) if pid in missing else []
            ),
        ):
            async with ctx.session_maker() as db:
                find = scheduler._find_idle_printer_for_group if group else scheduler._find_idle_printer_for_model
                picked, _ = await find(
                    db,
                    1 if group else "X1C",
                    set(exclude),
                    list(materials),
                    is_short=is_short,
                    chosen_because=why,
                )
        return picked, why.get(picked)
    finally:
        await engine.dispose()


BAD_FIRST = [
    (1, "PLA", "completed", 30, 1),
    (1, "PLA", "failed", 15, 1),
    (2, "PLA", "completed", 40, 1),
    (2, "PLA", "failed", 1, 1),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [None, False])
async def test_off_the_usual_order_decides(on):
    assert await _pick(BAD_FIRST, on=on, exclude={3}) == (1, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [False, True])
async def test_the_printer_with_fewer_failures_gets_the_job_and_the_job_says_why(group):
    assert await _pick(BAD_FIRST, exclude={3}, group=group) == (
        2,
        "Fewer failed PLA prints: 1 of 41 here, 15 of 45 on X1C-1.",
    )


@pytest.mark.asyncio
async def test_a_printer_that_fails_more_still_prints_when_the_others_cannot():
    assert await _pick(BAD_FIRST, exclude={2, 3}) == (1, None)
    assert await _pick(BAD_FIRST, exclude={3}, missing={2}) == (1, None)


@pytest.mark.asyncio
async def test_no_reason_when_the_other_printer_could_not_have_had_the_job():
    assert await _pick(BAD_FIRST, exclude={1, 3}) == (2, None)
    assert await _pick(BAD_FIRST, exclude={3}, missing={1}) == (2, None)
    assert await _pick(BAD_FIRST, exclude={3}, short={1}) == (2, None)


@pytest.mark.asyncio
async def test_only_prints_of_the_jobs_material_count():
    assert await _pick(BAD_FIRST, exclude={3}, materials=["PETG"]) == (1, None)
    mixed = [(1, "PETG, PLA", "failed", 15, 1), (2, "pla", "completed", 30, 1)]
    assert (await _pick(mixed, exclude={3}))[0] == 2


@pytest.mark.asyncio
async def test_old_prints_and_prints_somebody_stopped_do_not_count():
    log = [
        (1, "PLA", "completed", 10, 1),
        (1, "PLA", "cancelled", 20, 1),
        (1, "PLA", "stopped", 20, 1),
        (1, "PLA", "failed", 20, printer_failures.DAYS + 5),
        (2, "PLA", "completed", 30, 1),
    ]
    assert await _pick(log, exclude={3}) == (1, None)


@pytest.mark.asyncio
async def test_a_priority_somebody_gave_goes_first():
    farm = {"order": "priority", "exclude": {3}}
    assert await _pick(BAD_FIRST, priorities={1: 1, 2: 2}, **farm) == (1, None)
    assert (await _pick(BAD_FIRST, priorities={1: 1, 2: 1}, **farm))[0] == 2


def _order(**records):
    known = {int(k[1:]): Record(*v) for k, v in records.items()}
    return printer_failures.order(sorted(known), known, lambda p: p)


def test_about_as_good_keeps_the_usual_order():
    assert _order(p1=(100, 5), p2=(100, 2)) == [1, 2]
    assert _order(p1=(100, 20), p2=(100, 2)) == [2, 1]


def test_one_bad_print_does_not_put_a_new_printer_last():
    assert _order(p1=(1, 1), p2=(100, 5)) == [1, 2]
    assert _order(p1=(1, 1), p2=(100, 40)) == [1, 2]
    assert _order(p1=(6, 5), p2=(100, 5)) == [2, 1]


def test_nothing_known_changes_nothing():
    assert _order(p1=(0, 0), p2=(0, 0)) == [1, 2]
    assert _order(p1=(0, 0), p2=(50, 1)) == [1, 2]


def test_the_reason_without_a_material():
    assert printer_failures.because(Record(4, 0), Record(9, 3), "Left", None) == (
        "Fewer failed prints: 0 of 4 here, 3 of 9 on Left."
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_the_setting_is_off_and_can_be_turned_on(async_client):
    assert (await async_client.get("/api/v1/settings/")).json()["queue_fewest_failures"] is False
    saved = await async_client.put("/api/v1/settings/", json={"queue_fewest_failures": True})
    assert saved.status_code == 200, saved.text
    assert (await async_client.get("/api/v1/settings/")).json()["queue_fewest_failures"] is True


def test_the_reason_goes_with_the_printer_it_was_given_for():
    from backend.app.api.routes.print_queue import _chosen_because

    why = '{"printer_id": 2, "text": "Fewer failed prints."}'
    assert _chosen_because(SimpleNamespace(printer_id=2, chosen_because=why)) == "Fewer failed prints."
    assert _chosen_because(SimpleNamespace(printer_id=1, chosen_because=why)) is None
    assert _chosen_because(SimpleNamespace(printer_id=None, chosen_because=why)) is None
    assert _chosen_because(SimpleNamespace(printer_id=2, chosen_because=None)) is None
