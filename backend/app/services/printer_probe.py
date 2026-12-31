"""Check that a non-Bambu printer answers the way Add printer is about to connect to it.

Added by OpenPrintHQ (2026-11-30), AGPL-3.0.

Bambu adds get an MQTT pre-flight in ``create_printer``; every other transport was
saved without any check. A printer saved on the wrong transport or port then sat
"offline" for good: a Snapmaker U1 (Klipper, Moonraker on 7125/80) was saved as a
Snapmaker 2.0 (HTTP API on :8080) and the engine polled a closed port every 5 s.

``probe_printer`` answers two questions without saving anything:

* does the chosen transport answer on the chosen port, and
* if not, which transports do answer on that address (``suggestions``), so the
  add page can offer the right one instead of guessing.

Every check is a short read-only request (or a bare TCP connect for the
line-protocol transports). Nothing is sent that changes the printer.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

# Per-request budget. The whole probe runs its checks concurrently, so a dead
# address costs about this long, not this times the number of checks.
PROBE_TIMEOUT_SECONDS = 2.5

# The transports Add printer offers for non-Bambu printers, with the port each
# listens on by default (mirrors the farm's VENDOR_PORT).
DEFAULT_PORT = {
    "klipper": 7125,
    "octoprint": 80,
    "prusalink": 80,
    "duet": 80,
    "flashforge": 8899,
    "mks": 8080,
    "snapmaker": 8080,
}

LABELS = {
    "klipper": "Klipper (Moonraker)",
    "octoprint": "OctoPrint",
    "prusalink": "PrusaLink",
    "duet": "Duet / RepRap",
    "flashforge": "FlashForge",
    "mks": "MKS WiFi",
    "snapmaker": "Snapmaker 2.0 / Artisan / J1",
}

# Where to look for the right transport when the chosen one doesn't answer.
# Moonraker is commonly behind nginx on 80 as well as on 7125.
CANDIDATES: tuple[tuple[str, int], ...] = (
    ("klipper", 7125),
    ("klipper", 80),
    ("prusalink", 80),
    ("octoprint", 80),
    ("duet", 80),
    ("snapmaker", 8080),
    ("flashforge", 8899),
)


@dataclass(frozen=True)
class _Http:
    status: int
    body: object  # parsed JSON, or the text if it isn't JSON
    headers: httpx.Headers


async def _get(
    client: httpx.AsyncClient, ip: str, port: int, path: str, headers: dict[str, str] | None = None
) -> _Http | None:
    try:
        r = await client.get(f"http://{ip}:{port}{path}", headers=headers)
    except (httpx.HTTPError, OSError):
        return None
    try:
        body: object = r.json()
    except ValueError:
        body = r.text[:500]
    return _Http(r.status_code, body, r.headers)


async def _tcp_open(ip: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), PROBE_TIMEOUT_SECONDS)
    except (OSError, TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


def _is_moonraker(resp: _Http | None) -> bool:
    if resp is None:
        return False
    body = resp.body
    if resp.status == 200 and isinstance(body, dict) and isinstance(body.get("result"), dict):
        return "klippy_state" in body["result"] or "moonraker_version" in body["result"]
    # Moonraker with an API key / trusted-clients rule answers 401 in its own JSON shape.
    return resp.status in (401, 403) and isinstance(body, dict) and isinstance(body.get("error"), dict)


def _version_text(resp: _Http | None) -> str:
    if resp is None or not isinstance(resp.body, dict):
        return ""
    return " ".join(str(resp.body.get(k, "")) for k in ("text", "server", "name", "hostname"))


async def _check(client: httpx.AsyncClient, ip: str, transport: str, port: int) -> bool:
    """True when ``transport`` answers on ``ip:port``."""
    if transport == "klipper":
        return _is_moonraker(await _get(client, ip, port, "/server/info"))
    if transport in ("octoprint", "prusalink"):
        resp = await _get(client, ip, port, "/api/version")
        if resp is None:
            return False
        text = _version_text(resp).lower()
        if "moonraker" in text:
            # Moonraker's OctoPrint-compat endpoint; that printer is a Klipper one.
            return False
        if transport == "prusalink":
            if "prusalink" in text or "prusa" in text:
                return True
            # PrusaLink asks for HTTP Digest auth before it says anything.
            return resp.status == 401 and "digest" in resp.headers.get("www-authenticate", "").lower()
        if "octoprint" in text:
            return True
        # OctoPrint answers 403 with no key; PrusaLink never does. So does a Mac's AirPlay on port 5000.
        return resp.status == 403 and "airtunes" not in resp.headers.get("server", "").lower()
    if transport == "duet":
        resp = await _get(client, ip, port, "/rr_status?type=1")
        if resp is not None and resp.status == 200 and isinstance(resp.body, dict) and "status" in resp.body:
            return True
        if resp is not None and resp.status == 401:  # it has a password: only its sign-in answers
            resp = await _get(client, ip, port, "/rr_connect?password=reprap")
            if resp is not None and isinstance(resp.body, dict) and "err" in resp.body:
                return True
        resp = await _get(client, ip, port, "/machine/status")
        return resp is not None and resp.status == 200 and isinstance(resp.body, dict) and "state" in resp.body
    if transport == "snapmaker":
        # Snapmaker's own LAN API: /api/v1/status answers (401 without a token).
        # Moonraker doesn't serve /api/v1, so a 404 here is not a Snapmaker 2.0.
        # Many other programs answer on 8080, with a page or a status of their own; a Snapmaker's says "IDLE" or the like.
        resp = await _get(client, ip, port, "/api/v1/status")
        if resp is None:
            return False
        if resp.status == 200:
            return isinstance(resp.body, dict) and isinstance(resp.body.get("status"), str)
        return resp.status in (401, 403)
    if transport in ("flashforge", "mks"):
        return await _tcp_open(ip, port)
    return False


async def _key_ok(client: httpx.AsyncClient, ip: str, transport: str, port: int, key: str) -> bool | None:
    """Whether the printer lets us in with this key or password ("" = none was given).

    False when it turns it away, None where nobody can say: the printer didn't answer, or has no key to try.
    """
    if transport == "duet":
        # A session, as its own web page opens one; closed again, a board has only a few.
        resp = await _get(client, ip, port, f"/rr_connect?password={quote(key or 'reprap', safe='')}")
        if resp is not None and resp.status == 200 and isinstance(resp.body, dict) and "err" in resp.body:
            if resp.body["err"] == 0:
                await _get(client, ip, port, "/rr_disconnect")
            return {0: True, 1: False}.get(resp.body["err"])
        resp = await _get(client, ip, port, f"/machine/connect?password={quote(key or 'reprap', safe='')}")
        if resp is None or resp.status not in (200, 401, 403):
            return None
        return resp.status == 200
    path = {"klipper": "/server/info", "octoprint": "/api/version", "prusalink": "/api/v1/status"}.get(transport)
    if path is None:
        return None
    resp = await _get(client, ip, port, path, {"X-Api-Key": key} if key else None)
    if resp is None:
        return None
    if resp.status in (401, 403):
        return False
    return True if resp.status == 200 else None


async def probe_printer(
    ip_address: str, connection_type: str, port: int | None = None, api_key: str | None = None
) -> dict:
    """Check ``connection_type`` on ``ip_address:port`` and suggest what does answer.

    Returns ``{"ok", "key_ok", "connection_type", "port", "label", "suggestions"}``. ``suggestions``
    is only filled when ``ok`` is False: each entry is a transport and port that
    answered, best first. An empty list means nothing answered at all (the
    printer is off, or the address is wrong).
    """
    ip = (ip_address or "").strip()
    port = int(port or DEFAULT_PORT.get(connection_type, 80))
    result = {
        "ok": False,
        "key_ok": None,
        "connection_type": connection_type,
        "port": port,
        "label": LABELS.get(connection_type, connection_type),
        "suggestions": [],
    }
    if not ip or connection_type not in DEFAULT_PORT:
        return result

    timeout = httpx.Timeout(PROBE_TIMEOUT_SECONDS)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        candidates = [(connection_type, port)] + [c for c in CANDIDATES if c != (connection_type, port)]
        answers = await asyncio.gather(*(_check(client, ip, t, p) for t, p in candidates))
        found = [c for c, ok in zip(candidates, answers, strict=True) if ok]
        if (connection_type, port) in found:
            result["ok"] = True
            result["key_ok"] = await _key_ok(client, ip, connection_type, port, (api_key or "").strip())
            return result

    seen_klipper = False
    for transport, p in found:
        # One Klipper suggestion is enough; prefer 7125 (listed first).
        if transport == "klipper":
            if seen_klipper:
                continue
            seen_klipper = True
        result["suggestions"].append({"connection_type": transport, "port": p, "label": LABELS[transport]})
    logger.info(
        "Add printer probe: %s on %s:%s did not answer; answering: %s",
        connection_type,
        ip,
        port,
        ", ".join(f"{s['connection_type']}:{s['port']}" for s in result["suggestions"]) or "nothing",
    )
    return result
