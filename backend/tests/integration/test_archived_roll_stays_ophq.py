"""An archived roll stays archived while it is still in the printer (OpenPrintHQ).

Archiving a loaded Spoolman spool frees its slot. The roll is usually still in
there, so the next AMS report used to bring it straight back: a tagged roll as a
new spool, an untagged one as a new full spool, or a shelf roll of the same
filament was linked to the slot in its place.
"""

import logging
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.settings import Settings
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.services.spoolman import SpoolmanClient
from backend.tests._fixtures.spoolman_tags import BASE_URL, FakeSpoolman, client_for

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

UUID = "9E0B0717BEE94D7887EB1D8DFD1A14F3"
TAG = "D3E68F3200000100"
ARCHIVE = "/api/v1/spoolman/inventory/spools"


def _tray(tagged: bool = False, **more) -> dict:
    tags = {"tray_uuid": UUID, "tag_uid": TAG, "tray_info_idx": "GFA00"} if tagged else {}
    return {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 0, "exists": True, **tags, **more}


EMPTY = {"id": 0, "tray_type": "", "tray_color": "", "exists": False}


@pytest.fixture
async def printer_id(db_session, printer_factory) -> int:
    db_session.add(Settings(key="spoolman_enabled", value="true"))
    db_session.add(Settings(key="spoolman_url", value=BASE_URL))
    printer = await printer_factory()
    db_session.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=0, spoolman_spool_id=42))
    await db_session.commit()
    return printer.id


@contextmanager
def _farm(test_engine, fake: FakeSpoolman):
    """Archive route and AMS sync against ``fake``; a created spool gets id 100 and up."""
    client = client_for(fake)
    getter = AsyncMock(return_value=client)

    async def create_spool(self, **kw):
        return fake.add_spool(max([99, *fake.spools]) + 1)

    with (
        patch(
            "backend.app.main.async_session",
            async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False),
        ),
        patch("backend.app.main.get_spoolman_client", getter),
        patch("backend.app.api.routes.spoolman_inventory._get_client", getter),
        patch("backend.app.api.routes.spoolman_inventory.ws_manager.broadcast", AsyncMock()),
        patch("backend.app.main._broadcast_unknown_tag", new_callable=AsyncMock) as prompt,
        patch.object(SpoolmanClient, "create_spool", create_spool),
        patch.object(SpoolmanClient, "_find_or_create_filament", AsyncMock(return_value={"id": 1})),
        patch.object(SpoolmanClient, "find_or_create_filament", AsyncMock(return_value=1)),
    ):
        yield prompt


async def _report(printer_id: int, tray: dict, printing: bool = False) -> None:
    from backend.app.main import _sync_ams_to_spoolman

    await _sync_ams_to_spoolman(printer_id, [{"id": 0, "tray": [tray]}], logging.getLogger(__name__), printing)


async def _slot(db_session) -> int | None:
    db_session.expire_all()
    return await db_session.scalar(select(SpoolmanSlotAssignment.spoolman_spool_id))


async def _notes(db_session) -> list[str]:
    db_session.expire_all()
    return list(
        (await db_session.execute(select(Settings.key).where(Settings.key.startswith("archived_slot")))).scalars()
    )


@pytest.mark.parametrize("tagged", [True, False])
@pytest.mark.parametrize("bulk", [True, False])
async def test_the_archived_roll_does_not_come_back(async_client, test_engine, db_session, printer_id, tagged, bulk):
    fake = FakeSpoolman()
    fake.add_spool(42, extra_tag=UUID if tagged else None, tags=[UUID] if tagged else ())
    fake.add_spool(7)  # a shelf roll of the same filament, with more on it
    with _farm(test_engine, fake) as prompt:
        await _report(printer_id, _tray(tagged))
        assert await _slot(db_session) == 42
        if bulk:
            answer = await async_client.post(f"{ARCHIVE}/bulk-archive", json={"ids": [42]})
        else:
            answer = await async_client.post(f"{ARCHIVE}/42/archive")
        assert answer.status_code == 200
        for _ in range(3):
            await _report(printer_id, _tray(tagged))

    assert sorted(fake.spools) == [7, 42]
    assert fake.spools[42]["archived"] is True
    assert await _slot(db_session) is None
    prompt.assert_not_awaited()


@pytest.mark.parametrize("tagged", [True, False])
async def test_put_back_in_stock_it_is_in_its_slot_again(async_client, test_engine, db_session, printer_id, tagged):
    fake = FakeSpoolman()
    fake.add_spool(42, extra_tag=UUID if tagged else None, tags=[UUID] if tagged else ())
    fake.add_spool(7)["remaining_weight"] = 1000.0
    with _farm(test_engine, fake):
        await async_client.post(f"{ARCHIVE}/42/archive")
        await _report(printer_id, _tray(tagged))
        await async_client.post(f"{ARCHIVE}/42/restore")
        await _report(printer_id, _tray(tagged))

    assert await _slot(db_session) == 42
    assert await _notes(db_session) == []


@pytest.mark.parametrize("between", [EMPTY, None])
async def test_the_next_roll_is_found(async_client, test_engine, db_session, printer_id, between):
    """Taken out and another put in; or the swap was missed and another color shows."""
    fake = FakeSpoolman()
    fake.add_spool(42)
    with _farm(test_engine, fake):
        await async_client.post(f"{ARCHIVE}/42/archive")
        await _report(printer_id, _tray())
        if between:
            await _report(printer_id, between)
            assert await _notes(db_session) == []
        await _report(printer_id, _tray() if between else _tray(tray_color="0000FFFF"))

    assert await _slot(db_session) == 100
    assert await _notes(db_session) == []


async def test_a_tagged_roll_after_an_untagged_one(async_client, test_engine, db_session, printer_id):
    fake = FakeSpoolman()
    fake.add_spool(42)
    with _farm(test_engine, fake):
        await async_client.post(f"{ARCHIVE}/42/archive")
        await _report(printer_id, _tray(True))

    assert await _slot(db_session) == 100
    assert await _notes(db_session) == []


async def test_a_roll_assigned_by_hand_ends_it(async_client, test_engine, db_session, printer_id):
    fake = FakeSpoolman()
    fake.add_spool(42)
    fake.add_spool(7)
    with _farm(test_engine, fake):
        await async_client.post(f"{ARCHIVE}/42/archive")
        await _report(printer_id, _tray())
        db_session.add(SpoolmanSlotAssignment(printer_id=printer_id, ams_id=0, tray_id=0, spoolman_spool_id=7))
        await db_session.commit()
        await _report(printer_id, _tray())

    assert await _slot(db_session) == 7
    assert await _notes(db_session) == []


async def test_archived_while_it_prints(async_client, test_engine, db_session, printer_id, archive_factory):
    """The slot is kept for the print's count, then freed, and the roll still doesn't come back."""
    from backend.app.models.active_print_spoolman import ActivePrintSpoolman
    from backend.app.services.spoolman_tracking import release_archived_slot_rows

    fake = FakeSpoolman()
    fake.add_spool(42)
    archive = await archive_factory(printer_id, status="printing", with_run=False)
    db_session.add(ActivePrintSpoolman(printer_id=printer_id, archive_id=archive.id, filament_usage=[], ams_trays={}))
    await db_session.commit()
    real_db = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    with _farm(test_engine, fake):
        await async_client.post(f"{ARCHIVE}/42/archive")
        await _report(printer_id, _tray(), printing=True)
        assert await _slot(db_session) == 42
        await db_session.execute(ActivePrintSpoolman.__table__.delete())
        await db_session.commit()
        with (
            patch("backend.app.services.spoolman_tracking.async_session", real_db),
            patch(
                "backend.app.services.spoolman_tracking._get_spoolman_client_with_fallback",
                AsyncMock(return_value=client_for(fake)),
            ),
            patch("backend.app.core.websocket.ws_manager.broadcast", AsyncMock()),
        ):
            await release_archived_slot_rows(printer_id)
        await _report(printer_id, _tray())

    assert sorted(fake.spools) == [42]
    assert await _slot(db_session) is None


async def test_an_unknown_tag_still_becomes_a_spool(test_engine, db_session, printer_id):
    fake = FakeSpoolman()
    fake.add_spool(42)
    fake.add_spool(5, extra_tag="11223344", archived=True)
    with _farm(test_engine, fake):
        await _report(printer_id, _tray(True))

    assert await _slot(db_session) == 100


@pytest.mark.parametrize("path", ["/api/v1/spoolman/sync/{}", "/api/v1/spoolman/sync-all"])
@pytest.mark.parametrize("held", [True, False])
async def test_the_sync_buttons_say_why(async_client, test_engine, db_session, printer_id, path, held):
    """An archived roll's slot, and a slot with an unknown tag while adding spools is off."""
    db_session.add(Settings(key="auto_add_unknown_rfid", value="false"))
    await db_session.commit()
    fake = FakeSpoolman()
    if held:
        fake.add_spool(42, extra_tag=UUID, archived=True)
    state = SimpleNamespace(state="IDLE", raw_data={"ams": [{"id": 0, "tray": [_tray(True)]}]})
    with (
        _farm(test_engine, fake),
        patch("backend.app.api.routes.spoolman.get_spoolman_client", AsyncMock(return_value=client_for(fake))),
        patch("backend.app.api.routes.spoolman.printer_manager") as pm,
    ):
        pm.get_status.return_value = state
        answer = (await async_client.post(path.format(printer_id))).json()

    assert answer["errors"] == []
    why = "Spool 42 is in this slot and is archived" if held else "Auto-add disabled; add to inventory manually"
    assert [s["reason"] for s in answer["skipped"]] == [why]
