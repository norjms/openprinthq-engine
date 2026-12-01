"""Snapmaker U1 camera still: camera.start_monitor wake before snapshot polls."""

import json

import pytest

from backend.app.services import external_camera as ec

U1 = "http://192.168.1.58:7125/server/files/camera/monitor.jpg"


@pytest.fixture(autouse=True)
def _clear_wakes():
    ec._monitor_woken_at.clear()
    yield
    ec._monitor_woken_at.clear()


class _FakeWs:
    def __init__(self, replies):
        self.sent = []
        self._replies = list(replies)

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        return json.dumps(self._replies.pop(0))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _patch_ws(monkeypatch, replies):
    opened = []

    def fake_connect(url, **kwargs):
        ws = _FakeWs(replies)
        opened.append((url, ws))
        return ws

    monkeypatch.setattr("websockets.asyncio.client.connect", fake_connect)
    return opened


def test_monitor_ws_url():
    assert ec._monitor_ws_url(U1) == "ws://192.168.1.58:7125/websocket"
    assert ec._monitor_ws_url("http://192.168.1.58/webcam/?action=snapshot") is None
    assert ec._monitor_ws_url("https://192.168.1.58:7125/server/files/camera/monitor.jpg") is None


@pytest.mark.asyncio
async def test_wake_sends_start_monitor_and_throttles(monkeypatch):
    notify = {"jsonrpc": "2.0", "method": "notify_status_update", "params": []}
    ok = {"jsonrpc": "2.0", "result": {"state": "success"}, "id": 1}
    opened = _patch_ws(monkeypatch, [notify, ok])

    assert await ec._wake_monitor(U1) is True
    url, ws = opened[0]
    assert url == "ws://192.168.1.58:7125/websocket"
    assert ws.sent[0]["method"] == "camera.start_monitor"
    assert ws.sent[0]["params"] == {"domain": "lan", "interval": 0}

    # A second poll inside the wake window sends nothing.
    assert await ec._wake_monitor(U1) is False
    assert len(opened) == 1


@pytest.mark.asyncio
async def test_wake_ignores_other_urls_and_errors(monkeypatch):
    opened = _patch_ws(monkeypatch, [{"jsonrpc": "2.0", "error": {"code": -32601}, "id": 1}])
    assert await ec._wake_monitor("http://192.168.1.58/webcam/?action=snapshot") is False
    assert opened == []
    assert await ec._wake_monitor(U1) is False


@pytest.mark.asyncio
async def test_wake_survives_unreachable(monkeypatch):
    def boom(url, **kwargs):
        raise OSError("refused")

    monkeypatch.setattr("websockets.asyncio.client.connect", boom)
    assert await ec._wake_monitor(U1) is False


@pytest.mark.asyncio
async def test_capture_snapshot_waits_for_fresh_frame_after_wake(monkeypatch):
    calls = []

    async def fake_wake(url):
        calls.append(("wake", url))
        return True

    async def fake_fresh(url):
        calls.append(("fresh", url))

    monkeypatch.setattr(ec, "_wake_monitor", fake_wake)
    monkeypatch.setattr(ec, "_await_fresh_monitor_frame", fake_fresh)
    monkeypatch.setattr(ec, "_sanitize_camera_url", lambda url, schemes: url)

    class _Resp:
        status = 200

        async def read(self):
            return b"\xff\xd8frame"

    class _Ctx:
        async def __aenter__(self):
            return _Resp()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(ec, "_get_camera_url", lambda session, url, schemes: _Ctx())
    frame = await ec._capture_snapshot(U1, timeout=5, force=True)
    assert frame == b"\xff\xd8frame"
    assert calls == [("wake", U1), ("fresh", U1)]
