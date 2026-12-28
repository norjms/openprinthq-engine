"""A plate cleared by an MQTT message: only while it waits, only when allowed, never from a retained message."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.services import plate_ready
from backend.app.services.mqtt_relay import MQTTRelayService


@pytest.fixture
def gate(test_engine, monkeypatch):
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("backend.app.core.database.async_session", maker)
    waiting = set()
    monkeypatch.setattr(
        plate_ready,
        "printer_manager",
        SimpleNamespace(
            is_awaiting_plate_clear=lambda pid: pid in waiting,
            set_awaiting_plate_clear=lambda pid, on: waiting.add(pid) if on else waiting.discard(pid),
        ),
    )
    return waiting


async def test_only_a_plate_that_waits(gate, printer_factory):
    p = await printer_factory(serial_number="MQ1")
    assert not await plate_ready.from_mqtt("MQ1", "ON")
    gate.add(p.id)
    assert not await plate_ready.from_mqtt("MQ1", "OFF")
    assert not await plate_ready.from_mqtt("OTHER", "ON")
    assert gate == {p.id}
    assert await plate_ready.from_mqtt("MQ1", "ON")
    assert gate == set()


async def test_messages(monkeypatch):
    seen = []

    async def take(serial, payload):
        seen.append((serial, payload))
        return True

    monkeypatch.setattr(plate_ready, "from_mqtt", take)
    relay = MQTTRelayService()
    relay._loop = asyncio.get_running_loop()

    def send(topic="bambuddy/printers/S1/plate_clear/set", retain=False):
        relay._on_message(None, None, SimpleNamespace(topic=topic, retain=retain, payload=b"ON"))

    send()
    relay.take_ready = True
    send(retain=True)
    send(topic="bambuddy/printers/S1/status")
    send()
    await asyncio.sleep(0.05)
    assert seen == [("S1", "ON")]


def test_it_subscribes_only_when_allowed():
    relay, client = MQTTRelayService(), MagicMock()
    relay._on_connect(client, None, None, 0, None)
    client.subscribe.assert_not_called()
    relay.take_ready = True
    relay._on_connect(client, None, None, 0, None)
    assert client.subscribe.call_args.args[0] == "bambuddy/printers/+/plate_clear/set"
