"""Sensors straight from an ESPHome device, against a stand-in that speaks ESPHome's own API."""

import asyncio
from types import SimpleNamespace

import pytest
from aioesphomeapi import api_pb2 as pb
from pydantic import ValidationError

from backend.app.api.routes.esphome_devices import ESPHomeDeviceCreate
from backend.app.schemas.printer_ha_sensor import PrinterHASensorCreate
from backend.app.services import sensor_source
from backend.app.services.esphome import ESPHomeService, esphome_service

KEY = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU="


def _varint(n: int) -> bytes:
    out = b""
    while n > 127:
        out, n = out + bytes([n & 127 | 128]), n >> 7
    return out + bytes([n])


class Device:
    """Answers the handful of messages a reader sends. Anything else is kept in ``asked``."""

    def __init__(self, first: bytes | None = None):
        self.first, self.asked, self.writers, self.off = first, [], [], False

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()
        self.drop()

    def drop(self):
        for w in self.writers:
            w.close()
        self.writers.clear()

    def send(self, kind: int, message) -> None:
        body = message.SerializeToString()
        for w in self.writers:
            w.write(b"\0" + _varint(len(body)) + _varint(kind) + body)

    async def _serve(self, reader, writer):
        async def number():
            n = shift = 0
            while True:
                b = (await reader.readexactly(1))[0]
                n, shift = n | (b & 127) << shift, shift + 7
                if b < 128:
                    return n

        if self.off:
            writer.close()
            return
        self.writers.append(writer)
        try:
            while True:
                await reader.readexactly(1)
                if self.first is not None:
                    writer.write(self.first)
                    await writer.drain()
                    return
                size, kind = await number(), await number()
                await reader.readexactly(size)
                if kind == 1:
                    self.send(2, pb.HelloResponse(api_version_major=1, api_version_minor=10, name="drybox"))
                elif kind == 3:
                    self.send(4, pb.AuthenticationResponse())
                elif kind == 5:
                    self.send(6, pb.DisconnectResponse())
                elif kind == 7:
                    self.send(8, pb.PingResponse())
                elif kind == 9:
                    self.send(10, pb.DeviceInfoResponse(name="drybox"))
                elif kind == 11:
                    self.send(
                        16,
                        pb.ListEntitiesSensorResponse(
                            object_id="humidity",
                            key=1,
                            name="Humidity",
                            unit_of_measurement="%",
                            accuracy_decimals=1,
                            device_class="humidity",
                        ),
                    )
                    self.send(
                        12, pb.ListEntitiesBinarySensorResponse(object_id="lid", key=2, name="Lid", device_class="door")
                    )
                    self.send(17, pb.ListEntitiesSwitchResponse(object_id="fan", key=3, name="Fan"))
                    self.send(19, pb.ListEntitiesDoneResponse())
                elif kind == 20:
                    self.send(25, pb.SensorStateResponse(key=1, state=17.26))
                    self.send(21, pb.BinarySensorStateResponse(key=2, state=True))
                else:
                    self.asked.append(kind)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass


def row(port, key=None, device_id=3):
    return SimpleNamespace(id=device_id, host="127.0.0.1", port=port, encryption_key=key)


async def until(check):
    for _ in range(300):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("it did not happen")


@pytest.fixture
async def service():
    s = ESPHomeService()
    yield s
    await s.stop()


async def test_a_devices_sensors_are_listed_and_read(service):
    async with Device() as device:
        await service.apply(row(device.port))
        assert await service.wait_for(3) is None
        await until(lambda: service.state("esphome:3#sensor.humidity"))
        assert service.entities(3) == [
            {
                "entity_id": "esphome:3#sensor.humidity",
                "state": "17.3",
                "name": "Humidity",
                "kind": "numeric",
                "device_class": "humidity",
                "unit": "%",
            },
            {
                "entity_id": "esphome:3#binary_sensor.lid",
                "state": "on",
                "name": "Lid",
                "kind": "binary",
                "device_class": "door",
                "unit": None,
            },
        ]
        device.send(21, pb.BinarySensorStateResponse(key=2, state=False))
        await until(lambda: service.state("esphome:3#binary_sensor.lid") == {"state": "off"})
        device.send(25, pb.SensorStateResponse(key=1, state=float("nan")))
        await until(lambda: service.state("esphome:3#sensor.humidity") is None)
        assert device.asked == []  # nothing but reading


async def test_a_device_that_goes_away_has_no_readings_and_comes_back(service):
    async with Device() as device:
        await service.apply(row(device.port))
        await service.wait_for(3)
        await until(lambda: service.state("esphome:3#sensor.humidity"))
        device.off = True
        device.drop()
        await until(lambda: service.state("esphome:3#sensor.humidity") is None and not service.status(3)[0])
        device.off = False
        await until(lambda: service.state("esphome:3#sensor.humidity"))
        await service.forget(3)
        assert service.state("esphome:3#sensor.humidity") is None and service.entities(3) == []


async def test_why_a_device_cant_be_read(service):
    async with Device(first=b"\1\0\1\0") as device:  # it talks encrypted
        await service.apply(row(device.port))
        assert "wants its encryption key" in await service.wait_for(3)
        assert service.status(3)[0] is False
    async with Device(first=b"\0\0\0") as device:  # it doesn't
        await service.apply(row(device.port, KEY))
        assert "doesn't use an encryption key" in await service.wait_for(3)
    await service.apply(row(1))
    assert "doesn't answer" in await service.wait_for(3)


async def test_a_sensor_reads_a_device_without_home_assistant_or_a_broker():
    async def nothing(*_):
        return False

    async with Device() as device:
        await esphome_service.apply(row(device.port, device_id=7))
        try:
            await esphome_service.wait_for(7)
            await until(lambda: esphome_service.state("esphome:7#sensor.humidity"))
            ids = ["esphome:7#sensor.humidity", "esphome:9#sensor.humidity"]
            assert await sensor_source.read_states(None, "printers", ids, nothing, nothing) == {
                "esphome:7#sensor.humidity": {"state": "17.3"},
                "esphome:9#sensor.humidity": None,
            }
        finally:
            await esphome_service.forget(7)


def test_what_a_sensor_and_a_device_may_be_called():
    base = {"printer_id": 1, "name": "Lid"}
    PrinterHASensorCreate(**base, entity_id="esphome:3#binary_sensor.lid", kind="binary", alert_state="on")
    for bad in ("esphome:3", "esphome:x#sensor.a", "esphome:3#switch.fan", "esphome:3#sensor.A b"):
        with pytest.raises(ValidationError):
            PrinterHASensorCreate(**base, entity_id=bad, kind="numeric")
    with pytest.raises(ValidationError):  # the device says what kind it is
        PrinterHASensorCreate(**base, entity_id="esphome:3#sensor.humidity", kind="binary")
    ESPHomeDeviceCreate(name="Dry box", host="drybox.local", encryption_key=KEY)
    for bad in ({"host": "http://drybox"}, {"host": "a/b"}, {"host": "drybox", "encryption_key": "short"}):
        with pytest.raises(ValidationError):
            ESPHomeDeviceCreate(name="Dry box", **bad)
