"""Pause, resume and stop: what the printer answered (OPHQ-349)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from backend.app.services import print_control
from backend.app.services.klipper.moonraker_client import MoonrakerClient
from backend.app.services.octoprint.octoprint_client import OctoPrintClient, PrusaLinkClient

REAL = httpx.AsyncClient


async def _ask(kind, action, answers):
    """One command to a printer that gives these answers, by method and path."""
    client = kind(ip_address="10.0.0.9", api_key="k", serial_number="S")
    client._loop = asyncio.get_running_loop()

    def reply(request):
        got = answers.get(f"{request.method} {request.url.path}")
        if got is None:
            raise httpx.ConnectError("no route")
        status, body = got if isinstance(got, tuple) else (got, None)
        return httpx.Response(status, json=body)

    def fake(**kw):
        kw.pop("verify", None)
        return REAL(transport=httpx.MockTransport(reply), **kw)

    with patch("backend.app.services.octoprint.octoprint_client.httpx.AsyncClient", fake):
        assert getattr(client, f"{action}_print")() is True
        return await client.control_refused(2)


JOB = {"GET /api/v1/job": (200, {"id": 7})}


@pytest.mark.parametrize(
    ("kind", "action", "answers", "said"),
    [
        (OctoPrintClient, "pause", {"POST /api/job": 204}, None),
        (OctoPrintClient, "pause", {"POST /api/job": 409}, "it can't do that right now"),
        (OctoPrintClient, "stop", {"POST /api/job": 409}, None),  # nothing prints: that is what was asked
        (OctoPrintClient, "stop", {"POST /api/job": 403}, "it does not accept the key saved for it"),
        (OctoPrintClient, "resume", {}, "it did not answer"),
        (PrusaLinkClient, "pause", {**JOB, "PUT /api/v1/job/7/pause": 204}, None),
        (PrusaLinkClient, "resume", {**JOB, "PUT /api/v1/job/7/resume": 409}, "it can't do that right now"),
        (PrusaLinkClient, "stop", {**JOB, "DELETE /api/v1/job/7": 204}, None),
        (PrusaLinkClient, "stop", {**JOB, "DELETE /api/v1/job/7": 500}, "it answered with error 500"),
        (PrusaLinkClient, "stop", {"GET /api/v1/job": 204}, None),
        (PrusaLinkClient, "pause", {"GET /api/v1/job": 204}, "it can't do that right now"),
        (PrusaLinkClient, "stop", {}, "it did not answer"),
    ],
)
async def test_what_the_printer_answers(kind, action, answers, said):
    assert await _ask(kind, action, answers) == said


async def test_klipper_says_why_it_did_not_pause():
    client = MoonrakerClient(ip_address="10.0.0.9", serial_number="K")
    client._loop = asyncio.get_running_loop()
    sent = []

    class Socket:
        async def send(self, text):
            sent.append(json.loads(text))

    client._ws = Socket()
    assert client.pause_print()
    await asyncio.sleep(0.05)
    assert sent[0]["method"] == "printer.print.pause"
    client._handle_message(
        json.dumps({"id": sent[0]["id"], "error": {"code": 400, "message": "Klippy Host not connected"}})
    )
    assert await client.control_refused(1) == "Klippy Host not connected"
    # The next one is its own question.
    assert client.stop_print()
    await asyncio.sleep(0.05)
    client._handle_message(json.dumps({"id": sent[1]["id"], "result": "ok"}))
    assert await client.control_refused(1) is None


async def test_a_printer_that_answers_nothing_is_no_refusal():
    with patch.object(print_control.printer_manager, "get_client", return_value=SimpleNamespace()):
        assert await print_control.printer_refused(1) is None
