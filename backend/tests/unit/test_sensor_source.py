"""Sensors read from an MQTT topic beside those from Home Assistant, and the machine's figures."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from backend.app.api.routes import system
from backend.app.schemas.printer_ha_sensor import PrinterHASensorCreate
from backend.app.services import sensor_source as src
from backend.app.services.ha_sensor_manager import evaluate
from backend.app.services.mqtt_relay import mqtt_relay
from backend.app.services.mqtt_smart_plug import MQTTSmartPlugService


@pytest.fixture
def broker():
    service = MQTTSmartPlugService()
    service.client, service.connected, service._configured = MagicMock(), True, True
    with patch.object(mqtt_relay, "_smart_plug_service", service):
        yield service


def says(service, topic, payload):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    service._on_message(service.client, None, SimpleNamespace(topic=topic, payload=text.encode()))


def test_an_id_names_an_entity_or_a_topic():
    base = {"printer_id": 1, "name": "Shelf"}
    PrinterHASensorCreate(**base, entity_id="sensor.shelf", kind="numeric")
    PrinterHASensorCreate(**base, entity_id="mqtt:zigbee2mqtt/shelf 1#humidity", kind="numeric", alert_above=60)
    PrinterHASensorCreate(**base, entity_id="mqtt:home/door", kind="binary", alert_state="on", block_print=True)
    for bad in ("mqtt:", "mqtt:home/#", "mqtt:home/+/door", "switch.fan", "mqtt:" + "a" * 300):
        with pytest.raises(ValidationError):
            PrinterHASensorCreate(**base, entity_id=bad, kind="numeric")
    with pytest.raises(ValidationError):  # Home Assistant's own domains still say the kind
        PrinterHASensorCreate(**base, entity_id="sensor.shelf", kind="binary")


def test_values_in_a_payload():
    payload = {"humidity": 41.5, "battery": {"low": False}, "list": [{"t": 3}], "none": None}
    assert src.as_state(src.value_at(payload, "humidity")) == "41.5"
    assert src.as_state(src.value_at(payload, "battery.low")) == "off"
    assert src.value_at(payload, "list.0.t") == 3
    assert src.value_at(payload, "missing.deep") is None and src.as_state(payload) is None
    assert src.fields(payload) == [
        {"path": "humidity", "value": "41.5"},
        {"path": "battery.low", "value": "off"},
        {"path": "list.0.t", "value": "3"},
    ]
    assert src.fields("23.4") == [{"path": "", "value": "23.4"}]


async def test_a_topic_is_read_with_home_assistant_away(broker):
    ids = ["mqtt:shelf#humidity", "mqtt:door", "sensor.outside"]
    off, fetch = AsyncMock(return_value=False), AsyncMock()
    await src.read_states(None, "printers", ids, off, fetch)
    assert {c.args[0] for c in broker.client.subscribe.call_args_list} == {"shelf", "door"}
    says(broker, "shelf", {"humidity": 62})
    says(broker, "door", "OPEN")
    states = await src.read_states(None, "printers", ids, off, fetch)
    fetch.assert_not_awaited()
    numeric = SimpleNamespace(kind="numeric", unit="%", alert_state=None, alert_above=60, alert_below=None)
    contact = SimpleNamespace(kind="binary", unit=None, alert_state="on", alert_above=None, alert_below=None)
    assert evaluate(numeric, states["mqtt:shelf#humidity"]).alerting
    door = evaluate(contact, states["mqtt:door"])
    assert (door.state, door.alerting) == ("on", True)
    assert not evaluate(numeric, states.get("sensor.outside")).reachable
    # A broker that is away gives no opinion: the last value never holds a print.
    broker.connected = False
    states = await src.read_states(None, "printers", ids, off, fetch)
    assert not evaluate(contact, states["mqtt:door"]).reachable


async def test_only_home_assistants_sensors_and_it_is_not_set_up(broker):
    assert await src.read_states(None, "printers", ["sensor.a"], AsyncMock(return_value=False), AsyncMock()) is None
    broker.client.subscribe.assert_not_called()


def test_a_topic_is_dropped_when_nobody_reads_it(broker):
    broker.watch_topics("printers", {"a", "b"})
    broker.watch_topics("locations", {"b"})
    says(broker, "b", "1")
    broker.watch_topics("printers", set())
    assert [c.args[0] for c in broker.client.unsubscribe.call_args_list] == ["a"]
    assert broker.payload("b") == 1
    # A plug on the same topic keeps it, and goes without taking the sensor's away.
    broker.subscribe(7, power_topic="b")
    broker.unsubscribe(7)
    assert [c.args[0] for c in broker.client.unsubscribe.call_args_list] == ["a"]
    broker.client.subscribe.reset_mock()
    broker._resubscribe_all()
    assert [c.args[0] for c in broker.client.subscribe.call_args_list] == ["b"]


def test_the_network_speed_is_between_two_calls(monkeypatch):
    monkeypatch.setattr(system, "_net_last", None)
    counters = iter([(1000, 500), (3000, 700), (9999, 9999)])

    def fake(**_):
        received, sent = next(counters)
        return SimpleNamespace(bytes_recv=received, bytes_sent=sent)

    monkeypatch.setattr(system.psutil, "net_io_counters", fake)
    assert system.network_speed(10.0)["received_per_second"] is None
    speed = system.network_speed(12.0)
    assert (speed["received_per_second"], speed["sent_per_second"]) == (1000, 100)
    assert system.network_speed(12.1)["received_per_second"] is None


def test_the_processor_temperature(monkeypatch):
    def reads(found):
        monkeypatch.setattr(system.psutil, "sensors_temperatures", lambda: found, raising=False)
        return system.cpu_temperature()

    t = lambda c: SimpleNamespace(current=c)  # noqa: E731
    assert reads({"nvme": [t(70)], "coretemp": [t(41), t(48.26)], "acpitz": [t(99)]}) == 48.3
    assert reads({"nvme": [t(70)]}) is None and reads({}) is None
