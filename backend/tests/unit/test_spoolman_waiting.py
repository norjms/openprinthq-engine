"""The usage of a print that ended while Spoolman did not answer is written later (OpenPrintHQ)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.active_print_spoolman import ActivePrintSpoolman
from backend.app.models.settings import Settings
from backend.app.models.spool_usage_history import SpoolUsageHistory
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.models.spoolman_waiting_usage import SpoolmanWaitingUsage
from backend.app.services import spoolman_tracking, spoolman_waiting
from backend.app.services.external_usage import length_to_grams, record_external_print_usage
from backend.app.services.spoolman import SpoolmanNotFoundError, SpoolmanUnavailableError

SPOOL = {"id": 42, "initial_weight": 1000, "price": 20, "filament": {"material": "PLA", "density": 1.24}}


def _down(cause: Exception | None = None) -> SpoolmanUnavailableError:
    exc = SpoolmanUnavailableError("down")
    exc.__cause__ = cause or httpx.ConnectError("refused")
    return exc


def _client(**over):
    client = MagicMock(base_url="http://spoolman.test:8000")
    client.health_check = AsyncMock(return_value=True)
    client.find_spool_by_tag = AsyncMock(return_value=None)
    client.get_spool = AsyncMock(side_effect=lambda spool_id: {**SPOOL, "id": spool_id})
    client.use_spool = AsyncMock(return_value={})
    for name, value in over.items():
        setattr(client, name, value)
    return client


@pytest.fixture
async def farm(test_engine, db_session, printer_factory, archive_factory):
    """A printer whose slot A1 holds spool 42, with a print of 30 g from it that is about to end."""
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    printer = await printer_factory()
    archive = await archive_factory(printer.id, status="printing", with_run=False)
    db_session.add_all(
        [
            Settings(key="spoolman_enabled", value="true"),
            Settings(key="spoolman_url", value="http://spoolman.test:8000"),
            SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=0, spoolman_spool_id=42),
            ActivePrintSpoolman(
                printer_id=printer.id,
                archive_id=archive.id,
                filament_usage=[{"slot_id": 1, "used_g": 30.0}],
                ams_trays={"0": {"tray_type": "PLA"}},
                slot_to_tray=[0],
                layer_usage={"10": {"0": 500.0}, "20": {"0": 1000.0}},
            ),
        ]
    )
    await db_session.commit()
    state = SimpleNamespace(
        layer_num=20, total_layers=20, tray_now=0, last_loaded_tray=0, tray_change_log=[], spool_change_log=[]
    )
    state.raw_data = {"ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA"}]}], "not json": object()}
    here = SimpleNamespace(printer=printer, archive=archive, state=state, client=_client(), db=db_session)
    with (
        patch.object(spoolman_tracking, "async_session", maker),
        patch.object(spoolman_waiting, "async_session", maker),
        patch(
            "backend.app.services.printer_manager.printer_manager.get_status",
            MagicMock(side_effect=lambda _: here.state),
        ),
        patch.object(spoolman_tracking, "get_spoolman_client", AsyncMock(side_effect=lambda: here.client)),
        patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(side_effect=lambda: here.client)),
    ):
        yield here


async def _waiting(farm) -> list:
    farm.db.expire_all()
    return list((await farm.db.execute(select(SpoolmanWaitingUsage))).scalars())


async def _other_spool_and_print(farm) -> None:
    """What happens while Spoolman is away: another spool goes into the slot and the printer moves on."""
    row = (await farm.db.execute(select(SpoolmanSlotAssignment))).scalar_one()
    row.spoolman_spool_id = 77
    await farm.db.commit()
    farm.state = SimpleNamespace(layer_num=1, total_layers=99, raw_data={}, tray_change_log=[[3, 0], [2, 1]])


async def test_a_finished_print_is_taken_off_its_own_spool_once_spoolman_is_back(farm):
    printer_id, archive_id = farm.printer.id, farm.archive.id
    farm.client.health_check.return_value = False
    await spoolman_tracking.report_usage(printer_id, archive_id)
    assert [(row.kind, row.printer_id, row.archive_id) for row in await _waiting(farm)] == [
        ("finished", printer_id, archive_id)
    ]
    farm.client.use_spool.assert_not_awaited()
    assert await spoolman_waiting.run_waiting() == 1  # still away
    await _other_spool_and_print(farm)

    farm.client.health_check.return_value = True
    assert await spoolman_waiting.run_waiting() == 0
    farm.client.use_spool.assert_awaited_once_with(42, 30.0)
    assert await _waiting(farm) == []
    used = (await farm.db.execute(select(SpoolUsageHistory))).scalars().all()
    assert [(u.spoolman_spool_id, u.weight_used, u.archive_id, u.cost) for u in used] == [(42, 30.0, archive_id, 0.6)]
    assert await spoolman_waiting.run_waiting() == 0
    farm.client.use_spool.assert_awaited_once()


async def test_a_stopped_print_is_taken_off_up_to_where_it_stopped(farm):
    printer_id, archive_id = farm.printer.id, farm.archive.id
    farm.state.layer_num = 10
    farm.client.health_check.return_value = False
    await spoolman_tracking.cleanup_tracking(printer_id, archive_id, farm.db, last_layer_num=10, status="cancelled")
    assert [row.kind for row in await _waiting(farm)] == ["partial"]
    await _other_spool_and_print(farm)
    # The same file is printing again: its tracking stays.
    farm.db.add(ActivePrintSpoolman(printer_id=printer_id, archive_id=archive_id, ams_trays={}))
    await farm.db.commit()

    farm.client.health_check.return_value = True
    assert await spoolman_waiting.run_waiting() == 0
    farm.client.use_spool.assert_awaited_once_with(42, 15.0)
    used = (await farm.db.execute(select(SpoolUsageHistory))).scalars().all()
    assert [(u.weight_used, u.status) for u in used] == [(15.0, "cancelled")]
    assert (await farm.db.execute(select(ActivePrintSpoolman))).scalars().all()


async def test_a_charge_that_fails_on_the_way_is_kept_alone(farm):
    farm.client.use_spool.side_effect = _down()
    await spoolman_tracking.report_usage(farm.printer.id, farm.archive.id)
    (row,) = await _waiting(farm)
    assert (row.kind, row.payload["spool_id"], row.payload["grams"], row.payload["asked_at"]) == (
        "charge",
        42,
        30.0,
        None,
    )
    assert await spoolman_waiting.run_waiting() == 1

    farm.client.use_spool = AsyncMock(return_value={})
    assert await spoolman_waiting.run_waiting() == 0
    farm.client.use_spool.assert_awaited_once_with(42, 30.0)
    used = (await farm.db.execute(select(SpoolUsageHistory))).scalars().all()
    assert [(u.spoolman_spool_id, u.weight_used) for u in used] == [(42, 30.0)]


@pytest.mark.parametrize(("last_used", "asked_again"), [("2099-01-01T00:00:00Z", False), ("2020-01-01T00:00:00", True)])
async def test_a_charge_without_an_answer_is_not_booked_twice(farm, last_used, asked_again):
    farm.client.use_spool.side_effect = _down(httpx.ReadTimeout("slow"))
    await spoolman_tracking.report_usage(farm.printer.id, farm.archive.id)
    farm.client.use_spool = AsyncMock(return_value={})
    farm.client.get_spool = AsyncMock(return_value={**SPOOL, "last_used": last_used})
    assert await spoolman_waiting.run_waiting() == 0
    assert farm.client.use_spool.await_count == asked_again


async def test_a_spool_that_is_gone_does_not_hold_up_the_rest(farm):
    await spoolman_waiting.keep_charge(farm.printer.id, 1, grams=5.0)
    await spoolman_waiting.keep_charge(farm.printer.id, 2, grams=6.0)

    async def get_spool(spool_id):
        if spool_id == 1:
            raise SpoolmanNotFoundError("gone")
        return {**SPOOL, "id": spool_id}

    farm.client.get_spool = AsyncMock(side_effect=get_spool)
    assert await spoolman_waiting.run_waiting() == 0
    farm.client.use_spool.assert_awaited_once_with(2, 6.0)


async def test_a_klipper_print_waits_as_a_length(farm):
    slot = (await farm.db.execute(select(SpoolmanSlotAssignment))).scalar_one()
    slot.ams_id = 255
    await farm.db.commit()
    farm.client.get_spool = AsyncMock(side_effect=_down())
    told = await record_external_print_usage(
        farm.db, printer_id=farm.printer.id, filament_used_mm=2000.0, print_name="part.gcode", status="completed"
    )
    assert told["waiting"] and told["grams"] == round(length_to_grams(2000.0, 1.24), 2)
    farm.client.get_spool = AsyncMock(return_value={**SPOOL, "filament": {"density": 1.04, "diameter": 1.75}})
    assert await spoolman_waiting.run_waiting() == 0
    farm.client.use_spool.assert_awaited_once_with(42, round(length_to_grams(2000.0, 1.04), 2))
