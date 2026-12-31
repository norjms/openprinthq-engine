"""A Prusa that says BUSY goes on printing (OPHQ-349)."""

import httpx
import pytest

from backend.app.services.octoprint.octoprint_client import PrusaLinkClient


async def _polls(*states):
    """The events a client reports while the printer answers these states one after the other."""
    events = []
    client = PrusaLinkClient(
        "192.0.2.5",
        on_print_start=lambda d: events.append("start"),
        on_print_complete=lambda d: events.append(d["status"]),
    )
    client.state.connected = True
    for state in states:
        name, progress = state if isinstance(state, tuple) else (state, 50)

        def answer(_req, name=name, progress=progress):
            job = {"id": 1, "progress": progress, "file": {"display_name": "part.bgcode"}}
            return httpx.Response(200, json={"printer": {"state": name}, "job": job if name != "IDLE" else {}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            await client._poll_once(http)
    return events, client.state.state


@pytest.mark.parametrize(
    ("states", "events", "ends_as"),
    [
        (("IDLE", "PRINTING", "BUSY", "FINISHED"), ["start", "completed"], "IDLE"),
        (("IDLE", "PRINTING", "BUSY", "PRINTING", "FINISHED"), ["start", "completed"], "IDLE"),
        (("IDLE", "PRINTING", "BUSY", "STOPPED"), ["start", "cancelled"], "IDLE"),
        (("IDLE", "PRINTING", ("BUSY", 100), "IDLE"), ["start", "completed"], "IDLE"),
        (("PRINTING", "PAUSED", "BUSY"), ["start"], "PAUSE"),
        (("PRINTING", "BUSY"), ["start"], "RUNNING"),
        (("IDLE", "BUSY", "IDLE"), [], "IDLE"),  # homing is no print
        (("BUSY",), [], "unknown"),
    ],
)
async def test_busy(states, events, ends_as):
    assert await _polls(*states) == (events, ends_as)
