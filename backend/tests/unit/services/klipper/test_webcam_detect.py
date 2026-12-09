"""Klipper camera auto-detection: a working stream first, stills only as a fallback."""

from types import SimpleNamespace

import httpx
import pytest

from backend.app.services.klipper import moonraker_files, webcam_detect

HOST = "192.168.1.58"
MJPEG = {"content-type": "multipart/x-mixed-replace; boundary=frame"}
JPEG = {"content-type": "image/jpeg"}


def _serve(monkeypatch, routes, *, down=False):
    """Serve ``routes`` (path+query -> (status, headers)) to every httpx client."""
    seen = []

    def handler(request):
        key = request.url.raw_path.decode()
        seen.append(key)
        if down:
            raise httpx.ConnectError("refused", request=request)
        status, headers = routes.get(key, (404, {"content-type": "text/plain"}))
        return httpx.Response(status, headers=headers, content=b"\xff\xd8x\xff\xd9")

    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(webcam_detect.httpx, "AsyncClient", factory)
    monkeypatch.setattr(moonraker_files.httpx, "AsyncClient", factory)
    return seen


def test_candidates_cover_the_common_camera_servers():
    paxx = webcam_detect.stream_candidates(f"http://{HOST}/webcam/webrtc", f"http://{HOST}/webcam/snapshot.jpg")
    assert paxx[0] == f"http://{HOST}/webcam/webrtc"
    assert f"http://{HOST}/webcam/stream.mjpg" in paxx
    assert f"http://{HOST}/webcam/stream" in paxx
    assert f"http://{HOST}/webcam/?action=stream" in paxx
    assert len(paxx) == len(set(paxx))

    mjpg = webcam_detect.stream_candidates(None, f"http://{HOST}/webcam/?action=snapshot")
    assert mjpg[0] == f"http://{HOST}/webcam/?action=stream"


@pytest.mark.asyncio
async def test_paxx_u1_gets_the_mjpeg_stream_not_the_webrtc_page(monkeypatch):
    _serve(
        monkeypatch,
        {
            "/webcam/webrtc": (200, {"content-type": "text/html"}),
            "/webcam/stream.mjpg": (200, MJPEG),
            "/webcam/snapshot.jpg": (200, JPEG),
        },
    )
    cams = [
        {"service": "webrtc-camerastreamer", "stream_url": "/webcam/webrtc", "snapshot_url": "/webcam/snapshot.jpg"}
    ]
    choice = await webcam_detect.detect_camera(HOST, 7125, webcams=cams)
    assert choice == webcam_detect.CameraChoice(
        f"http://{HOST}/webcam/stream.mjpg", "mjpeg", f"http://{HOST}/webcam/snapshot.jpg"
    )


@pytest.mark.asyncio
async def test_mjpg_streamer_keeps_its_listed_stream(monkeypatch):
    _serve(monkeypatch, {"/webcam/?action=stream": (200, MJPEG), "/webcam/?action=snapshot": (200, JPEG)})
    cams = [
        {"service": "mjpegstreamer", "stream_url": "/webcam/?action=stream", "snapshot_url": "/webcam/?action=snapshot"}
    ]
    choice = await webcam_detect.detect_camera(HOST, 7125, webcams=cams)
    assert choice.url == f"http://{HOST}/webcam/?action=stream"
    assert choice.camera_type == "mjpeg"


@pytest.mark.asyncio
async def test_no_stream_falls_back_to_the_snapshot(monkeypatch):
    _serve(monkeypatch, {"/webcam/snapshot.jpg": (200, JPEG)})
    cams = [
        {"service": "webrtc-camerastreamer", "stream_url": "/webcam/webrtc", "snapshot_url": "/webcam/snapshot.jpg"}
    ]
    choice = await webcam_detect.detect_camera(HOST, 7125, webcams=cams)
    assert choice == webcam_detect.CameraChoice(f"http://{HOST}/webcam/snapshot.jpg", "snapshot")


@pytest.mark.asyncio
async def test_stock_u1_without_webcams_keeps_the_monitor_still(monkeypatch):
    _serve(monkeypatch, {moonraker_files.MONITOR_SNAPSHOT_PATH: (200, JPEG)})
    choice = await webcam_detect.detect_camera(HOST, 7125, webcams=[])
    assert choice == webcam_detect.CameraChoice(
        f"http://{HOST}:7125{moonraker_files.MONITOR_SNAPSHOT_PATH}", "snapshot"
    )


@pytest.mark.asyncio
async def test_disabled_webcams_are_skipped(monkeypatch):
    _serve(monkeypatch, {"/webcam/stream.mjpg": (200, MJPEG)})
    cams = [{"enabled": False, "stream_url": "/webcam/stream.mjpg"}]
    assert await webcam_detect.detect_camera(HOST, 7125, webcams=cams) is None


@pytest.mark.asyncio
async def test_printer_off_keeps_a_listed_mjpeg_stream_but_never_a_player_page(monkeypatch):
    _serve(monkeypatch, {}, down=True)
    mjpg = [
        {"service": "mjpegstreamer", "stream_url": "/webcam/?action=stream", "snapshot_url": "/webcam/?action=snapshot"}
    ]
    choice = await webcam_detect.detect_camera(HOST, 7125, webcams=mjpg)
    assert choice == webcam_detect.CameraChoice(
        f"http://{HOST}/webcam/?action=stream", "mjpeg", f"http://{HOST}/webcam/?action=snapshot"
    )
    webrtc = [
        {"service": "webrtc-camerastreamer", "stream_url": "/webcam/webrtc", "snapshot_url": "/webcam/snapshot.jpg"}
    ]
    assert await webcam_detect.detect_camera(HOST, 7125, webcams=webrtc) is None


@pytest.mark.asyncio
async def test_webcam_list_failure_still_finds_the_monitor_still(monkeypatch):
    _serve(monkeypatch, {moonraker_files.MONITOR_SNAPSHOT_PATH: (200, JPEG)})
    choice = await webcam_detect.detect_camera(HOST, 7125)
    assert choice is not None and choice.camera_type == "snapshot"


def _printer(**kw):
    base = {
        "connection_type": "klipper",
        "external_camera_enabled": True,
        "external_camera_type": "snapshot",
        "external_camera_url": f"http://{HOST}:7125{moonraker_files.MONITOR_SNAPSHOT_PATH}",
    }
    base.update(kw)
    return SimpleNamespace(**base)


def test_only_the_monitor_fallback_is_upgraded():
    assert webcam_detect.on_monitor_fallback(_printer())
    assert not webcam_detect.on_monitor_fallback(_printer(external_camera_url=f"http://{HOST}/webcam/snap.jpg"))
    assert not webcam_detect.on_monitor_fallback(_printer(external_camera_type="mjpeg"))
    assert not webcam_detect.on_monitor_fallback(_printer(external_camera_enabled=False))
    assert not webcam_detect.on_monitor_fallback(_printer(connection_type="octoprint"))


class _FakeDb:
    def __init__(self, printer):
        self.printer = printer
        self.commits = 0

    async def get(self, model, printer_id):
        return self.printer

    async def refresh(self, obj):
        return None

    async def commit(self):
        self.commits += 1


def _session_with(monkeypatch, db):
    from contextlib import asynccontextmanager

    import backend.app.core.database as database

    @asynccontextmanager
    async def fake_session():
        yield db

    monkeypatch.setattr(database, "async_session", fake_session)


@pytest.mark.asyncio
async def test_a_printer_on_the_monitor_still_moves_to_the_stream(monkeypatch):
    printer = _printer(ip_address=HOST, moonraker_port=7125, moonraker_api_key=None, external_camera_snapshot_url=None)
    db = _FakeDb(printer)
    _session_with(monkeypatch, db)
    _serve(
        monkeypatch,
        {
            "/server/webcams/list": (200, {"content-type": "application/json"}),
            "/webcam/stream.mjpg": (200, MJPEG),
            "/webcam/snapshot.jpg": (200, JPEG),
        },
    )

    async def webcams(*args, **kwargs):
        return [
            {"service": "webrtc-camerastreamer", "stream_url": "/webcam/webrtc", "snapshot_url": "/webcam/snapshot.jpg"}
        ]

    monkeypatch.setattr(moonraker_files, "get_webcams", webcams)
    assert await webcam_detect.upgrade_monitor_fallback(9) is True
    assert printer.external_camera_url == f"http://{HOST}/webcam/stream.mjpg"
    assert printer.external_camera_type == "mjpeg"
    assert printer.external_camera_snapshot_url == f"http://{HOST}/webcam/snapshot.jpg"
    assert db.commits == 1


@pytest.mark.asyncio
async def test_no_stream_leaves_the_monitor_still_alone(monkeypatch):
    printer = _printer(ip_address=HOST, moonraker_port=7125, moonraker_api_key=None, external_camera_snapshot_url=None)
    before = printer.external_camera_url
    db = _FakeDb(printer)
    _session_with(monkeypatch, db)
    _serve(monkeypatch, {moonraker_files.MONITOR_SNAPSHOT_PATH: (200, JPEG)})

    async def webcams(*args, **kwargs):
        return []

    monkeypatch.setattr(moonraker_files, "get_webcams", webcams)
    assert await webcam_detect.upgrade_monitor_fallback(9) is False
    assert printer.external_camera_url == before
    assert db.commits == 0


@pytest.mark.asyncio
async def test_a_camera_set_by_hand_is_never_probed(monkeypatch):
    printer = _printer(external_camera_url="http://192.0.2.9/cam.jpg")
    _session_with(monkeypatch, _FakeDb(printer))

    async def boom(*args, **kwargs):
        raise AssertionError("must not probe")

    monkeypatch.setattr(webcam_detect, "detect_camera", boom)
    assert await webcam_detect.upgrade_monitor_fallback(9) is False
