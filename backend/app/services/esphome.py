"""Sensors straight from ESPHome devices, over ESPHome's own API and without Home Assistant.

Each device in ``esphome_devices`` keeps one connection: the device sends its values when they change, and the readings
here are the last ones it sent. The connection comes back by itself. A device that is away has no readings, so its
sensors give no opinion, as with Home Assistant and the broker (services/sensor_source.py).

This only reads: no command is ever sent to a device. The library (aioesphomeapi, MIT) is imported when the first
device is set up, so a farm without one never loads it.
"""

import asyncio
import base64
import binascii
import logging
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

PREFIX = "esphome:"
# A device's name in ESPHome or an address: no scheme, no path, nothing that isn't in one.
HOST_PATTERN = r"^[A-Za-z0-9]([A-Za-z0-9._:-]{0,251}[A-Za-z0-9])?$"
_ID = re.compile(r"^esphome:(\d{1,9})#((?:binary_sensor|sensor)\.[a-z0-9_-]{1,120})$")
# How long someone who adds a device waits for it.
TRY_FOR = 10.0


def split(entity_id: str) -> tuple[int, str]:
    """The device's number and the sensor on it (``sensor.humidity``)."""
    m = _ID.match(entity_id)
    if m is None:
        raise ValueError("not a sensor on an ESPHome device")
    return int(m[1]), m[2]


def valid_key(key: str) -> bool:
    """An API encryption key is 32 bytes in base64, as ESPHome's configuration has it."""
    try:
        return len(base64.b64decode(key, validate=True)) == 32
    except (binascii.Error, ValueError):
        return False


def reason(error: Exception | None) -> str:
    """Why a device can't be read, for the person who set it up."""
    from aioesphomeapi import core as api

    if isinstance(error, api.RequiresEncryptionAPIError):
        return "The device wants its encryption key. It is in the device's ESPHome configuration, under api."
    if isinstance(error, api.EncryptionPlaintextAPIError):
        return "The device doesn't use an encryption key. Take the key out here, or add one to the device."
    if isinstance(error, api.InvalidEncryptionKeyAPIError):
        return "The encryption key isn't this device's. Copy it again from its ESPHome configuration, under api."
    if isinstance(error, api.InvalidAuthAPIError):
        return (
            "The device wants an API password. ESPHome no longer has those: give the device an encryption key instead."
        )
    if isinstance(error, api.ResolveAPIError):
        return "No device was found under that name. Try its IP address."
    return "The device doesn't answer. Check that it is on, its address, and that its configuration has api: in it."


@dataclass
class _Link:
    """One device's connection and what it said last."""

    settings: tuple[str, int, str | None]
    client: Any = None
    logic: Any = None
    connected: bool = False
    error: Exception | None = None
    # By "sensor.object_id": what the device says about it, and its state.
    about: dict[str, dict[str, Any]] = field(default_factory=dict)
    states: dict[str, str] = field(default_factory=dict)
    # The device names a value by a number and, from ESPHome 2025.7, the part of the device it is on.
    keys: dict[tuple[type, int, int], tuple[str, int]] = field(default_factory=dict)
    first: asyncio.Event = field(default_factory=asyncio.Event)


class ESPHomeService:
    def __init__(self) -> None:
        self._links: dict[int, _Link] = {}
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """Connects to every device there is. One that is off is tried again until it answers."""
        from sqlalchemy import select

        from backend.app.core.database import async_session
        from backend.app.models.esphome_device import ESPHomeDevice

        async with async_session() as db:
            devices = list((await db.execute(select(ESPHomeDevice))).scalars().all())
        for device in devices:
            await self.apply(device)

    async def stop(self) -> None:
        for device_id in list(self._links):
            await self.forget(device_id)

    async def apply(self, device: Any) -> None:
        """The device was added, or changed: connect to it as it is now."""
        from backend.app.core.encryption import mfa_decrypt

        try:
            key = mfa_decrypt(device.encryption_key) if device.encryption_key else None
        except Exception as e:  # noqa: BLE001 - another data directory's key: the device then says it wants its key
            logger.warning("The encryption key of ESPHome device %s can't be read: %s", device.id, type(e).__name__)
            key = None
        settings = (device.host, device.port, key)
        async with self._lock:
            old = self._links.get(device.id)
            if old is not None and old.settings == settings:
                return
            if old is not None:
                await self._close(self._links.pop(device.id))
            link = self._links[device.id] = _Link(settings)
            await self._open(link)

    async def forget(self, device_id: int) -> None:
        async with self._lock:
            link = self._links.pop(device_id, None)
            if link is not None:
                await self._close(link)

    async def _open(self, link: _Link) -> None:
        from aioesphomeapi.client import APIClient
        from aioesphomeapi.core import APIConnectionCancelledError, APIConnectionError
        from aioesphomeapi.reconnect_logic import ReconnectLogic

        host, port, key = link.settings
        link.client = APIClient(host, port, None, client_info="OpenPrintHQ", noise_psk=key, provide_time=False)

        async def on_connect() -> None:
            try:
                _, entities, _ = await link.client.device_info_and_list_entities()
            except APIConnectionError as e:
                link.error = e
                link.first.set()
                await link.client.disconnect()  # which has it tried again
                return
            self._learn(link, entities)
            link.connected, link.error = True, None
            link.client.subscribe_states(lambda state: self._hear(link, state))
            link.first.set()

        async def on_disconnect(expected: bool) -> None:
            link.connected = False
            link.states.clear()

        async def on_error(error: Exception) -> None:
            if not isinstance(error, APIConnectionCancelledError):
                link.connected, link.error = False, error
                link.first.set()

        link.logic = ReconnectLogic(
            client=link.client,
            on_connect=on_connect,
            on_disconnect=on_disconnect,
            on_connect_error=on_error,
            zeroconf_wake=False,
        )
        await link.logic.start()

    async def _close(self, link: _Link) -> None:
        link.connected = False
        link.states.clear()
        try:
            await link.logic.stop()
            await link.client.disconnect()
        except Exception as e:  # noqa: BLE001 - it is being let go of either way
            logger.debug("Closing an ESPHome connection: %s", e)

    @staticmethod
    def _learn(link: _Link, entities: Iterable[Any]) -> None:
        import aioesphomeapi as api

        link.about.clear()
        link.states.clear()
        link.keys.clear()
        for e in entities:
            if isinstance(e, api.SensorInfo):
                domain, kind, state = "sensor", "numeric", api.SensorState
            elif isinstance(e, api.BinarySensorInfo):
                domain, kind, state = "binary_sensor", "binary", api.BinarySensorState
            else:
                continue
            name = f"{domain}.{e.object_id}"
            if name in link.about or not _ID.match(f"{PREFIX}0#{name}"):
                continue
            link.about[name] = {
                "name": e.name or e.object_id.replace("_", " "),
                "kind": kind,
                "device_class": (e.device_class or "")[:32] or None,
                "unit": (getattr(e, "unit_of_measurement", "") or "")[:16] or None,
            }
            link.keys[(state, e.device_id, e.key)] = (name, getattr(e, "accuracy_decimals", 0))

    @staticmethod
    def _hear(link: _Link, state: Any) -> None:
        known = link.keys.get((type(state), getattr(state, "device_id", 0), state.key))
        if known is None:
            return
        name, decimals = known
        value = state.state
        if state.missing_state or (isinstance(value, float) and not math.isfinite(value)):
            link.states.pop(name, None)
        elif isinstance(value, bool):
            link.states[name] = "on" if value else "off"
        else:
            link.states[name] = f"{value:.{max(0, min(decimals, 6))}f}"

    async def wait_for(self, device_id: int, seconds: float = TRY_FOR) -> str | None:
        """Until the device answered or refused. None: it is connected. Else why not."""
        link = self._links.get(device_id)
        if link is None:
            return reason(None)
        try:
            await asyncio.wait_for(link.first.wait(), seconds)
        except TimeoutError:
            pass
        return self.status(device_id)[1]

    def status(self, device_id: int) -> tuple[bool, str | None]:
        """Is it connected, and if not why."""
        link = self._links.get(device_id)
        if link is not None and link.connected:
            return True, None
        if link is not None and not link.first.is_set():
            return False, "Connecting."
        return False, reason(link.error if link else None)

    def entities(self, device_id: int) -> list[dict[str, Any]]:
        """The device's sensors with what they read now."""
        link = self._links.get(device_id)
        if link is None:
            return []
        return [
            {"entity_id": f"{PREFIX}{device_id}#{name}", "state": link.states.get(name), **about}
            for name, about in sorted(link.about.items(), key=lambda x: x[1]["name"].lower())
        ]

    def state(self, entity_id: str) -> dict | None:
        """A reading in the shape of Home Assistant's, or None when there is none."""
        device_id, name = split(entity_id)
        link = self._links.get(device_id)
        value = link.states.get(name) if link is not None and link.connected else None
        return None if value is None else {"state": value}


esphome_service = ESPHomeService()
