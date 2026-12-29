"""ESPHome devices: added once they answer, their key never sent back, removed when nothing reads them."""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.esphome_device import ESPHomeDevice
from backend.app.services.esphome import esphome_service
from backend.app.services.ha_sensor_manager import ha_sensor_manager

KEY = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU="
URL = "/api/v1/esphome-devices/"


@pytest.fixture
def answers():
    """The devices' answers: None is a device that connected."""
    with (
        patch.object(esphome_service, "apply", AsyncMock()),
        patch.object(esphome_service, "forget", AsyncMock()) as forget,
        patch.object(esphome_service, "wait_for", AsyncMock(return_value=None)) as wait_for,
        patch.object(esphome_service, "status", lambda _id: (True, None)),
    ):
        wait_for.forget = forget
        yield wait_for


@pytest.mark.asyncio
@pytest.mark.integration
async def test_add_change_and_remove(async_client: AsyncClient, printer_factory, answers, db_session):
    made = await async_client.post(URL, json={"name": "Dry box", "host": "192.0.2.70", "encryption_key": KEY})
    assert made.status_code == 200, made.text
    device = made.json()
    assert device == {
        "id": device["id"],
        "name": "Dry box",
        "host": "192.0.2.70",
        "port": 6053,
        "has_key": True,
        "connected": True,
        "problem": None,
    }
    saved = (await db_session.execute(select(ESPHomeDevice.encryption_key))).scalar_one()
    assert saved and saved != KEY
    again = await async_client.post(URL, json={"name": "Again", "host": "192.0.2.70"})
    assert again.status_code == 400 and "already" in again.json()["detail"]

    one = f"{URL}{device['id']}"
    kept = await async_client.patch(one, json={"name": "Dry box 2"})
    assert (kept.json()["name"], kept.json()["has_key"]) == ("Dry box 2", True)
    assert (await async_client.patch(one, json={"encryption_key": ""})).json()["has_key"] is False

    printer = await printer_factory()
    with patch.object(ha_sensor_manager, "refresh_one", AsyncMock()):
        sensor = await async_client.post(
            "/api/v1/ha-sensors/",
            json={"printer_id": printer.id, "name": "Lid", "entity_id": f"esphome:{device['id']}#binary_sensor.lid"},
        )
    assert sensor.status_code == 200, sensor.text
    used = await async_client.delete(one)
    assert used.status_code == 409 and "1 sensor still reads" in used.json()["detail"]
    await async_client.delete(f"/api/v1/ha-sensors/{sensor.json()['id']}")
    assert (await async_client.delete(one)).status_code == 200
    assert (await async_client.get(URL)).json() == []


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_device_that_doesnt_answer_is_not_kept(async_client: AsyncClient, answers):
    answers.return_value = "The device doesn't answer."
    r = await async_client.post(URL, json={"name": "Dry box", "host": "192.0.2.71"})
    assert (r.status_code, r.json()["detail"]) == (400, "The device doesn't answer.")
    assert (await async_client.get(URL)).json() == []
    answers.forget.assert_awaited_once()
