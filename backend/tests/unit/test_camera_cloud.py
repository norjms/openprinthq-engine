"""Cloud camera (TUTK) through Open Bamboo Networking's tools.

The OBN binaries and ffmpeg are replaced by small scripts: a fake
plugin_runner that writes a camera URL, a fake tutk_probe that writes JPEGs,
and an ffmpeg that copies its input. That checks the wiring (token file,
URL on stdin, frame parsing, idle and failure handling) without a printer.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.services import camera as camera_service, camera_cloud

JPEG_A = b"\xff\xd8\xff\xe0" + b"A" * 300 + b"\xff\xd9"
JPEG_B = b"\xff\xd8\xff\xe0" + b"B" * 300 + b"\xff\xd9"
URL = "bambu:///tutk?uid=UID&authkey=KEY&passwd=PW&region=us"

RUNNER = r"""#!{python}
import json, os, stat, sys
args = sys.argv[1:]
opt = {{args[i]: args[i + 1] for i in range(0, len(args) - 1) if args[i].startswith("--")}}
session = opt["--user-info"].lstrip("@")
mode = stat.S_IMODE(os.stat(session).st_mode)
token = json.load(open(session))["access_token"]
open(os.path.join({log!r}, "runner.json"), "w").write(json.dumps(
    {{"argv": args, "mode": mode, "token": token,
      "conf": open(os.path.join(opt["--data-dir"], "obn.conf")).read()}}))
if {sleep}:
    import time; time.sleep({sleep})
if {write_url}:
    open(opt["--camera-url-out"], "w").write({url!r} + "\n")
    print(json.dumps({{"_kind": "camera_url_out", "path": opt["--camera-url-out"], "ok": True}}), flush=True)
print(json.dumps({{"event": "get_camera_url", "rc": 0, "callback": {write_url}}}), flush=True)
if {after}:
    import time; time.sleep({after})
"""

PROBE = r"""#!{python}
import os, sys, time
url = sys.stdin.readline().strip()
open(os.path.join({log!r}, "probe_url"), "w").write(url)
open(os.path.join({log!r}, "probe_argv"), "w").write(" ".join(sys.argv[1:]))
out = sys.stdout.buffer
for frame in {frames!r}:
    out.write(frame); out.flush(); time.sleep(0.05)
time.sleep({linger})
"""

FFMPEG = r"""#!{python}
import os
while True:
    chunk = os.read(0, 65536)
    if not chunk:
        break
    os.write(1, chunk)
"""


def _script(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def obn(tmp_path, monkeypatch):
    """A fake OBN bundle and ffmpeg; returns a function that writes the scripts."""
    home = tmp_path / "obn"
    (home / "bin").mkdir(parents=True)
    (home / "lib").mkdir()
    (home / "lib" / "libbambu_networking.so").write_bytes(b"")
    (home / "lib" / "libBambuSource.so").write_bytes(b"")
    bindir = tmp_path / "pathbin"
    bindir.mkdir()
    log = tmp_path / "log"
    log.mkdir()
    data = tmp_path / "data" / "obn-camera"
    monkeypatch.setattr(camera_cloud, "OBN_HOME", home)
    monkeypatch.setattr(camera_cloud, "DATA_DIR", data)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    _script(bindir / "ffmpeg", FFMPEG.format(python=sys.executable))
    camera_cloud._streams.clear()

    def setup(write_url=True, sleep=0, frames=(JPEG_A, JPEG_B), linger=5, after=0):
        _script(
            home / "bin" / "plugin_runner",
            RUNNER.format(python=sys.executable, log=str(log), sleep=sleep, write_url=write_url, url=URL, after=after),
        )
        _script(
            home / "bin" / "tutk_probe",
            PROBE.format(python=sys.executable, log=str(log), frames=list(frames), linger=linger),
        )
        return log, data

    yield setup
    camera_cloud._streams.clear()


@pytest.fixture(autouse=True)
def _streams_open(monkeypatch):
    """``stop_all`` closes the module to new streams; each test starts with it open again."""
    monkeypatch.setattr(camera_cloud, "_closed", False)


def test_split_jpegs_takes_complete_frames_and_keeps_the_rest():
    buf = bytearray(b"junk" + JPEG_A + JPEG_B + JPEG_A[:10])
    assert camera_cloud.split_jpegs(buf) == [JPEG_A, JPEG_B]
    assert bytes(buf) == JPEG_A[:10]
    buf.extend(JPEG_A[10:])
    assert camera_cloud.split_jpegs(buf) == [JPEG_A]
    assert buf == bytearray()


async def test_mint_passes_the_token_in_a_private_file_and_cleans_up(obn):
    log, data = obn()
    url = await camera_cloud.mint_camera_url("SERIAL1", "tok-123", "global")

    assert url == URL
    import json

    seen = json.loads((log / "runner.json").read_text())
    assert seen["token"] == "tok-123"
    assert seen["mode"] == 0o600
    assert "tok-123" not in " ".join(seen["argv"])
    assert seen["argv"][seen["argv"].index("--dev-id") + 1] == "SERIAL1"
    assert seen["argv"][seen["argv"].index("--country") + 1] == "US"
    assert "client_name = BambuStudio" in seen["conf"] and "block_cloud = 0" in seen["conf"]
    assert [p.name for p in data.iterdir()] == ["obn.conf"]  # the token file and URL file are gone


async def test_mint_uses_cn_for_the_china_region(obn):
    log, _ = obn()
    await camera_cloud.mint_camera_url("SERIAL1", "tok", "china")
    import json

    argv = json.loads((log / "runner.json").read_text())["argv"]
    assert argv[argv.index("--country") + 1] == "CN"


async def test_mint_without_a_url_returns_none(obn):
    obn(write_url=False)
    assert await camera_cloud.mint_camera_url("SERIAL1", "tok", "global") is None


async def test_mint_timeout_returns_none(obn):
    obn(sleep=5)
    assert await camera_cloud.mint_camera_url("SERIAL1", "tok", "global", timeout=1) is None


async def test_mint_returns_once_the_url_is_written_without_waiting_for_the_runner_to_exit(obn):
    # The real runner keeps its agent up for a few seconds after writing the URL.
    obn(after=4)
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await camera_cloud.mint_camera_url("SERIAL1", "tok", "global", timeout=10) == URL
    assert loop.time() - started < 3
    for task in list(camera_cloud._reapers):
        task.cancel()
    await asyncio.gather(*camera_cloud._reapers, return_exceptions=True)


def test_runner_events_are_summarised_by_their_kind_without_paths():
    out = (
        b'{"_kind": "connect_server", "rc": 0, "server_ready": true}\n'
        b'{"_kind": "cert_wait", "ms": 341, "cert_installed": true}\n'
        b'{"_kind": "camera_url_out", "path": "/secret/url", "ok": true}\n'
        b"not json\n"
    )
    summary = camera_cloud._summarise_runner_events(out)
    assert summary == "connect_server {'rc': 0, 'server_ready': True}; cert_wait {'cert_installed': True, 'ms': 341}"
    assert "/secret" not in summary


async def test_stream_hands_the_url_on_stdin_and_returns_the_latest_frame(obn):
    log, _ = obn()
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    try:
        frame = await stream.get_frame("tok", "global", timeout=10)
        assert frame in (JPEG_A, JPEG_B)
        await asyncio.sleep(0.3)
        assert stream.fresh_frame() == JPEG_B
        assert (log / "probe_url").read_text() == URL
        argv = (log / "probe_argv").read_text()
        assert URL not in argv and "--dump -" in argv and "--seconds 0" in argv
    finally:
        await stream.stop()
    assert not stream.running


async def test_stream_without_frames_backs_off(obn):
    obn(frames=(), linger=0)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    try:
        assert await stream.get_frame("tok", "global", timeout=3) is None
        await asyncio.sleep(0.5)
        assert not stream.running
        with patch.object(camera_cloud, "mint_camera_url", AsyncMock()) as mint:
            assert await stream.get_frame("tok", "global", timeout=1) is None
            mint.assert_not_awaited()  # inside the cooldown no new mint is tried
    finally:
        await stream.stop()


async def test_a_stream_that_ended_is_started_again_at_once(obn, monkeypatch):
    """The last frame of a stream that ended is not served as fresh, so the next request starts a new stream
    instead of waiting for that frame to age out."""
    obn(frames=(JPEG_A,), linger=0)
    monkeypatch.setattr(camera_cloud, "URL_REUSE_S", 0)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    try:
        assert await stream.get_frame("tok", "global", timeout=5) == JPEG_A
        for _ in range(50):
            if not stream.running:
                break
            await asyncio.sleep(0.1)
        assert not stream.running
        assert stream.fresh_frame() is None
        with patch.object(camera_cloud, "mint_camera_url", AsyncMock(return_value=None)) as mint:
            assert await stream.get_frame("tok", "global", timeout=1) is None
            mint.assert_awaited_once()
    finally:
        await stream.stop()


async def _until_stopped(stream) -> None:
    for _ in range(100):
        if not stream.running:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the stream did not end")


async def test_a_restart_uses_the_saved_camera_url_without_a_mint(obn):
    log, _ = obn(frames=(JPEG_A,), linger=0)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    mint = AsyncMock(side_effect=camera_cloud.mint_camera_url)
    try:
        with patch.object(camera_cloud, "mint_camera_url", mint):
            assert await stream.get_frame("tok", "global", timeout=5) == JPEG_A
            await _until_stopped(stream)
            (log / "probe_url").unlink()
            assert await stream.get_frame("tok", "global", timeout=5) == JPEG_A
        assert mint.await_count == 1
        assert (log / "probe_url").read_text() == URL
    finally:
        await stream.stop()


async def test_an_old_saved_url_is_minted_again(obn, monkeypatch):
    obn(frames=(JPEG_A,), linger=0)
    monkeypatch.setattr(camera_cloud, "URL_REUSE_S", 0)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    mint = AsyncMock(side_effect=camera_cloud.mint_camera_url)
    try:
        with patch.object(camera_cloud, "mint_camera_url", mint):
            assert await stream.get_frame("tok", "global", timeout=5) == JPEG_A
            await _until_stopped(stream)
            assert await stream.get_frame("tok", "global", timeout=5) == JPEG_A
        assert mint.await_count == 2
    finally:
        await stream.stop()


async def _until(check, what: str) -> None:
    for _ in range(200):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(what)


async def test_a_saved_url_without_frames_is_dropped_and_not_minted_again(obn, monkeypatch):
    """A saved URL that gives nothing is dropped, and no new URL is minted: the dead session may still hold a
    viewer slot on the printer."""
    obn(frames=(), linger=5)
    monkeypatch.setattr(camera_cloud, "REUSED_URL_FIRST_FRAME_S", 0.5)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    stream._url, stream._url_at = URL, time.monotonic()
    mint = AsyncMock(return_value=None)
    try:
        with patch.object(camera_cloud, "mint_camera_url", mint):
            assert await stream.get_frame("tok", "global", timeout=0.2) is None
            await _until_stopped(stream)
            await asyncio.sleep(0.3)
            mint.assert_not_awaited()
            assert stream._url is None and stream.blocked and not stream.starting
    finally:
        await stream.stop()


async def test_a_stream_without_a_first_frame_is_given_up(obn, monkeypatch):
    """A new URL that gives no frame is not followed by another mint, even with someone waiting."""
    obn(frames=(), linger=30)
    monkeypatch.setattr(camera_cloud, "FIRST_FRAME_TIMEOUT_S", 0.5)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    mint = AsyncMock(side_effect=camera_cloud.mint_camera_url)
    try:
        with patch.object(camera_cloud, "mint_camera_url", mint):
            assert await stream.get_frame("tok", "global", timeout=0.2) is None
            await _until(lambda: stream.blocked, "the block was not set")
            await _until_stopped(stream)
            await asyncio.sleep(0.3)
            assert mint.await_count == 1 and not stream.starting
            assert stream._url is None and stream.cooling_down and stream.blocked
            assert await stream.get_frame("tok", "global", timeout=0.2) is None
            assert mint.await_count == 1
    finally:
        await stream.stop()


async def test_the_block_outlives_the_engine(obn, monkeypatch):
    """The block is saved, so a new engine (a new stream object) does not start the cloud camera either."""
    obn(frames=(), linger=30)
    monkeypatch.setattr(camera_cloud, "FIRST_FRAME_TIMEOUT_S", 0.5)
    first = camera_cloud.CloudCameraStream("SERIAL1")
    try:
        assert await first.get_frame("tok", "global", timeout=0.2) is None
        # Not only until it stops: on a slow machine it is still starting here, which is not running either.
        await _until(lambda: first.blocked, "the block was not set")
    finally:
        await first.stop()
    until = camera_cloud.cloud_blocked_until("SERIAL1")
    assert until > time.time() + camera_cloud.NO_FRAME_BLOCK_S - 60
    second = camera_cloud.CloudCameraStream("SERIAL1")
    mint = AsyncMock()
    with patch.object(camera_cloud, "mint_camera_url", mint):
        assert await second.get_frame("tok", "global", timeout=0.2) is None
        mint.assert_not_awaited()
    assert camera_cloud.cloud_blocked_until("OTHER") == 0.0


async def test_an_expired_block_allows_the_cloud_camera_again(obn):
    _, data = obn(frames=(JPEG_A,), linger=0)
    data.mkdir(parents=True, exist_ok=True)
    (data / "no-frame-blocks.json").write_text(json.dumps({"SERIAL1": time.time() - 1}))
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    try:
        assert not stream.blocked
        assert await stream.get_frame("tok", "global", timeout=5) == JPEG_A
    finally:
        await stream.stop()


async def test_a_zero_block_turns_the_block_off(obn, monkeypatch):
    obn(frames=(), linger=30)
    monkeypatch.setattr(camera_cloud, "FIRST_FRAME_TIMEOUT_S", 0.5)
    monkeypatch.setattr(camera_cloud, "NO_FRAME_BLOCK_S", 0)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    try:
        assert await stream.get_frame("tok", "global", timeout=0.2) is None
        await _until_stopped(stream)
        assert not stream.blocked and camera_cloud.cloud_blocked_until("SERIAL1") == 0.0
    finally:
        await stream.stop()


async def test_a_blocked_printer_gets_no_background_start(obn):
    obn()
    camera_cloud.block_cloud_camera("SERIAL1")
    with (
        patch.object(camera_cloud, "_serial_for_ip", AsyncMock(return_value="SERIAL1")),
        patch.object(camera_cloud, "_cloud_credentials", AsyncMock(return_value=("tok", "global"))),
        patch.object(camera_cloud, "mint_camera_url", AsyncMock()) as mint,
    ):
        assert await camera_cloud.read_cloud_frame("192.168.1.9", timeout=0.2) is None
        camera_cloud.start_cloud_stream("192.168.1.9")
        await asyncio.sleep(0.3)
        mint.assert_not_awaited()
        assert not camera_cloud.cloud_stream_pending("192.168.1.9")


async def test_a_stopped_stream_is_not_started_again(obn, monkeypatch):
    obn(frames=(), linger=30)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    mint = AsyncMock(side_effect=camera_cloud.mint_camera_url)
    with patch.object(camera_cloud, "mint_camera_url", mint):
        assert await stream.get_frame("tok", "global", timeout=0.5) is None
        assert stream.running
        await stream.stop()
        await asyncio.sleep(0.3)
        assert mint.await_count == 1 and not stream.running and not stream.starting


async def test_a_streaming_url_stays_fresh_for_the_next_engine(obn, monkeypatch):
    """A URL that still gives frames has its saved time moved up, so a long session does not age it out."""
    obn(frames=(JPEG_A, JPEG_B), linger=5)
    monkeypatch.setattr(camera_cloud, "URL_REFRESH_S", 0)
    camera_cloud._save_url("SERIAL1", URL)
    path = camera_cloud._saved_urls_path()
    saved = json.loads(path.read_text())
    saved["SERIAL1"]["minted"] = time.time() - camera_cloud.URL_REUSE_S + 30
    path.write_text(json.dumps(saved))
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    assert stream._url == URL
    try:
        with patch.object(camera_cloud, "mint_camera_url", AsyncMock(return_value=None)) as mint:
            assert await stream.get_frame("tok", "global", timeout=5) in (JPEG_A, JPEG_B)
            mint.assert_not_awaited()
        _, age = camera_cloud._load_saved_url("SERIAL1")
        assert age < 5
        assert time.monotonic() - stream._url_at < 5
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        await stream.stop()


async def test_a_frame_clears_the_block(obn, monkeypatch):
    obn(frames=(JPEG_A,), linger=0)
    camera_cloud.block_cloud_camera("SERIAL1", seconds=3600)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    stream._block_logged = 0.0
    # Allowed by hand (as an expired block would be), the stream's first frame removes the saved block.
    with patch.object(camera_cloud, "cloud_blocked_until", return_value=0.0):
        try:
            assert await stream.get_frame("tok", "global", timeout=5) == JPEG_A
        finally:
            await stream.stop()
    assert camera_cloud.cloud_blocked_until("SERIAL1") == 0.0


async def test_stop_all_ends_every_stream(obn):
    obn(frames=(JPEG_A,), linger=30)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    camera_cloud._streams["192.0.2.10"] = stream
    try:
        assert await stream.get_frame("tok", "global", timeout=5) == JPEG_A
        assert stream.running
        await camera_cloud.stop_all()
        assert not stream.running and camera_cloud._streams == {}
    finally:
        camera_cloud._streams.pop("192.0.2.10", None)
        await stream.stop()


async def test_read_cloud_frame_needs_a_bambu_sign_in(obn):
    obn()
    with (
        patch.object(camera_cloud, "_cloud_credentials", AsyncMock(return_value=None)),
        patch.object(camera_cloud, "_serial_for_ip", AsyncMock(return_value="SERIAL1")),
    ):
        assert await camera_cloud.read_cloud_frame("192.0.2.9", timeout=1) is None
    assert camera_cloud._streams == {}


async def test_read_cloud_frame_without_the_bundle_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(camera_cloud, "OBN_HOME", tmp_path / "missing")
    creds = AsyncMock(return_value=("tok", "global"))
    with patch.object(camera_cloud, "_cloud_credentials", creds):
        assert await camera_cloud.read_cloud_frame("192.0.2.9", timeout=1) is None
    creds.assert_not_awaited()


async def test_read_cloud_frame_streams_for_the_printer_at_that_address(obn):
    obn()
    with (
        patch.object(camera_cloud, "_cloud_credentials", AsyncMock(return_value=("tok", "global"))),
        patch.object(camera_cloud, "_serial_for_ip", AsyncMock(return_value="SERIAL1")),
    ):
        try:
            assert await camera_cloud.read_cloud_frame("192.0.2.9", timeout=10) in (JPEG_A, JPEG_B)
            assert camera_cloud._streams["192.0.2.9"].serial == "SERIAL1"
            await asyncio.sleep(0.3)
            assert camera_cloud.running_frame("192.0.2.9") == JPEG_B
        finally:
            await camera_cloud.stop_all()


@pytest.fixture
def no_preview_memory():
    camera_service._preview_refused_until.clear()
    # Port 322 closed, as with LAN Only Liveview off; no connection is tried.
    with patch.object(camera_service, "rtsp_port_open", AsyncMock(return_value=False)):
        yield
    camera_service._preview_refused_until.clear()


async def test_capture_prefers_the_lan_preview_over_a_running_cloud_stream(no_preview_memory):
    with (
        patch.object(camera_service, "_capture_rtsp_frame_bytes", AsyncMock(return_value=None)),
        patch.object(camera_service, "read_preview_frame", AsyncMock(return_value=JPEG_A)),
        patch.object(camera_cloud, "running_frame", return_value=JPEG_B) as running,
    ):
        frame = await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.21", "code", "H2C", 15)
    assert frame == JPEG_A
    running.assert_not_called()


async def test_capture_uses_a_running_cloud_stream_when_the_preview_is_refused(no_preview_memory):
    cloud = AsyncMock(return_value=JPEG_A)
    with (
        patch.object(camera_service, "_capture_rtsp_frame_bytes", AsyncMock(return_value=None)),
        patch.object(camera_service, "read_preview_frame", AsyncMock(return_value=None)),
        patch.object(camera_cloud, "running_frame", return_value=JPEG_B),
        patch.object(camera_cloud, "read_cloud_frame", cloud),
    ):
        frame = await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.31", "code", "H2C", 15)
    assert frame == JPEG_B
    cloud.assert_not_awaited()


async def test_a_camera_that_hangs_is_asked_after_the_picture_the_live_view_shows(monkeypatch):
    """Port 322 takes the call and sends nothing: the first still loses its time to it, the next ones don't (OPHQ-351)."""
    camera_service._preview_refused_until.clear()
    camera_service._rtsp_hung_until.clear()
    monkeypatch.setattr(camera_service, "RTSP_HUNG_AFTER_S", 0.0)
    rtsp = AsyncMock(return_value=None)
    with (
        patch.object(camera_service, "rtsp_port_open", AsyncMock(return_value=True)),
        patch.object(camera_service, "_capture_rtsp_frame_bytes", rtsp),
        patch.object(camera_service, "read_preview_frame", AsyncMock(return_value=None)),
        patch.object(camera_cloud, "running_frame", return_value=None),
        patch.object(camera_cloud, "read_cloud_frame", AsyncMock(side_effect=[None, JPEG_B, None])),
    ):
        capture = camera_service._capture_camera_frame_bytes_uncoalesced
        assert await capture("192.0.2.33", "code", "H2C", 15) is None
        assert await capture("192.0.2.33", "code", "H2C", 15) == JPEG_B
        assert rtsp.await_count == 1
        # Nothing from the cloud either: the video is tried again, and once it answers it comes first again.
        rtsp.return_value = JPEG_A
        assert await capture("192.0.2.33", "code", "H2C", 15) == JPEG_A
        assert await capture("192.0.2.33", "code", "H2C", 15) == JPEG_A
    assert rtsp.await_count == 3
    camera_service._preview_refused_until.clear()


async def test_capture_falls_back_to_the_cloud_when_the_preview_is_refused(no_preview_memory):
    preview = AsyncMock(return_value=None)
    cloud = AsyncMock(return_value=JPEG_B)
    with (
        patch.object(camera_service, "_capture_rtsp_frame_bytes", AsyncMock(return_value=None)),
        patch.object(camera_service, "read_preview_frame", preview),
        patch.object(camera_cloud, "running_frame", return_value=None),
        patch.object(camera_cloud, "read_cloud_frame", cloud),
    ):
        assert await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.22", "code", "H2C", 15) == JPEG_B
        # The printer refused the preview, so the next capture skips it for a while.
        assert await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.22", "code", "H2C", 15) == JPEG_B
    preview.assert_awaited_once()
    assert cloud.await_count == 2


async def test_capture_keeps_the_lan_preview_when_it_works(no_preview_memory):
    cloud = AsyncMock(return_value=JPEG_B)
    with (
        patch.object(camera_service, "_capture_rtsp_frame_bytes", AsyncMock(return_value=None)),
        patch.object(camera_service, "read_preview_frame", AsyncMock(return_value=JPEG_A)),
        patch.object(camera_cloud, "running_frame", return_value=None),
        patch.object(camera_cloud, "read_cloud_frame", cloud),
    ):
        assert await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.23", "code", "H2D", 15) == JPEG_A
    cloud.assert_not_awaited()


async def test_chamber_models_never_reach_the_cloud_camera(no_preview_memory):
    cloud = AsyncMock(return_value=JPEG_B)
    with (
        patch.object(camera_service, "read_chamber_image_frame", AsyncMock(return_value=None)),
        patch.object(camera_cloud, "read_cloud_frame", cloud),
    ):
        assert await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.24", "code", "P1S", 15) is None
    cloud.assert_not_awaited()


def test_decoder_keeps_key_frames_only_at_zero_fps():
    args = camera_cloud.ffmpeg_decode_args(0)
    assert args[args.index("-skip_frame") + 1] == "nokey"
    assert "-vf" not in args


def test_decoder_decodes_every_frame_up_to_the_rate_by_arrival_time():
    args = camera_cloud.ffmpeg_decode_args(10)
    assert "-skip_frame" not in args
    assert args[args.index("-vf") + 1] == "fps=10"
    assert args[args.index("-use_wallclock_as_timestamps") + 1] == "1"
    # The input options come before the input.
    assert args.index("-use_wallclock_as_timestamps") < args.index("-i")
    assert args[-1] == "pipe:1"


async def test_next_frame_waits_for_a_newer_frame(obn):
    obn(frames=(JPEG_A, JPEG_B), linger=5)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    try:
        assert await stream.get_frame("tok", "global", timeout=10) in (JPEG_A, JPEG_B)
        await asyncio.sleep(0.3)
        frame, at = await stream.next_frame(0.0, timeout=1)
        assert frame == JPEG_B
        # Nothing newer arrives: the probe has sent its two frames.
        assert await stream.next_frame(at, timeout=0.3) is None
    finally:
        await stream.stop()


async def test_next_frame_without_a_stream_returns_at_once():
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    assert await stream.next_frame(0.0, timeout=5) is None
    assert await camera_cloud.next_cloud_frame("192.0.2.30", 0.0, timeout=5) is None


async def test_start_cloud_stream_starts_one_in_the_background(obn):
    obn()
    with (
        patch.object(camera_cloud, "_cloud_credentials", AsyncMock(return_value=("tok", "global"))),
        patch.object(camera_cloud, "_serial_for_ip", AsyncMock(return_value="SERIAL1")),
    ):
        try:
            camera_cloud.start_cloud_stream("192.0.2.31")
            got = await camera_cloud.next_cloud_frame("192.0.2.31", 0.0, timeout=0.01)
            assert got is None  # not created yet: the start does not wait
            for _ in range(100):
                await asyncio.sleep(0.05)
                if camera_cloud.running_frame("192.0.2.31"):
                    break
            assert camera_cloud.running_frame("192.0.2.31") in (JPEG_A, JPEG_B)
            with patch.object(camera_cloud, "read_cloud_frame", AsyncMock()) as again:
                camera_cloud.start_cloud_stream("192.0.2.31")
                await asyncio.sleep(0)
                again.assert_not_called()  # already running
        finally:
            await camera_cloud.stop_all()


async def test_start_cloud_stream_without_the_bundle_does_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(camera_cloud, "OBN_HOME", tmp_path / "missing")
    with patch.object(camera_cloud, "read_cloud_frame", AsyncMock()) as read:
        camera_cloud.start_cloud_stream("192.0.2.32")
        await asyncio.sleep(0)
    read.assert_not_called()


async def test_a_working_preview_starts_no_cloud_stream(no_preview_memory):
    with (
        patch.object(camera_service, "_capture_rtsp_frame_bytes", AsyncMock(return_value=None)),
        patch.object(camera_service, "read_preview_frame", AsyncMock(return_value=JPEG_A)),
        patch.object(camera_cloud, "read_cloud_frame", AsyncMock()) as cloud,
        patch.object(camera_cloud, "start_cloud_stream") as start,
    ):
        assert await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.33", "code", "H2D", 15) == JPEG_A
    start.assert_not_called()
    cloud.assert_not_awaited()


async def _parts(gen, n):
    out = []
    async for part in gen:
        out.append(part)
        if len(out) == n:
            break
    await gen.aclose()
    return out


async def test_no_rtsp_stream_keeps_to_lan_previews_while_they_work(no_preview_memory):
    from backend.app.api.routes import camera as camera_routes

    with (
        patch.object(camera_cloud, "start_cloud_stream") as start,
        patch.object(camera_cloud, "next_cloud_frame", AsyncMock(return_value=(JPEG_B, 1.0))) as cloud,
        patch.object(camera_service, "read_preview_frame", AsyncMock(side_effect=[JPEG_A, JPEG_A, JPEG_A])),
    ):
        parts = await _parts(
            camera_routes.generate_no_rtsp_mjpeg_stream("192.0.2.34", "code", "H2D", fps=30, printer_id=None), 3
        )
    assert all(p.endswith(JPEG_A + b"\r\n") for p in parts)
    assert all(p.startswith(b"--frame\r\nContent-Type: image/jpeg\r\n") for p in parts)
    start.assert_not_called()
    cloud.assert_not_awaited()


async def test_no_rtsp_stream_uses_the_cloud_when_the_preview_is_refused_and_lan_again_after(
    no_preview_memory, monkeypatch
):
    from backend.app.api.routes import camera as camera_routes

    async def next_cloud(_ip, after, _timeout):
        await asyncio.sleep(0.01)
        return JPEG_B, after + 1.0

    # Refused once: the next minute's pictures come from the cloud without asking the printer again.
    preview = AsyncMock(side_effect=[None, JPEG_A])
    with (
        patch.object(camera_cloud, "start_cloud_stream") as start,
        patch.object(camera_cloud, "cloud_stream_pending", return_value=True),
        patch.object(camera_cloud, "next_cloud_frame", side_effect=next_cloud),
        patch.object(camera_service, "read_preview_frame", preview),
    ):
        gen = camera_routes.generate_no_rtsp_mjpeg_stream("192.0.2.36", "code", "H2C", fps=30, printer_id=None)
        parts = [await gen.__anext__() for _ in range(3)]
        assert all(p.endswith(JPEG_B + b"\r\n") for p in parts)
        assert preview.await_count == 1
        start.assert_called()
        # Once the refusal is no longer remembered, LAN is asked first again and wins.
        camera_service._preview_refused_until.clear()
        assert (await gen.__anext__()).endswith(JPEG_A + b"\r\n")
        await gen.aclose()
    assert preview.await_count == 2


async def test_no_rtsp_stream_ends_once_port_322_opens(no_preview_memory, monkeypatch):
    from backend.app.api.routes import camera as camera_routes

    monkeypatch.setattr(camera_routes, "RTSP_RECHECK_S", 0.0)
    with (
        patch.object(camera_routes, "rtsp_port_open", AsyncMock(return_value=True)),
        patch.object(camera_service, "read_preview_frame", AsyncMock(return_value=JPEG_A)) as preview,
    ):
        parts = [
            part
            async for part in camera_routes.generate_no_rtsp_mjpeg_stream(
                "192.0.2.39", "code", "H3C", fps=30, printer_id=None
            )
        ]
    assert parts == []
    preview.assert_not_awaited()


async def test_cloud_stream_pending_follows_that_printers_own_start():
    gate = asyncio.Event()

    async def slow_read(_ip, timeout):
        await gate.wait()

    camera_cloud._streams.clear()
    with (
        patch.object(camera_cloud, "cloud_camera_installed", return_value=True),
        patch.object(camera_cloud, "read_cloud_frame", side_effect=slow_read) as read,
    ):
        camera_cloud.start_cloud_stream("192.0.2.37")
        camera_cloud.start_cloud_stream("192.0.2.37")
        await asyncio.sleep(0)
        assert read.call_count == 1  # one start at a time per printer
        assert camera_cloud.cloud_stream_pending("192.0.2.37")
        assert not camera_cloud.cloud_stream_pending("192.0.2.38")
        gate.set()
        await asyncio.sleep(0.01)
        assert not camera_cloud.cloud_stream_pending("192.0.2.37")


async def test_no_rtsp_stream_keeps_to_previews_without_the_cloud(no_preview_memory):
    from backend.app.api.routes import camera as camera_routes

    with (
        patch.object(camera_cloud, "start_cloud_stream"),
        patch.object(camera_cloud, "running_frame", return_value=None),
        patch.object(camera_cloud, "next_cloud_frame", AsyncMock(return_value=None)),
        patch.object(camera_service, "read_preview_frame", AsyncMock(side_effect=[JPEG_A, JPEG_B])),
    ):
        parts = await _parts(
            camera_routes.generate_no_rtsp_mjpeg_stream("192.0.2.35", "code", "H2D", fps=30, printer_id=None), 2
        )
    assert parts[0].endswith(JPEG_A + b"\r\n") and parts[1].endswith(JPEG_B + b"\r\n")


async def test_rtsp_port_open_is_false_for_a_closed_port():
    assert await camera_service.rtsp_port_open("127.0.0.1", "H2D", timeout=1) in (False, True)
    with patch.object(camera_service, "get_camera_port", return_value=1):
        assert await camera_service.rtsp_port_open("127.0.0.1", "H2D", timeout=1) is False


async def test_a_new_engine_uses_the_url_the_last_one_minted(obn):
    """After an engine restart the saved camera URL is used without a mint, which saves 1 to 5 s."""
    log, _ = obn(frames=(JPEG_A,), linger=0)
    first = camera_cloud.CloudCameraStream("SERIAL1")
    try:
        assert await first.get_frame("tok", "global", timeout=5) == JPEG_A
    finally:
        await first.stop()
    saved = camera_cloud._saved_urls_path()
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    (log / "probe_url").unlink()
    second = camera_cloud.CloudCameraStream("SERIAL1")
    try:
        with patch.object(camera_cloud, "mint_camera_url", AsyncMock(return_value=None)) as mint:
            assert await second.get_frame("tok", "global", timeout=5) == JPEG_A
            mint.assert_not_awaited()
        assert (log / "probe_url").read_text() == URL
    finally:
        await second.stop()


async def test_a_saved_url_older_than_the_reuse_limit_is_not_used(obn):
    obn()
    camera_cloud._saved_urls_path().parent.mkdir(parents=True, exist_ok=True)
    camera_cloud._saved_urls_path().write_text(
        json.dumps({"SERIAL1": {"url": URL, "minted": time.time() - camera_cloud.URL_REUSE_S - 1}})
    )
    assert camera_cloud.CloudCameraStream("SERIAL1")._url is None
    assert camera_cloud._load_saved_url("SERIAL2") is None


async def test_a_saved_url_without_frames_is_forgotten_on_disk(obn, monkeypatch):
    obn(frames=(), linger=5)
    monkeypatch.setattr(camera_cloud, "REUSED_URL_FIRST_FRAME_S", 0.5)
    camera_cloud._save_url("SERIAL1", URL)
    camera_cloud._save_url("SERIAL2", URL)
    stream = camera_cloud.CloudCameraStream("SERIAL1")
    assert stream._url == URL
    try:
        with patch.object(camera_cloud, "mint_camera_url", AsyncMock(return_value=None)) as mint:
            assert await stream.get_frame("tok", "global", timeout=0.2) is None
            await _until_stopped(stream)
            mint.assert_not_awaited()
        assert camera_cloud._load_saved_url("SERIAL1") is None
        assert camera_cloud._load_saved_url("SERIAL2") is not None
    finally:
        await stream.stop()


def test_a_broken_saved_url_file_is_ignored(obn):
    obn()
    path = camera_cloud._saved_urls_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json")
    assert camera_cloud._load_saved_url("SERIAL1") is None
    camera_cloud._save_url("SERIAL1", URL)
    assert camera_cloud._load_saved_url("SERIAL1")[0] == URL


async def test_stop_all_stops_the_streams_at_once(monkeypatch):
    """Each probe may take 5 s to exit; one after another they outlasted the installer's stop timeout."""
    stopped: list[str] = []

    async def slow_stop(self):
        await asyncio.sleep(0.5)
        stopped.append(self.serial)

    monkeypatch.setattr(camera_cloud.CloudCameraStream, "stop", slow_stop)
    for n in range(4):
        camera_cloud._streams[f"192.0.2.{n}"] = camera_cloud.CloudCameraStream(f"SERIAL{n}")
    started = time.monotonic()
    await camera_cloud.stop_all()
    assert time.monotonic() - started < 1.5
    assert sorted(stopped) == [f"SERIAL{n}" for n in range(4)]
    assert camera_cloud._streams == {}


async def test_no_stream_starts_after_stop_all(obn):
    """A viewer's request cancelled by the shutdown fell back to the cloud camera and started a probe after the
    others were stopped; the container's end killed it and left its session open on the printer."""
    obn()
    creds = AsyncMock(return_value=("tok", "global"))
    with (
        patch.object(camera_cloud, "_cloud_credentials", creds),
        patch.object(camera_cloud, "_serial_for_ip", AsyncMock(return_value="SERIAL1")),
    ):
        await camera_cloud.stop_all()
        assert await camera_cloud.read_cloud_frame("192.0.2.9", timeout=1) is None
        camera_cloud.start_cloud_stream("192.0.2.9")
        await asyncio.sleep(0.05)
        assert camera_cloud._streams == {} and camera_cloud._kicks == {}
        creds.assert_not_awaited()

        camera_cloud.open_streams()
        try:
            assert await camera_cloud.read_cloud_frame("192.0.2.9", timeout=10) in (JPEG_A, JPEG_B)
        finally:
            await camera_cloud.stop_all()
