"""The scan for printers that are neither Bambu Lab's nor Klipper's (OpenPrintHQ, 2026-12-28)."""

from unittest.mock import patch

import httpx

from backend.app.services import network_scan, printer_probe

OPEN = {
    "192.0.2.10": {80},  # PrusaLink
    "192.0.2.11": {5000},  # OctoPrint on its own port
    "192.0.2.12": {8899},  # FlashForge
    "192.0.2.13": {80},  # a router
    "192.0.2.14": {80},  # Klipper: the other scan's
}


def _handler(request: httpx.Request) -> httpx.Response:
    host, path = request.url.host, request.url.path
    if host == "192.0.2.10" and path == "/api/version":
        return httpx.Response(401, headers={"www-authenticate": 'Digest realm="Printer API"'})
    if host == "192.0.2.11" and path == "/api/version":
        return httpx.Response(200, json={"server": "1.10", "text": "OctoPrint 1.10"})
    if host == "192.0.2.14" and path == "/api/version":
        return httpx.Response(200, json={"text": "OctoPrint (Moonraker v0.9)"})
    return httpx.Response(404, text="<html>")


async def test_each_kind_is_found_with_how_to_connect():
    scanner = network_scan.OtherPrinterScanner()
    real = httpx.AsyncClient

    async def _check_port(ip, port, _timeout):
        return port in OPEN.get(ip, set())

    with (
        patch.object(scanner, "_check_port", _check_port),
        patch.object(
            printer_probe.httpx,
            "AsyncClient",
            side_effect=lambda **kw: real(transport=httpx.MockTransport(_handler), **kw),
        ),
    ):
        found = await scanner.scan_subnet("192.0.2.0/27", 0.2)

    assert {p.ip_address: scanner.kinds[p.ip_address] for p in found} == {
        "192.0.2.10": ("prusalink", 80),
        "192.0.2.11": ("octoprint", 5000),
        "192.0.2.12": ("flashforge", 8899),
    }
    assert scanner.is_running is False and scanner.progress == (30, 30)
    assert all(p.serial and p.name for p in found)
