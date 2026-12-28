"""Closing the finished print on a Prusa printer's screen clears its plate (OPHQ-131). Nothing reaches a printer."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from backend.app.services import plate_ready
from backend.app.services.octoprint.octoprint_client import PrusaLinkClient


async def _polls(*states: str | None) -> int:
    """How often the plate was called ready after these polls. None: the printer didn't answer that time."""
    todo = list(states)
    calls: list[int] = []

    def handler(req: httpx.Request):
        if req.url.path == "/api/version":
            return httpx.Response(404)
        state = todo.pop(0)
        if state is None:
            raise httpx.ConnectError("away")
        return httpx.Response(200, json={"printer": {"state": state, "temp_nozzle": 25, "temp_bed": 25}})

    printer = PrusaLinkClient("192.0.2.7", api_key="k", serial_number="S")
    printer.on_plate_ready = lambda: calls.append(1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        while todo:
            try:
                await printer._poll_once(client)
                printer.state.connected = True
            except httpx.ConnectError:
                printer.state.connected = False
    return len(calls)


async def test_leaving_the_finished_screen_counts_once():
    assert await _polls("PRINTING", "FINISHED", "FINISHED", "IDLE", "IDLE") == 1
    assert await _polls("PRINTING", "STOPPED", "IDLE") == 1


async def test_everything_else_does_not():
    assert await _polls("IDLE", "IDLE") == 0
    assert await _polls("FINISHED", "PRINTING", "FINISHED") == 0
    # Switched off and on again: idle by itself, nobody looked at the plate.
    assert await _polls("FINISHED", None, "IDLE") == 0


@pytest.mark.parametrize(("wanted", "waiting", "cleared"), [("true", True, 1), ("false", True, 0), ("true", False, 0)])
async def test_only_when_chosen_and_waiting(db_session, printer_factory, wanted, waiting, cleared):
    from backend.app.api.routes.settings import set_setting

    printer = await printer_factory(connection_type="prusalink")
    await set_setting(db_session, "prusa_screen_clears_plate", wanted)
    await db_session.commit()

    class Session:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *_):
            return None

    with (
        patch("backend.app.core.database.async_session", Session),
        patch.object(plate_ready.printer_manager, "is_awaiting_plate_clear", return_value=waiting),
        patch.object(plate_ready, "acknowledge", new=AsyncMock()) as done,
    ):
        assert await plate_ready.from_screen(printer.id) is bool(cleared)
    assert done.await_count == cleared
