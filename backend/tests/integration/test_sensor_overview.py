"""Every sensor in one answer, a look at a topic, and the machine's live figures."""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from backend.app.services.ha_sensor_manager import SensorReading, ha_sensor_manager
from backend.app.services.location_ha_sensor_manager import location_ha_sensor_manager


@pytest.mark.asyncio
@pytest.mark.integration
async def test_printers_and_places_in_one_list(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    place = (await async_client.post("/api/v1/inventory/locations", json={"name": "Dry box"})).json()
    with (
        patch.object(ha_sensor_manager, "refresh_one", AsyncMock()),
        patch.object(location_ha_sensor_manager, "refresh_one", AsyncMock()),
    ):
        door = await async_client.post(
            "/api/v1/ha-sensors/",
            json={"printer_id": printer.id, "name": "Door", "entity_id": "mqtt:home/door", "alert_state": "on"},
        )
        box = await async_client.post(
            "/api/v1/location-ha-sensors/",
            json={
                "location_id": place["id"],
                "name": "Humidity",
                "entity_id": "mqtt:home/box#humidity",
                "kind": "numeric",
                "unit": "%",
                "alert_above": 40,
            },
        )
    assert (door.status_code, box.status_code) == (200, 200), (door.text, box.text)
    location_ha_sensor_manager._readings[box.json()["id"]] = SensorReading("44", 44.0, True, True)
    try:
        rows = (await async_client.get("/api/v1/ha-sensors/overview")).json()
    finally:
        location_ha_sensor_manager._readings.clear()
    assert [(r["name"], r["printer_id"], r["location_id"]) for r in rows] == [
        ("Door", printer.id, None),
        ("Humidity", None, place["id"]),
    ]
    assert (rows[1]["value"], rows[1]["alerting"], rows[1]["alert_above"]) == (44.0, True, 40.0)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_topic_without_a_broker_says_what_to_do(async_client: AsyncClient):
    r = await async_client.get("/api/v1/ha-sensors/mqtt-topic", params={"topic": "home/door"})
    assert r.status_code == 409 and "MQTT broker" in r.json()["detail"]
    assert (await async_client.get("/api/v1/ha-sensors/mqtt-topic", params={"topic": "home/#"})).status_code == 422


@pytest.mark.asyncio
@pytest.mark.integration
async def test_live_figures(async_client: AsyncClient):
    body = (await async_client.get("/api/v1/system/live")).json()
    assert body["memory"]["total_bytes"] > 0 and body["disk"]["total_bytes"] > 0
    assert set(body["network"]) == {"scope", "received_per_second", "sent_per_second"}
