"""Klipper printers that keep their own camera still (camera/monitor.jpg)."""

import httpx
import pytest

from backend.app.services.klipper import moonraker_files


def _patch_client(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(moonraker_files.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_monitor_snapshot_found(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"\xff\xd8jpeg")

    _patch_client(monkeypatch, handler)
    url = await moonraker_files.get_monitor_snapshot_url("192.168.1.58", 7125)
    assert url == "http://192.168.1.58:7125/server/files/camera/monitor.jpg"
    assert "x-api-key" not in seen[0].headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404, json={"error": "not found"}),
        httpx.Response(200, headers={"content-type": "application/json"}, json={}),
    ],
)
async def test_monitor_snapshot_absent(monkeypatch, response):
    _patch_client(monkeypatch, lambda request: response)
    assert await moonraker_files.get_monitor_snapshot_url("192.168.1.58", 7125) is None


@pytest.mark.asyncio
async def test_monitor_snapshot_unreachable(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    _patch_client(monkeypatch, handler)
    assert await moonraker_files.get_monitor_snapshot_url("192.168.1.58", 7125) is None
