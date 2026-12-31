"""Pause, resume and stop: what the printer answered (OPHQ-349)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException

from backend.app.services import print_control
from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.bambu_signed_control import SignedResult
from backend.app.services.client_answers import tells_a_refusal
from backend.app.services.duet.duet_client import DuetClient
from backend.app.services.flashforge.flashforge_client import FlashForgeClient
from backend.app.services.klipper.controls import discover
from backend.app.services.klipper.moonraker_client import MoonrakerClient
from backend.app.services.octoprint.octoprint_client import OctoPrintClient, PrusaLinkClient
from backend.app.services.snapmaker.snapmaker_client import SnapmakerClient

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


# ---- every other command (OPHQ-340 to 342)
@tells_a_refusal
async def _press(client, method, *args):
    assert getattr(client, method)(*args)
    return "done"


async def _why(client, method, *args):
    """What a button says when the printer does not do it; None when it does."""
    try:
        assert await _press(client, method, *args) == "done"
    except HTTPException as e:
        assert e.status_code == 409
        return e.detail.removeprefix("The printer did not do it: ")
    return None


def _bambu(answer):
    """A Bambu printer that answers each command with what ``answer`` gives for it."""
    client = BambuMQTTClient(ip_address="10.0.0.9", serial_number="00M1", access_code="1")
    client.state.connected = True
    asked = []

    def publish(topic, text, qos=0):
        for part, body in json.loads(text).items():
            asked.append(body)
            if (said := answer(body)) is not None:
                client._process_message(
                    {part: {"command": body["command"], "sequence_id": body.get("sequence_id"), **said}}
                )

    client._client = SimpleNamespace(publish=publish)
    return client, asked


@pytest.mark.parametrize(
    ("said", "why"),
    [
        ({"result": "success", "reason": "success"}, None),
        ({"result": "SUCCESS", "reason": ""}, None),
        ({"result": "failed", "reason": "the chamber is too hot"}, "the chamber is too hot"),
        ({"result": "fail", "reason": ""}, "it gives no reason. It may be busy, or not able to do this now"),
        ({"result": "failed", "reason": "0x1A"}, "it gives no reason. It may be busy, or not able to do this now"),
        ({"result": "failed", "reason": "mqtt message verify failed", "err_code": 84033543}, "Developer Mode"),
    ],
)
@pytest.mark.parametrize(
    ("method", "args"),
    [("set_bed_temperature", (60,)), ("pause_print", ()), ("set_chamber_light", (True,)), ("select_extruder", (1,))],
)
async def test_a_bambu_printers_no_reaches_the_person(method, args, said, why):
    got = await _why(_bambu(lambda body: said)[0], method, *args)
    assert got == why or (why and why in got)


async def test_only_the_light_a_printer_has_counts():
    client, asked = _bambu(lambda b: {"result": "success" if b["led_node"] == "chamber_light" else "failed"})
    assert await _why(client, "set_chamber_light", True) is None
    assert len(asked) == 2


async def test_a_bambu_that_says_nothing_has_taken_it(monkeypatch):
    monkeypatch.setattr("backend.app.services.bambu_mqtt.ANSWER_SECONDS", 0.05)
    client, _ = _bambu(lambda body: None)
    client._expect = lambda body, patience=0.05: BambuMQTTClient._expect(client, body, patience)
    assert await _why(client, "set_bed_temperature", 60) is None
    # Somebody else's command, and one the printer answers "fail" to although it did it, are nobody's refusal.
    client._process_message({"print": {"command": "pause", "sequence_id": "20001", "result": "failed"}})
    client._expect({"command": "extrusion_cali_set", "sequence_id": "7"})
    assert ("extrusion_cali_set", "7") not in client._answers


@pytest.mark.parametrize(
    ("stage", "reason", "said"),
    [
        ("reply", "the plate is not clear", "the plate is not clear"),
        ("connect", None, "the signed command could not be delivered to it"),
    ],
)
async def test_a_signed_commands_no_comes_later(stage, reason, said):
    """Signing takes ten seconds or more: nobody waits for it, and the page reads the answer from the status."""
    client, _ = _bambu(lambda body: None)
    client.state.developer_mode = False

    def send(serial, ip, code, command, qos, on_result):
        body = command["print"]
        no = SignedResult(body["command"], body["sequence_id"], False, stage, None, reason)
        asyncio.get_running_loop().call_later(0.05, on_result, no)
        return True

    with patch("backend.app.services.bambu_mqtt.bambu_signed_control.send_signed", send):
        assert await _why(client, "pause_print") is None
        assert await client.control_refused() is None
        assert client.pause_print()  # and one of the engine's own, which nobody pressed
        assert client.state.late_refusal is None
        await asyncio.sleep(0.02)
        told = []
        client.on_state_change = lambda state: told.append(state.late_refusal["reason"])
        await asyncio.sleep(0.1)
    assert told == [said]


async def _web(client, method, answers, *args):
    """One command to a printer reached over HTTP. ``answers``: path -> (status, text), or a list of them in turn."""
    client._loop = asyncio.get_running_loop()
    seen = []

    def reply(request):
        seen.append(request.url.path + ("?" + request.url.params["gcode"] if "gcode" in request.url.params else ""))
        got = answers.get(request.url.path, (200, ""))
        status, text = got.pop(0) if isinstance(got, list) and got else (got or (200, ""))
        return httpx.Response(status, text=text)

    fake = lambda **kw: REAL(transport=httpx.MockTransport(reply), timeout=kw.get("timeout"))  # noqa: E731
    with patch(f"{type(client).__module__}.httpx.AsyncClient", fake):
        return await _why(client, method, *args), seen


async def test_a_duets_reply_is_read():
    duet = DuetClient(ip_address="10.0.0.9")
    duet._mode = "rrf"
    assert (await _web(duet, "send_gcode", {"/rr_reply": (200, "ok\n")}, "G28"))[0] is None
    no = {"/rr_reply": (200, "Error: G1: insufficient axes homed\n")}
    assert (await _web(duet, "send_gcode", no, "G1 X1"))[0] == "G1: insufficient axes homed"
    assert (await _web(duet, "pause_print", {"/rr_gcode": (401, "")}))[0] == "it does not accept the key saved for it"


async def test_a_printing_duet_is_paused_before_it_is_stopped():
    duet = DuetClient(ip_address="10.0.0.9")
    duet._mode = "rrf"
    first = (200, "Error: M0: Pause the print before attempting to cancel it")
    why, seen = await _web(duet, "stop_print", {"/rr_reply": [first, (200, ""), (200, "Cancelled")]})
    assert why is None
    assert [s for s in seen if "?" in s] == ["/rr_gcode?M0", "/rr_gcode?M25", "/rr_gcode?M0"]


async def test_the_others_say_no_too():
    snap = SnapmakerClient(ip_address="10.0.0.9", token="t")
    assert (await _web(snap, "set_bed_temp", {"/api/v1/set_temperature": (409, "")}, 60))[
        0
    ] == "it can't do that right now"
    octo = OctoPrintClient(ip_address="10.0.0.9", api_key="k")
    assert (await _web(octo, "send_gcode", {"/api/printer/command": (409, "")}, "G28"))[
        0
    ] == "it can't do that right now"
    flash = FlashForgeClient(ip_address="10.0.0.9")
    flash._loop = asyncio.get_running_loop()

    async def said(command):
        return "CMD M25 Received.\nError: no print\nok" if command == "M25" else "CMD M24 Received.\nok"

    flash._send_command = said
    assert await _why(flash, "pause_print") == "Error: no print"
    assert await _why(flash, "resume_print") is None


async def test_klipper_says_why_a_move_was_refused():
    client = MoonrakerClient(ip_address="10.0.0.9", serial_number="K")
    client._loop = asyncio.get_running_loop()

    class Socket:
        async def send(self, text):
            no = {"code": 400, "message": "{'error': 'WebRequestError', 'message': 'Must home axis first'}"}
            client._handle_message(json.dumps({"id": json.loads(text)["id"], "error": no}))

    client._ws = Socket()
    assert await _why(client, "send_gcode", "G1 X5") == "Must home axis first"


async def test_a_klipper_that_started_again_is_asked_for_its_status_again():
    client = MoonrakerClient(ip_address="10.0.0.9", serial_number="K")
    client._loop = asyncio.get_running_loop()
    sent = []

    class Socket:
        async def send(self, text):
            sent.append(json.loads(text)["method"])

    client._ws = Socket()

    async def nothing():
        pass

    client._resolve_chamber_object = nothing
    client._handle_message(json.dumps({"method": "notify_klippy_ready"}))
    await asyncio.sleep(0.05)
    assert "printer.objects.subscribe" in sent


async def test_the_token_allowed_on_a_snapmakers_screen_is_kept():
    kept, asked = [], []
    client = SnapmakerClient(ip_address="10.0.0.9", on_token=kept.append)
    allowed = {"yes": False}

    def reply(request):
        if request.url.path.endswith("/connect"):
            asked.append(request.content.decode())
            return httpx.Response(200, json={"token": "abc"})
        return httpx.Response(200, json={"status": "IDLE"}) if allowed["yes"] else httpx.Response(204)

    async with REAL(transport=httpx.MockTransport(reply)) as http:
        for _ in range(3):
            await client._ensure_token(http)
            with pytest.raises(httpx.HTTPError):
                await client._poll_once(http)
        assert asked == [""] and kept == []  # asked once on the screen, and nobody answered yet
        allowed["yes"] = True
        await client._poll_once(http)
        await client._poll_once(http)
        assert kept == ["abc"]
        # After a restart it opens with the token it has.
        again = SnapmakerClient(ip_address="10.0.0.9", token="abc", on_token=kept.append)
        await again._ensure_token(http)
        await again._poll_once(http)
    assert asked == ["", "token=abc"] and kept == ["abc"]


async def test_the_tool_a_klipper_tool_changer_has_active_is_known():
    client = MoonrakerClient(ip_address="10.0.0.9", serial_number="K")
    client.controls = discover(["extruder", "extruder1", "toolhead"], {}, {})
    assert "extruder" in client._subscribe_objects()["toolhead"]
    client._apply_and_signal({"toolhead": {"extruder": "extruder1"}})
    assert client.state.active_extruder == 1
    client._apply_and_signal({"toolhead": {"homed_axes": "xyz"}})  # only what changed is sent
    assert client.state.active_extruder == 1
