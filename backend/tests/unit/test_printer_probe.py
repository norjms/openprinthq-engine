"""Tests for the Add printer connection check (OpenPrintHQ, 2026-11-30).

The case behind it: a Snapmaker U1 runs Klipper (Moonraker on 7125 and behind
nginx on 80) but was saved as a Snapmaker 2.0 on :8080, a closed port, and never
connected. The probe must say the chosen transport doesn't answer and suggest
Klipper on 7125.
"""

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from backend.app.services import printer_probe

U1_INFO = {"result": {"klippy_connected": True, "klippy_state": "ready", "moonraker_version": "v0.9"}}


def _port(request: httpx.Request) -> int:
    # httpx reports None for a scheme's default port.
    return request.url.port or 80


def _u1_handler(request: httpx.Request) -> httpx.Response:
    port = _port(request)
    path = request.url.path
    if port == 8080:
        raise httpx.ConnectError("refused", request=request)
    if path == "/server/info" and port in (7125, 80):
        return httpx.Response(200, json=U1_INFO)
    if path == "/api/version" and port == 80:
        # Moonraker's OctoPrint-compat answer must not read as OctoPrint.
        return httpx.Response(200, json={"server": "1.1.1", "api": "0.1", "text": "OctoPrint (Moonraker v0.9)"})
    return httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}})


def _refuse_all(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


async def _probe(handler, *args, tcp_open=False):
    real = httpx.AsyncClient

    def client(**kw):
        kw.pop("follow_redirects", None)
        return real(transport=httpx.MockTransport(handler), **kw)

    with (
        patch.object(printer_probe.httpx, "AsyncClient", side_effect=client),
        patch.object(printer_probe, "_tcp_open", AsyncMock(return_value=tcp_open)),
    ):
        return await printer_probe.probe_printer(*args)


@pytest.mark.asyncio
async def test_u1_saved_as_snapmaker_suggests_klipper_7125():
    r = await _probe(_u1_handler, "192.168.1.58", "snapmaker", 8080)
    assert r["ok"] is False
    assert r["suggestions"] == [{"connection_type": "klipper", "port": 7125, "label": "Klipper (Moonraker)"}]


@pytest.mark.asyncio
async def test_u1_as_klipper_is_ok():
    r = await _probe(_u1_handler, "192.168.1.58", "klipper", 7125)
    assert r["ok"] is True
    assert r["suggestions"] == []


@pytest.mark.asyncio
async def test_moonraker_behind_nginx_on_80_is_ok():
    r = await _probe(_u1_handler, "192.168.1.58", "klipper", 80)
    assert r["ok"] is True


@pytest.mark.asyncio
async def test_nothing_answers_gives_no_suggestions():
    r = await _probe(_refuse_all, "192.168.1.250", "klipper", 7125)
    assert r == {
        "ok": False,
        "key_ok": None,
        "connection_type": "klipper",
        "port": 7125,
        "label": "Klipper (Moonraker)",
        "suggestions": [],
    }


@pytest.mark.asyncio
async def test_snapmaker_2_api_is_recognised():
    def handler(request):
        if _port(request) == 8080 and request.url.path == "/api/v1/status":
            return httpx.Response(401, json={"msg": "Unauthorized"})
        raise httpx.ConnectError("refused", request=request)

    r = await _probe(handler, "192.168.1.70", "snapmaker", 8080)
    assert r["ok"] is True


@pytest.mark.asyncio
async def test_prusalink_digest_and_octoprint_403_are_told_apart():
    def prusa(request):
        if _port(request) == 80 and request.url.path == "/api/version":
            return httpx.Response(401, headers={"WWW-Authenticate": 'Digest realm="Printer API"'}, text="")
        raise httpx.ConnectError("refused", request=request)

    r = await _probe(prusa, "192.168.1.37", "octoprint", 80)
    assert r["ok"] is False
    assert [s["connection_type"] for s in r["suggestions"]] == ["prusalink"]


@pytest.mark.asyncio
async def test_tcp_transports_use_a_port_check():
    r = await _probe(_refuse_all, "192.168.1.80", "flashforge", 8899, tcp_open=True)
    assert r["ok"] is True


@pytest.mark.asyncio
async def test_unknown_transport_is_not_probed():
    r = await _probe(_u1_handler, "192.168.1.58", "bambu", None)
    assert r["ok"] is False and r["suggestions"] == []


async def test_other_programs_on_a_printer_s_port_are_no_printers():
    """Found on a real network: a web app and a sync tool on 8080, and a Mac's AirPlay on 5000."""

    def web_page(request):
        return httpx.Response(200, text="<!doctype html>")

    def other_status(request):
        return httpx.Response(200, json={"syncRunning": False, "origin": {"status": "ok"}})

    def airplay(request):
        return httpx.Response(403, headers={"Server": "AirTunes/1005.13.5"})

    for handler, kind, port in (
        (web_page, "snapmaker", 8080),
        (other_status, "snapmaker", 8080),
        (airplay, "octoprint", 5000),
    ):
        r = await _probe(handler, "192.0.2.9", kind, port)
        assert r["ok"] is False
        assert {"connection_type": kind, "port": port} not in [
            {k: s[k] for k in ("connection_type", "port")} for s in r["suggestions"]
        ]


# -- the key or password (OPHQ-339): a wrong one was saved without a word --------------------------------------------


def _asks_for(key: str, path: str, refused: int = 401):
    def handler(request):
        let_in = request.headers.get("x-api-key") == key
        if request.url.path == "/api/version" and not let_in:
            return httpx.Response(refused, headers={"WWW-Authenticate": 'Digest realm="Printer API"'}, text="")
        if request.url.path == path:
            if not let_in:
                return httpx.Response(refused, json={"error": {"code": refused, "message": "Unauthorized"}})
            return httpx.Response(200, json={"text": "OctoPrint 1.10", "result": {"klippy_state": "ready"}})
        return httpx.Response(404, json={})

    return handler


@pytest.mark.parametrize(
    ("kind", "path", "refused"),
    [("prusalink", "/api/v1/status", 401), ("octoprint", "/api/version", 403), ("klipper", "/server/info", 401)],
)
async def test_a_wrong_or_missing_key_is_said_and_the_right_one_too(kind, path, refused):
    handler = _asks_for("right", path, refused)
    for key, ok in (("right", True), (" right ", True), ("wrong", False), ("", False), (None, False)):
        r = await _probe(handler, "192.0.2.9", kind, 80, key)
        assert (r["ok"], r["key_ok"]) == (True, ok), (kind, key)


async def test_a_printer_that_asks_for_no_key_is_fine_without_one():
    assert (await _probe(_u1_handler, "192.0.2.9", "klipper", 7125))["key_ok"] is True


async def test_a_duet_s_password_is_tried_and_the_session_closed():
    asked = []

    def handler(request):
        asked.append(request.url.path)
        if request.url.path == "/rr_status":  # with a password it says nothing before the sign-in
            return httpx.Response(401)
        if request.url.path == "/rr_connect":
            return httpx.Response(200, json={"err": 0 if request.url.params["password"] == "p@ss&1" else 1})
        return httpx.Response(200, json={"err": 0})

    assert (await _probe(handler, "192.0.2.9", "duet", 80, "p@ss&1"))["key_ok"] is True
    assert asked[-1] == "/rr_disconnect"
    assert (await _probe(handler, "192.0.2.9", "duet", 80, "nope"))["key_ok"] is False


async def test_a_printer_without_a_key_to_try_says_nothing_about_it():
    r = await _probe(_refuse_all, "192.0.2.9", "flashforge", 8899, "x", tcp_open=True)
    assert r["ok"] is True and r["key_ok"] is None
