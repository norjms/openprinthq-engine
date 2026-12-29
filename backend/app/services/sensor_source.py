"""Where a sensor on a printer or a place gets its state: Home Assistant, a topic on the MQTT broker, or an ESPHome
device.

A sensor's ``entity_id`` says which. ``sensor.shelf_humidity`` is an entity in Home Assistant. ``mqtt:TOPIC`` is the
payload of a topic, and ``mqtt:TOPIC#path.to.value`` one value in a JSON payload ("#" can't be in a topic that something
publishes to). ``esphome:3#sensor.humidity`` is a sensor on the ESPHome device with that number (services/esphome.py).
All give the same shape, so alerts, holding prints and notifications work alike.

The broker is the one under Settings that the MQTT relay and the MQTT smart plugs use, over the smart plugs' connection.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from backend.app.services import esphome

PREFIX = "mqtt:"
# One of the three forms above.
ENTITY_PATTERN = (
    r"^((binary_sensor|sensor)\.[a-z0-9_]+|mqtt:[^+#\x00]{1,200}(#[^#\x00]{1,100})?"
    r"|esphome:\d{1,9}#(binary_sensor|sensor)\.[a-z0-9_-]{1,120})$"
)

_ON = {"on", "true", "1", "yes", "open", "opened", "detected", "wet"}
_OFF = {"off", "false", "0", "no", "closed", "close", "clear", "dry"}


def is_mqtt(entity_id: str) -> bool:
    return entity_id.startswith(PREFIX)


def is_esphome(entity_id: str) -> bool:
    return entity_id.startswith(esphome.PREFIX)


def split(entity_id: str) -> tuple[str, str]:
    """The topic and the path in its payload ("" for the whole payload)."""
    topic, _, path = entity_id.removeprefix(PREFIX).partition("#")
    return topic, path


def check_kind(entity_id: str, kind: str) -> None:
    """Home Assistant's and ESPHome's domains say what kind a sensor is; a topic can be either."""
    if is_mqtt(entity_id):
        return
    domain = entity_id.rpartition("#")[2].split(".")[0]
    expected = "binary" if domain == "binary_sensor" else "numeric"
    if kind != expected:
        raise ValueError(f"kind must be '{expected}' for a {domain} entity")


def value_at(payload: Any, path: str) -> Any:
    """A value in a payload: ``a.b`` goes down, a number picks from a list. None when it isn't there."""
    for part in path.split(".") if path else []:
        if isinstance(payload, dict) and part in payload:
            payload = payload[part]
        elif isinstance(payload, list) and part.isdigit() and int(part) < len(payload):
            payload = payload[int(part)]
        else:
            return None
    return payload


def as_state(value: Any) -> str | None:
    """A payload's value the way Home Assistant writes one: on and off for the words that mean it, else the text."""
    if value is None or isinstance(value, (dict, list)):
        return None
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value).strip() or None


def as_binary(state: str) -> str:
    """On and off for the words devices use for them, in lower case like Home Assistant's own."""
    word = state.lower()
    return "on" if word in _ON else "off" if word in _OFF else word


def fields(payload: Any, path: str = "") -> list[dict[str, str]]:
    """Every value in a payload with its path, for choosing one."""
    if isinstance(payload, (dict, list)):
        items = payload.items() if isinstance(payload, dict) else enumerate(payload)
        out: list[dict[str, str]] = []
        for key, value in items:
            if "." not in str(key) and "#" not in str(key):
                out += fields(value, f"{path}.{key}" if path else str(key))
        return out[:100]
    state = as_state(payload)
    return [] if state is None else [{"path": path, "value": state[:100]}]


def _mqtt_state(entity_id: str) -> dict | None:
    from backend.app.services.mqtt_relay import mqtt_relay

    topic, path = split(entity_id)
    state = as_state(value_at(mqtt_relay.smart_plug_service.payload(topic), path))
    return None if state is None else {"state": state}


async def read_states(
    db: Any,
    owner: str,
    entity_ids: Iterable[str],
    configure: Callable[[Any], Awaitable[bool]],
    fetch: Callable[[list[str]], Awaitable[dict[str, dict | None]]],
    *,
    wait: bool = False,
) -> dict[str, dict | None] | None:
    """The states by entity id. ``None``: there is nothing to ask, because only Home Assistant's are wanted and it
    isn't set up. ``owner`` is whose topics these are: they are the only ones it keeps. With ``wait`` they are added
    to its topics, and a first message gets a second to arrive."""
    from backend.app.services.mqtt_relay import mqtt_relay

    ids = sorted(set(entity_ids))
    ours = [i for i in ids if is_mqtt(i)]
    broker = mqtt_relay.smart_plug_service
    topics = {split(i)[0] for i in ours}
    broker.watch_topics(owner, topics, keep=wait)
    if wait and topics:
        for _ in range(10):
            if all(broker.payload(t) is not None for t in topics):
                break
            await asyncio.sleep(0.1)
    states: dict[str, dict | None] = {i: _mqtt_state(i) for i in ours}
    devices = [i for i in ids if is_esphome(i)]
    states.update({i: esphome.esphome_service.state(i) for i in devices})
    theirs = [i for i in ids if not is_mqtt(i) and not is_esphome(i)]
    if theirs:
        if await configure(db):
            states.update(await fetch(theirs))
        elif not ours and not devices:
            return None
    return states
