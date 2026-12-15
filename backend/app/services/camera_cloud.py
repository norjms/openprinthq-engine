"""Bambu cloud camera: live video the way Bambu Studio and OrcaSlicer get it.

With LAN Only Liveview off, an H2-series printer closes port 322 and, while it
prints, refuses the port 6000 preview image too. The slicers still show live
video then: they ask Bambu's cloud for a one-time camera URL
(``bambu:///tutk?...``) and open a TUTK session to the printer, directly over
the LAN when they can and through Bambu's relay otherwise.

The engine does the same with Open Bamboo Networking (AGPL-3.0, the openprinthq
fork), shipped in the image under ``OPHQ_OBN_HOME``:

- ``plugin_runner --action camera_url`` loads OBN's networking plugin, signs in
  with the Bambu account the engine already holds (Settings > Bambu account),
  and mints the camera URL for one printer.
- ``tutk_probe --dump -`` opens that URL through OBN's ``libBambuSource`` and
  streams the H.264 samples to stdout.
- ffmpeg decodes the video into JPEGs, at most ``CLOUD_FPS`` a second (key
  frames only when that is 0), which this module keeps as the printer's latest
  frame. The live view streams them as MJPEG (``next_cloud_frame``).

A stream starts on the first frame request and stops after ``IDLE_STOP_S``
without one, so the Cameras page keeps it warm while someone looks at it, and
for five minutes after, so going back to it does not wait for a new stream. The
token and the minted URL never reach a log or argv: the token goes to the
plugin in a 0600 file that is deleted straight after the mint, and the URL goes
to ``tutk_probe`` on stdin.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

OBN_HOME = Path(os.environ.get("OPHQ_OBN_HOME", "/opt/obn"))
DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data")) / "obn-camera"

MINT_TIMEOUT_S = 45
# A stream whose first frame has not come by then is given up, so a probe that hangs cannot hold the printer's
# stream (and every live view waiting on it) for good. On hub02 a new URL's first frame came in 2 to 5 s.
FIRST_FRAME_TIMEOUT_S = 12
# A camera URL is used again for this long after it last gave a frame, when the stream stops and starts again: a
# mint takes 1 to 5 s, the TUTK connect with a saved URL about 1.5 s. On hub02 a URL still worked 15 minutes after its
# mint, and a URL carries no expiry of its own.
URL_REUSE_S = 600
# While a stream gives frames, its URL's saved time moves up this often, so a URL that is still streaming when the
# engine stops counts as fresh for the next engine instead of aging out during a long session.
URL_REFRESH_S = 60
# A saved URL that gives no frame this fast is dropped and the next start mints a new one.
REUSED_URL_FIRST_FRAME_S = 10
FRAME_MAX_AGE_S = 20
# Five minutes: a new stream takes several seconds (the URL mint, then the TUTK session), so stepping away from the
# Cameras page and back finds the stream still running. A running stream costs one ffmpeg decode at CLOUD_FPS.
IDLE_STOP_S = 300
# Pictures a second decoded from the cloud video. Key frames alone came about one a second, which is what made
# the live view look like a slide show; 10 is smooth and costs little on an x86 hub. 0 keeps key frames only,
# for a small arm64 board.
try:
    CLOUD_FPS = max(0, min(30, int(os.environ.get("OPHQ_CLOUD_CAMERA_FPS", "10"))))
except ValueError:
    CLOUD_FPS = 10
FAIL_COOLDOWN_S = 60
# A stream that ends without a single frame still holds one of the printer's few cloud viewer slots for a while.
# Starting another only fills more of them, until Bambu Handy and the slicers report "Over 4 studio/handy are using
# remote access" (on hub02 the H3C was asked 15 times an hour). So after one such stream the cloud camera stays off
# for that printer this long, across engine restarts; a frame from it clears that. 0 turns the block off.
try:
    NO_FRAME_BLOCK_S = max(0, int(os.environ.get("OPHQ_CLOUD_CAMERA_NO_FRAME_BLOCK_S", str(6 * 3600))))
except ValueError:
    NO_FRAME_BLOCK_S = 6 * 3600
_MAX_JPEG = 8_000_000

_JPEG_START = b"\xff\xd8"
_JPEG_END = b"\xff\xd9"

# The plugin's settings for a headless run: cloud allowed, the client name the
# camera mint is accepted under, quiet logs. Written before every mint.
_OBN_CONF = """\
# Written by the OpenPrintHQ engine before each camera mint; edits are replaced.
block_cloud = 0
client_name = BambuStudio
log_level = warn
log_stderr = 1
bambusource_log_level = warn
bambusource_log_stderr = 1
"""


def _paths() -> dict[str, Path]:
    return {
        "plugin": OBN_HOME / "lib" / "libbambu_networking.so",
        "source": OBN_HOME / "lib" / "libBambuSource.so",
        "runner": OBN_HOME / "bin" / "plugin_runner",
        "probe": OBN_HOME / "bin" / "tutk_probe",
    }


def _saved_urls_path() -> Path:
    return DATA_DIR / "camera-urls.json"


def _load_saved_url(serial: str) -> tuple[str, float] | None:
    """The camera URL an earlier engine used for ``serial`` and the seconds since it last gave a frame (the saved
    ``minted`` time, which moves up while the URL streams), while that is under ``URL_REUSE_S``. After an engine
    restart this saves the 1 to 5 s mint before the first cloud frame."""
    try:
        entry = json.loads(_saved_urls_path().read_text()).get(serial)
        url, minted = entry["url"], float(entry["minted"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    age = time.time() - minted
    if not isinstance(url, str) or not url or not 0 <= age < URL_REUSE_S:
        return None
    return url, age


def _save_url(serial: str, url: str | None) -> None:
    """Keep (or with None, forget) the printer's camera URL for the next engine. The URL opens the camera, so the
    file is readable by the engine's user only."""
    path = _saved_urls_path()
    try:
        try:
            saved = json.loads(path.read_text())
            if not isinstance(saved, dict):
                saved = {}
        except (OSError, ValueError):
            saved = {}
        if url is None:
            if saved.pop(serial, None) is None:
                return
        else:
            saved[serial] = {"url": url, "minted": time.time()}
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".camera-urls-")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(saved, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    except OSError as e:
        logger.debug("Cloud camera: could not save the camera URL for %s: %s", serial, e)


def _blocks_path() -> Path:
    return DATA_DIR / "no-frame-blocks.json"


def _load_blocks() -> dict[str, float]:
    """Serial -> the wall-clock time until which its cloud camera stays off, for blocks still in force."""
    try:
        data = json.loads(_blocks_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    now = time.time()
    return {str(k): float(v) for k, v in data.items() if isinstance(v, (int, float)) and v > now}


def _save_blocks(blocks: dict[str, float]) -> None:
    path = _blocks_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(".no-frame-blocks.tmp")
        tmp.write_text(json.dumps(blocks, indent=1, sort_keys=True))
        tmp.replace(path)
    except OSError:
        logger.exception("Cloud camera: could not save the no-frame blocks")


def cloud_blocked_until(serial: str) -> float:
    """The wall-clock time until which the cloud camera is off for this printer, or 0 when it is allowed."""
    return _load_blocks().get(serial, 0.0)


def block_cloud_camera(serial: str, seconds: float | None = None) -> None:
    seconds = NO_FRAME_BLOCK_S if seconds is None else seconds
    if seconds <= 0:
        return
    blocks = _load_blocks()
    blocks[serial] = time.time() + seconds
    _save_blocks(blocks)


def unblock_cloud_camera(serial: str) -> None:
    blocks = _load_blocks()
    if blocks.pop(serial, None) is not None:
        _save_blocks(blocks)
        logger.info("Cloud camera: %s sent a frame; its cloud camera is allowed again", serial)


def cloud_camera_installed() -> bool:
    """True when the OBN camera bundle is in the image."""
    return all(p.exists() for p in _paths().values()) and shutil.which("ffmpeg") is not None


def _country(region: str) -> str:
    return "CN" if region == "china" else "US"


async def mint_camera_url(serial: str, token: str, region: str, timeout: float = MINT_TIMEOUT_S) -> str | None:
    """Ask Bambu's cloud for the printer's camera URL through OBN's plugin.

    Returns the ``bambu:///`` URL, or None when the mint fails.
    """
    paths = _paths()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)
    (DATA_DIR / "obn.conf").write_text(_OBN_CONF)
    work = Path(tempfile.mkdtemp(prefix="mint-", dir=DATA_DIR))
    session_file = work / "session.json"
    url_file = work / "url"
    try:
        fd = os.open(session_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"access_token": token}, f)
        proc = await asyncio.create_subprocess_exec(
            str(paths["runner"]),
            "--action",
            "camera_url",
            "--plugin-path",
            str(paths["plugin"]),
            "--user-info",
            f"@{session_file}",
            "--dev-id",
            serial,
            "--camera-url-out",
            str(url_file),
            "--camera-settle-s",
            "0",
            "--data-dir",
            str(DATA_DIR),
            "--country",
            _country(region),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out = await asyncio.wait_for(_read_until_url(proc, url_file), timeout=timeout)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            logger.warning("Cloud camera: the camera URL request for %s timed out after %ss", serial, timeout)
            return None
        url = url_file.read_text().strip() if url_file.exists() else ""
        if not url.startswith("bambu:///"):
            logger.warning(
                "Cloud camera: no camera URL for %s (plugin_runner exit %s, %s)",
                serial,
                proc.returncode,
                _summarise_runner_events(out),
            )
            return None
        logger.info("Cloud camera: camera URL ready for %s (%s)", serial, url.split("?", 1)[0])
        return url
    finally:
        shutil.rmtree(work, ignore_errors=True)


_reapers: set[asyncio.Task] = set()


async def _read_until_url(proc: asyncio.subprocess.Process, url_file: Path) -> bytes:
    """plugin_runner's output up to its event that the URL file is written, or to its exit.

    The runner keeps its agent up for a while after that before it exits; the URL is ready, so the camera starts at
    once and the runner is reaped in the background.
    """
    assert proc.stdout is not None
    out = bytearray()
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        out.extend(line)
        if b'"camera_url_out"' in line and url_file.exists() and url_file.stat().st_size > 0:
            task = asyncio.create_task(_reap(proc))
            _reapers.add(task)
            task.add_done_callback(_reapers.discard)
            return bytes(out)
    await proc.wait()
    return bytes(out)


async def _reap(proc: asyncio.subprocess.Process, timeout: float = 10.0) -> None:
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


def _summarise_runner_events(stdout: bytes) -> str:
    """The plugin_runner events worth logging: event names and return codes, never URLs or bodies."""
    keep = []
    for line in stdout.decode("utf-8", "replace").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        # plugin_runner names each event under "_kind".
        name = ev.get("_kind") or ev.get("event") or ev.get("type")
        if name in (
            "connect_server",
            "add_subscribe",
            "cert_wait",
            "get_camera_url",
            "get_camera_url_no_callback",
            "fatal",
        ):
            keys = ("rc", "server_ready", "callback", "wait_info", "attempts", "cert_installed", "ms")
            detail = {k: ev[k] for k in keys if k in ev}
            keep.append(f"{name} {detail}" if detail else str(name))
    return "; ".join(keep[-6:]) or "no events"


def ffmpeg_decode_args(fps: int) -> list[str]:
    """ffmpeg's arguments after its name: raw H.264 on stdin to JPEGs on stdout.

    With ``fps`` 0, key frames only (about one a second). Otherwise every frame is decoded and at most ``fps``
    are kept, timed by when they arrive: the raw stream carries no timestamps of its own, and ffmpeg's default
    of 25 a second would make the rate drift with the camera's real one. A small probe lets the first picture
    out within a second instead of after 5 MB of video.
    """
    head = ["-hide_banner", "-loglevel", "error"]
    out = ["-q:v", "5", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"]
    if fps <= 0:
        return [*head, "-skip_frame", "nokey", "-f", "h264", "-i", "pipe:0", "-an", "-fps_mode", "passthrough", *out]
    return [
        *head,
        "-fflags",
        "nobuffer",
        "-flags",
        "low_delay",
        "-probesize",
        "500000",
        "-analyzeduration",
        "500000",
        "-use_wallclock_as_timestamps",
        "1",
        "-f",
        "h264",
        "-i",
        "pipe:0",
        "-an",
        "-vf",
        f"fps={fps}",
        "-fps_mode",
        "passthrough",
        *out,
    ]


def split_jpegs(buffer: bytearray) -> list[bytes]:
    """Take every complete JPEG off the front of ``buffer`` (ffmpeg's image2pipe output)."""
    frames = []
    while True:
        start = buffer.find(_JPEG_START)
        if start < 0:
            buffer.clear()
            return frames
        end = buffer.find(_JPEG_END, start + 2)
        if end < 0:
            if start:
                del buffer[:start]
            if len(buffer) > _MAX_JPEG:
                buffer.clear()
            return frames
        frames.append(bytes(buffer[start : end + 2]))
        del buffer[: end + 2]


class CloudCameraStream:
    """One printer's cloud video, decoded to its latest JPEG."""

    def __init__(self, serial: str) -> None:
        self.serial = serial
        self.latest: bytes | None = None
        self.latest_at = 0.0
        self.last_used = 0.0
        self._new_frame = asyncio.Event()
        self._lock = asyncio.Lock()
        self._probe: asyncio.subprocess.Process | None = None
        self._ffmpeg: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._starter: asyncio.Task | None = None
        self._failed_until = 0.0
        self._url: str | None = None
        self._url_at = 0.0
        # The account token and region of the last start, for a start that follows a stream without frames.
        self._token: str | None = None
        self._region = "global"
        saved = _load_saved_url(serial)
        if saved is not None:
            self._url, self._url_at = saved[0], time.monotonic() - saved[1]
        self._block_logged = 0.0

    @property
    def running(self) -> bool:
        return self._reader is not None and not self._reader.done()

    @property
    def starting(self) -> bool:
        return self._starter is not None and not self._starter.done()

    @property
    def cooling_down(self) -> bool:
        return time.monotonic() < self._failed_until or self.blocked

    @property
    def blocked(self) -> bool:
        """True while a stream that ended without a frame keeps the cloud camera off for this printer."""
        until = cloud_blocked_until(self.serial)
        if until and until != self._block_logged:
            self._block_logged = until
            logger.info(
                "Cloud camera: off for %s until %s, after a stream ended without a frame",
                self.serial,
                time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(until)),
            )
        return bool(until)

    def fresh_frame(self) -> bytes | None:
        if self.latest and time.monotonic() - self.latest_at <= FRAME_MAX_AGE_S:
            return self.latest
        return None

    async def get_frame(self, token: str, region: str, timeout: float) -> bytes | None:
        self.last_used = time.monotonic()
        # Only a running stream's frame: one left by a stream that ended is a still of the past, and serving it
        # kept a dead stream from being started again until it aged out.
        frame = self.fresh_frame() if self.running else None
        if frame:
            return frame
        if not self.running:
            if self.cooling_down:
                return None
            # The start (mint + TUTK connect) can outlast this caller; it keeps
            # going so the next request finds frames.
            if self._starter is None or self._starter.done():
                self._starter = asyncio.create_task(self._start(token, region))
        try:
            await asyncio.wait_for(self._wait_for_frame(), timeout=timeout)
        except TimeoutError:
            return None
        return self.fresh_frame()

    async def next_frame(self, after: float, timeout: float) -> tuple[bytes, float] | None:
        """The first frame newer than ``after`` (a ``latest_at``), or None when none comes within ``timeout``
        or the stream is neither running nor starting. Keeps the stream from stopping as idle."""
        self.last_used = time.monotonic()
        if not (self.running or self.starting):
            return None
        try:
            async with asyncio.timeout(timeout):
                while not (self.latest and self.latest_at > after):
                    self._new_frame.clear()
                    await self._new_frame.wait()
        except TimeoutError:
            return None
        self.last_used = time.monotonic()
        return self.latest, self.latest_at

    async def _wait_for_frame(self) -> None:
        while not self.fresh_frame():
            self._new_frame.clear()
            await self._new_frame.wait()

    async def _start(self, token: str, region: str) -> None:
        async with self._lock:
            if self.running:
                return
            self._token, self._region = token, region
            reused = self._url is not None and time.monotonic() - self._url_at < URL_REUSE_S
            if reused:
                url = self._url
            else:
                url = await mint_camera_url(self.serial, token, region)
                if not url:
                    self._failed_until = time.monotonic() + FAIL_COOLDOWN_S
                    return
                self._url, self._url_at = url, time.monotonic()
                _save_url(self.serial, url)
            assert url is not None
            paths = _paths()
            read_fd, write_fd = os.pipe()
            try:
                self._probe = await asyncio.create_subprocess_exec(
                    str(paths["probe"]),
                    "--url-file",
                    "-",
                    "--lib",
                    str(paths["source"]),
                    "--seconds",
                    "0",
                    "--dump",
                    "-",
                    "--quiet-lib",
                    "--device",
                    self.serial,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=write_fd,
                    stderr=asyncio.subprocess.DEVNULL,
                    env={**os.environ, "OBN_CONFIG_DIR": str(DATA_DIR)},
                )
                self._ffmpeg = await asyncio.create_subprocess_exec(
                    "ffmpeg",
                    *ffmpeg_decode_args(CLOUD_FPS),
                    stdin=read_fd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
            finally:
                os.close(read_fd)
                os.close(write_fd)
            assert self._probe.stdin is not None
            self._probe.stdin.write(url.encode() + b"\n")
            await self._probe.stdin.drain()
            self._probe.stdin.close()
            self._reader = asyncio.create_task(self._read_frames(reused))
            logger.info("Cloud camera: stream started for %s%s", self.serial, " (saved URL)" if reused else "")

    async def _read_frames(self, reused_url: bool = False) -> None:
        assert self._ffmpeg is not None and self._ffmpeg.stdout is not None
        started = time.monotonic()
        first_wait = REUSED_URL_FIRST_FRAME_S if reused_url else FIRST_FRAME_TIMEOUT_S
        got_any = False
        buffer = bytearray()
        try:
            while True:
                if got_any:
                    chunk = await self._ffmpeg.stdout.read(65536)
                else:
                    try:
                        chunk = await asyncio.wait_for(
                            self._ffmpeg.stdout.read(65536), timeout=max(0.0, first_wait - (time.monotonic() - started))
                        )
                    except TimeoutError:
                        break
                if not chunk:
                    break
                buffer.extend(chunk)
                for frame in split_jpegs(buffer):
                    if not got_any:
                        unblock_cloud_camera(self.serial)
                    self.latest = frame
                    self.latest_at = time.monotonic()
                    got_any = True
                    self._new_frame.set()
                if got_any and self._url and self.latest_at - self._url_at >= URL_REFRESH_S:
                    self._url_at = self.latest_at
                    _save_url(self.serial, self._url)
                if time.monotonic() - self.last_used > IDLE_STOP_S:
                    logger.info("Cloud camera: stopping the idle stream for %s", self.serial)
                    break
        finally:
            await self._stop_processes()
            # The stream is over: its last frame no longer stands for the camera, and waiters must wait for the
            # next stream's first frame rather than take it.
            self.latest = None
            self.latest_at = 0.0
            if not got_any:
                # No new mint and no new session now: a stream without a frame still holds one of the printer's
                # cloud viewer slots, so trying again only fills more of them (a saved URL that expired included).
                self._url = None
                _save_url(self.serial, None)
                self._failed_until = time.monotonic() + FAIL_COOLDOWN_S
                block_cloud_camera(self.serial)
                logger.warning(
                    "Cloud camera: the stream for %s ended after %.0fs without a frame; no cloud camera for it for %.1f h",
                    self.serial,
                    time.monotonic() - started,
                    NO_FRAME_BLOCK_S / 3600,
                )

    async def _stop_processes(self) -> None:
        for proc in (self._probe, self._ffmpeg):
            if proc is None or proc.returncode is not None:
                continue
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        self._probe = self._ffmpeg = None

    async def stop(self) -> None:
        for task in (self._starter, self._reader):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self._stop_processes()


_streams: dict[str, CloudCameraStream] = {}

# True from the start of the engine's shutdown: no stream may start after ``stop_all``. A viewer's request that
# the shutdown cancelled fell back to the cloud camera and started a new probe after the others were stopped;
# the container's end then killed it, which left its session open on the printer, and the next engine's
# first H2C stream got no frame for about two minutes.
_closed = False


def open_streams() -> None:
    """Let streams start again, when the engine starts."""
    global _closed
    _closed = False


async def _cloud_credentials() -> tuple[str, str] | None:
    """The engine's Bambu account token and region, or None when nobody is signed in."""
    from sqlalchemy import select

    from backend.app.core.database import async_session
    from backend.app.models.user import User
    from backend.app.services.bambu_cloud_credentials import get_stored_token, is_cloud_token_invalid

    async with async_session() as db:
        token, _email, region = await get_stored_token(db, None)
        user = None
        if not token:
            # With auth on, the sign-in is stored per user: use the first one that has it.
            result = await db.execute(
                select(User).where(User.cloud_token.is_not(None), User.cloud_token != "").order_by(User.id).limit(1)
            )
            user = result.scalars().first()
            if user is None:
                return None
            token, _email, region = await get_stored_token(db, user)
        if not token or await is_cloud_token_invalid(db, user):
            return None
        return token, region


async def _serial_for_ip(ip_address: str) -> str | None:
    from sqlalchemy import select

    from backend.app.core.database import async_session
    from backend.app.models.printer import Printer

    async with async_session() as db:
        result = await db.execute(select(Printer.serial_number).where(Printer.ip_address == ip_address).limit(1))
        return result.scalars().first()


def running_frame(ip_address: str) -> bytes | None:
    """The latest frame of a cloud stream already running for this printer, if any."""
    stream = _streams.get(ip_address)
    if stream is None or not stream.running:
        return None
    stream.last_used = time.monotonic()
    return stream.fresh_frame()


async def read_cloud_frame(ip_address: str, timeout: float = 15.0) -> bytes | None:
    """One JPEG from the printer's cloud camera, starting its stream when needed.

    Returns None when the bundle is missing, nobody is signed in to a Bambu
    account, the printer is unknown, no frame arrives within ``timeout``, or the engine is shutting down.
    """
    if _closed or not cloud_camera_installed():
        return None
    creds = await _cloud_credentials()
    if creds is None:
        logger.info("Cloud camera: no Bambu account signed in; skipping %s", ip_address)
        return None
    serial = await _serial_for_ip(ip_address)
    if not serial:
        return None
    stream = _streams.get(ip_address)
    if stream is None or stream.serial != serial:
        if stream is not None:
            await stream.stop()
        stream = _streams[ip_address] = CloudCameraStream(serial)
    return await stream.get_frame(creds[0], creds[1], timeout)


# The background start of each printer's stream, by IP address, while it runs.
_kicks: dict[str, asyncio.Task] = {}


def start_cloud_stream(ip_address: str) -> None:
    """Start the printer's cloud stream in the background, without waiting for it.

    Called once a picture came another way (the port 6000 preview, about two seconds each), so the next ones
    come from the running stream at once. Does nothing when the bundle is missing, the stream already runs or
    starts, or it failed a moment ago; ``read_cloud_frame`` checks the Bambu sign-in.
    """
    if _closed or not cloud_camera_installed():
        return
    stream = _streams.get(ip_address)
    if stream is not None and (stream.running or stream.starting or stream.cooling_down):
        stream.last_used = time.monotonic()
        return
    kick = _kicks.get(ip_address)
    if kick is not None and not kick.done():
        return
    task = asyncio.create_task(read_cloud_frame(ip_address, timeout=0.01))
    _kicks[ip_address] = task
    task.add_done_callback(lambda t, ip=ip_address: _kicks.pop(ip, None) if _kicks.get(ip) is t else None)


def cloud_stream_pending(ip_address: str) -> bool:
    """True while the printer's cloud stream is being set up or runs, so a frame may still come from it."""
    stream = _streams.get(ip_address)
    if stream is not None and (stream.running or stream.starting):
        return True
    kick = _kicks.get(ip_address)
    return kick is not None and not kick.done()


async def next_cloud_frame(ip_address: str, after: float, timeout: float) -> tuple[bytes, float] | None:
    """The printer's next cloud frame newer than ``after``, with its time, or None when no stream runs or
    starts for it or nothing comes within ``timeout``."""
    stream = _streams.get(ip_address)
    if stream is None:
        return None
    return await stream.next_frame(after, timeout)


async def stop_all() -> None:
    """Stop every printer's stream at once: each probe takes up to 5 s to exit after its TERM, and one after
    another they outlasted the time the installer gives the engine to stop. No stream starts after it."""
    global _closed
    _closed = True
    streams = list(_streams.values())
    _streams.clear()
    await asyncio.gather(*(stream.stop() for stream in streams), return_exceptions=True)
