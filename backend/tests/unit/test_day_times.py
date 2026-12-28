"""Electricity prices by time of day, plugs left out of the energy figures, and hours without new jobs."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from backend.app.api.routes.archives import _sum_live_plug_totals, _sum_snapshot_deltas
from backend.app.api.routes.settings import get_setting, set_setting
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings
from backend.app.models.smart_plug import SmartPlug
from backend.app.models.smart_plug_energy_snapshot import SmartPlugEnergySnapshot
from backend.app.schemas.settings import AppSettingsUpdate
from backend.app.services.day_times import clock_text, no_start_until, price_at
from backend.app.services.energy_plug import energy_plug_candidates
from backend.app.services.energy_price import current_price, snapshot_cost
from backend.app.services.waiting import waiting_on
from backend.tests.unit.test_scheduler_busy_reasons_3018 import _scheduler, one_printer  # noqa: F401

CHICAGO = "America/Chicago"
NIGHT = json.dumps({"tz": CHICAGO, "slots": [{"from": "23:00", "to": "07:00", "price": 0.12}]})
CLOSED = json.dumps({"on": True, "from": "22:00", "to": "07:00", "tz": CHICAGO})


def utc(hour: int, minute: int = 0, day: int = 28) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (utc(4, 59), None),  # 10:59 PM in Chicago
        (utc(5), 0.12),  # 11 PM
        (utc(12, 59), 0.12),  # 6:59 AM
        (utc(13), None),  # 7 AM
    ],
)
def test_the_price_follows_the_clock_on_the_wall(moment, expected):
    assert price_at(NIGHT, moment) == expected


@pytest.mark.parametrize("raw", [None, "", "x", "[]", '{"slots": 3}', '{"slots": [{"from": "9", "to": "10"}]}'])
def test_a_broken_setting_has_no_price_and_closes_nothing(raw):
    assert price_at(raw, utc(5)) is None
    assert no_start_until(raw, utc(5)) is None


@pytest.mark.asyncio
async def test_current_price_uses_the_time_and_leaves_the_usual_price_alone(db_session):
    await set_setting(db_session, "energy_cost_per_kwh", "0.3")
    await set_setting(db_session, "energy_price_source", "times")
    await set_setting(
        db_session, "energy_price_times", json.dumps({"slots": [{"from": "00:00", "to": "23:59", "price": 0.1}]})
    )
    with patch("backend.app.services.energy_price.price_at", side_effect=[0.1, None]):
        assert await current_price(db_session, remember=True) == 0.1
        assert await current_price(db_session, remember=True) == 0.3
    assert await get_setting(db_session, "energy_cost_per_kwh") == "0.3"


@pytest.mark.parametrize(
    ("moment", "seconds", "until"),
    [
        (utc(18), 3600, None),  # noon, an hour's print
        (utc(5), None, "7:00 AM"),  # 11 PM
        (utc(12, 59), 60, "7:00 AM"),  # 6:59 AM
        (utc(13), 60, None),  # 7 AM
        (utc(2), 2 * 3600, None),  # 8 PM and two hours: done as they begin
        (utc(2), 2 * 3600 + 60, "7:00 AM"),  # one minute more
        (utc(18), 16 * 3600, None),  # never fits between two nights: it only waits for the night itself
        (utc(18), None, None),  # nobody knows how long
    ],
)
def test_when_a_job_may_start(moment, seconds, until):
    again = no_start_until(CLOSED, moment, seconds)
    assert (clock_text(again) if again else None) == until
    assert again is None or again > moment


def test_off_means_off():
    assert no_start_until(CLOSED.replace("true", "false"), utc(5)) is None


@pytest.mark.parametrize(
    "body",
    [
        {"energy_price_times": '{"slots": [{"from": "7", "to": "8", "price": 1}]}'},
        {"energy_price_times": '{"slots": [{"from": "07:00", "to": "08:00", "price": -1}]}'},
        {"energy_price_times": '{"tz": "Mars/Base", "slots": []}'},
        {"queue_no_new_jobs": '{"on": true, "from": "22:00", "to": "22:00"}'},
    ],
)
def test_settings_that_make_no_sense_are_refused(body):
    with pytest.raises(ValidationError):
        AppSettingsUpdate(**body)


def test_settings_are_kept_clean():
    kept = AppSettingsUpdate(energy_price_times=NIGHT, queue_no_new_jobs='{"on": false}')
    assert json.loads(kept.energy_price_times)["slots"][0]["price"] == 0.12
    assert json.loads(kept.queue_no_new_jobs) == {"on": False, "from": "22:00", "to": "07:00", "tz": ""}


@pytest.mark.asyncio
async def test_a_plug_left_out_counts_nowhere(db_session, printer_factory):
    printer = await printer_factory(name="P1")
    counted = SmartPlug(name="printer", ip_address="10.0.0.5", printer_id=printer.id)
    lamp = SmartPlug(name="lamp", ip_address="10.0.0.6", printer_id=printer.id, count_energy=False)
    db_session.add_all([counted, lamp])
    await db_session.flush()
    start = datetime(2026, 9, 1)
    for plug in (counted, lamp):
        for hours, kwh in ((0, 0.0), (1, 2.0)):
            db_session.add(
                SmartPlugEnergySnapshot(
                    plug_id=plug.id, recorded_at=start + timedelta(hours=hours), lifetime_kwh=kwh, price_per_kwh=0.5
                )
            )
    await db_session.commit()

    assert [p.name for p in await energy_plug_candidates(db_session, printer.id)] == ["printer"]
    assert (await _sum_snapshot_deltas(db_session, dt_from=start, dt_to=None))[0] == pytest.approx(2.0)
    assert (await snapshot_cost(db_session, fallback_price=0.5, dt_from=start)).cost == pytest.approx(1.0)
    with patch("backend.app.services.tasmota.tasmota_service.get_energy", AsyncMock(return_value={"total": 7.0})):
        assert await _sum_live_plug_totals(db_session) == pytest.approx(7.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [True, False])
async def test_the_queue_waits_and_says_until_when(one_printer, closed):  # noqa: F811
    item_id = await one_printer.add_item()
    now = datetime.now(timezone.utc)
    window = {
        "on": closed,
        "from": (now - timedelta(hours=1)).strftime("%H:%M"),
        "to": (now + timedelta(hours=1)).strftime("%H:%M"),
        "tz": "UTC",
    }
    async with one_printer.session_maker() as db:
        db.add(Settings(key="queue_no_new_jobs", value=json.dumps(window)))
        await db.commit()
    async with _scheduler(one_printer, idle=True) as scheduler:
        await scheduler.check_queue()
        await scheduler.wait_for_dispatches() if hasattr(scheduler, "wait_for_dispatches") else None
    async with one_printer.session_maker() as db:
        item = await db.get(PrintQueueItem, item_id)
    if closed:
        assert item.status == "pending"
        assert (item.waiting_reason or "").startswith("No new jobs until ")
        assert waiting_on(item) == "hours"
    else:
        assert not (item.waiting_reason or "").startswith("No new jobs")
