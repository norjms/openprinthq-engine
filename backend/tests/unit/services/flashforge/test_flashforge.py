"""Tests for FlashForge status parsing + client."""

import asyncio

import pytest

from backend.app.services.bambu_mqtt import PrinterState
from backend.app.services.flashforge import flashforge_client
from backend.app.services.flashforge.flashforge_client import FlashForgeClient
from backend.app.services.flashforge.status_map import (
    apply_machine_status,
    apply_progress,
    apply_temps,
    map_ff_state,
)
from backend.app.services.printer_client import PrinterClient


def test_state_vocabulary():
    assert map_ff_state("BUILDING_FROM_SD") == "RUNNING"
    assert map_ff_state("READY") == "IDLE"
    assert map_ff_state("PAUSED") == "PAUSE"
    assert map_ff_state("ERROR") == "FAILED"
    assert map_ff_state(None) == "unknown"


def test_apply_temps():
    state = PrinterState()
    apply_temps(state, "CMD M105 Received.\nT0:205 /210 B:59.5/60\nok")
    assert state.temperatures["nozzle"] == 205.0
    assert state.temperatures["nozzle_target"] == 210.0
    assert state.temperatures["bed"] == 59.5
    assert state.temperatures["bed_target"] == 60.0


def test_apply_progress():
    state = PrinterState()
    apply_progress(state, "CMD M27 Received.\nSD printing byte 2500/10000\nok")
    assert state.progress == 25.0


def test_apply_machine_status():
    state = PrinterState()
    mapped = apply_machine_status(
        state,
        "CMD M119 Received.\nEndstop: X-max:0 Y-max:0 Z-max:0\nMachineStatus: BUILDING_FROM_SD\n"
        "CurrentFile: cube.gcode\nok",
    )
    assert mapped == "RUNNING"
    assert state.gcode_file == "cube.gcode"
    assert state.current_print == "cube.gcode"


def test_satisfies_protocol():
    assert isinstance(FlashForgeClient("10.0.0.8"), PrinterClient)


def test_control_returns_false_without_loop():
    c = FlashForgeClient("10.0.0.8")
    assert c.pause_print() is False
    assert c.start_print("x.gcode") is False
    assert c.set_bed_temp(60) is False


class _Printer:
    """A FlashForge on this machine's own network. ``quiet`` never answers M115."""

    def __init__(self, quiet):
        self.quiet, self.heard = quiet, []

    async def __call__(self, reader, writer):
        while line := await reader.readline():
            command = line.decode().strip().lstrip("~")
            self.heard.append(command)
            if command == "M115":
                if self.quiet:
                    continue
                writer.write(b"CMD M115 Received.\r\nMachine Type: Flashforge Adventurer 5M Pro\r\n")
                writer.write(b"Machine Name: Printer 1\r\nFirmware: v2.7.6\r\n")
            elif command == "M119":
                writer.write(b"MachineStatus: READY\r\n")
            writer.write(b"ok\r\n")
            await writer.drain()
        writer.close()


@pytest.mark.parametrize("quiet", [False, True])
async def test_the_version_is_read_once_and_never_in_the_way(quiet, monkeypatch):
    monkeypatch.setattr(flashforge_client, "_COMMAND_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(flashforge_client, "_RECONNECT_BACKOFF_SECONDS", (0.05,))
    printer = _Printer(quiet)
    server = await asyncio.start_server(printer, "127.0.0.1", 0)
    client = FlashForgeClient("127.0.0.1", port=server.sockets[0].getsockname()[1])
    client.connect(asyncio.get_running_loop())
    try:
        for _ in range(60):
            if client.state.connected and client.state.state == "IDLE":
                break
            await asyncio.sleep(0.05)
        assert client.state.connected and client.state.state == "IDLE"
        assert printer.heard.count("M115") == 1
        assert client.state.firmware_version == (None if quiet else "2.7.6")
        assert client.machine_type == (None if quiet else "Flashforge Adventurer 5M Pro")
    finally:
        client.disconnect()
        server.close()
