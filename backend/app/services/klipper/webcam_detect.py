"""Pick the camera source for a Klipper printer from what it really serves.

Moonraker lists a printer's webcams with a ``stream_url`` and a
``snapshot_url``, but the stream URL is whatever the web UI plays, which is not
always MJPEG. A Snapmaker U1 on Paxx firmware lists the service
``webrtc-camerastreamer`` with ``/webcam/webrtc`` (a WebRTC player page) while
the same camera server sends MJPEG at ``/webcam/stream.mjpg``. Saving the
listed URL as an MJPEG camera left the printer with no picture.

So the stream is chosen by asking the printer: the listed URL and the usual
MJPEG addresses beside the stream and snapshot URLs are tried in turn, and the
first that answers ``multipart/x-mixed-replace`` wins. Without one the snapshot
URL is polled, and without that the still a stock U1 keeps in Moonraker's
camera root (``camera/monitor.jpg``). A printer already on that last fallback
moves to the stream once one answers (``upgrade_monitor_fallback``), so a
firmware update that adds a camera stream needs nothing from the user.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import httpx

from backend.app.services.klipper import moonraker_files

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 4.0

# Moonraker webcam services whose stream_url is a player page or another
# format, never MJPEG. A listed URL of one of these is only kept when a probe
# says it is MJPEG after all.
NON_MJPEG_SERVICES = frozenset(
    {
        "webrtc-camerastreamer",
        "webrtc-go2rtc",
        "webrtc-mediamtx",
        "webrtc-janus",
        "hlsstream",
        "jmuxer-stream",
        "iframe",
    }
)


@dataclass(frozen=True)
class CameraChoice:
    """A camera source for the printer's external camera columns."""

    url: str
    camera_type: str  # "mjpeg" or "snapshot"
    snapshot_url: str | None = None


def _sibling(url: str, name: str, query: str = "") -> str:
    """``url`` with its last path segment replaced by ``name`` (and ``query``)."""
    parts = urlsplit(url)
    path = parts.path or "/"
    directory = path[: path.rfind("/") + 1]
    return urlunsplit((parts.scheme, parts.netloc, directory + name, query, ""))


def stream_candidates(stream_url: str | None, snapshot_url: str | None) -> list[str]:
    """The URLs worth trying as an MJPEG stream, most likely first.

    The listed stream URL, then the snapshot URL turned into a stream (mjpg-
    streamer's ``?action=snapshot`` to ``?action=stream``), then the names the
    common camera servers use beside the snapshot and stream URLs:
    ``stream.mjpg`` (Paxx v4l2-mpp), ``stream`` (camera-streamer) and
    ``?action=stream`` (mjpg-streamer, ustreamer).
    """
    out: list[str] = []
    if stream_url:
        out.append(stream_url)
    for base in (snapshot_url, stream_url):
        if not base:
            continue
        if "action=snapshot" in urlsplit(base).query:
            out.append(base.replace("action=snapshot", "action=stream"))
        out.append(_sibling(base, "stream.mjpg"))
        out.append(_sibling(base, "stream"))
        out.append(_sibling(base, "", "action=stream"))
    seen: set[str] = set()
    return [u for u in out if not (u in seen or seen.add(u))]


async def _answers(client: httpx.AsyncClient, url: str, content_prefix: str) -> bool:
    """Whether ``url`` answers 200 with a content type starting ``content_prefix``.

    Reads the headers only, so probing a live stream costs one connection.
    """
    try:
        async with client.stream("GET", url) as resp:
            content_type = resp.headers.get("content-type", "").lower()
            return resp.status_code == 200 and content_type.startswith(content_prefix)
    except (httpx.HTTPError, OSError) as exc:
        logger.debug("camera probe %s failed: %s", url, exc)
        return False


async def is_mjpeg_stream(client: httpx.AsyncClient, url: str) -> bool:
    return await _answers(client, url, "multipart/x-mixed-replace")


async def is_image(client: httpx.AsyncClient, url: str) -> bool:
    return await _answers(client, url, "image/")


async def detect_camera(
    ip_address: str,
    port: int,
    *,
    api_key: str | None = None,
    webcams: list[dict] | None = None,
) -> CameraChoice | None:
    """The best camera source the printer serves, or None. Never raises.

    ``webcams`` is Moonraker's webcam list when the caller has it already.
    """
    if webcams is None:
        try:
            webcams = await moonraker_files.get_webcams(ip_address, port, api_key=api_key)
        except Exception as exc:  # noqa: BLE001 - detection is best effort
            logger.debug("[%s] webcam list failed: %s", ip_address, exc)
            webcams = []
    cams = [c for c in webcams or [] if isinstance(c, dict) and c.get("enabled", True) is not False]

    snapshot_choice: CameraChoice | None = None
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS, follow_redirects=False) as client:
        for cam in cams:
            stream = moonraker_files.absolutise_webcam_url(ip_address, cam.get("stream_url"))
            snap = moonraker_files.absolutise_webcam_url(ip_address, cam.get("snapshot_url"))
            snap_ok = bool(snap) and await is_image(client, snap)
            for url in stream_candidates(stream, snap):
                if await is_mjpeg_stream(client, url):
                    return CameraChoice(url, "mjpeg", snap if snap_ok else None)
            if snap and snap_ok and snapshot_choice is None:
                snapshot_choice = CameraChoice(snap, "snapshot")
    if snapshot_choice is not None:
        return snapshot_choice

    monitor = await moonraker_files.get_monitor_snapshot_url(ip_address, port)
    if monitor:
        return CameraChoice(monitor, "snapshot")

    # Nothing answered (the printer may be off). Keep a listed MJPEG-style
    # stream so the camera works once it is back, as before; a player page
    # would never work, so it is not saved.
    for cam in cams:
        if str(cam.get("service") or "").lower() in NON_MJPEG_SERVICES:
            continue
        stream = moonraker_files.absolutise_webcam_url(ip_address, cam.get("stream_url"))
        if stream:
            snap = moonraker_files.absolutise_webcam_url(ip_address, cam.get("snapshot_url"))
            return CameraChoice(stream, "mjpeg", snap)
    return None


def on_monitor_fallback(printer) -> bool:
    """Whether the printer's camera is the auto-detected camera/monitor.jpg still."""
    return bool(
        printer.connection_type == "klipper"
        and printer.external_camera_enabled
        and (printer.external_camera_type or "") == "snapshot"
        and (printer.external_camera_url or "").endswith(moonraker_files.MONITOR_SNAPSHOT_PATH)
    )


async def upgrade_monitor_fallback(printer_id: int) -> bool:
    """Move a printer on the monitor.jpg still to a live stream once it has one.

    Only that fallback is touched, so a camera someone set by hand stays as it
    is. Returns True when the camera was changed. Never raises.
    """
    from backend.app.core.database import async_session
    from backend.app.models.printer import Printer

    try:
        async with async_session() as db:
            printer = await db.get(Printer, printer_id)
            if printer is None or not on_monitor_fallback(printer):
                return False
            choice = await detect_camera(
                printer.ip_address, printer.moonraker_port or 7125, api_key=printer.moonraker_api_key
            )
            if choice is None or choice.camera_type != "mjpeg":
                return False
            # Read again: someone may have changed the camera while we probed.
            await db.refresh(printer)
            if not on_monitor_fallback(printer):
                return False
            printer.external_camera_url = choice.url
            printer.external_camera_type = choice.camera_type
            printer.external_camera_snapshot_url = choice.snapshot_url
            await db.commit()
    except Exception:  # noqa: BLE001 - never break a printer connection over this
        logger.warning("Camera upgrade check failed for printer %s", printer_id, exc_info=True)
        return False
    logger.info("Printer %s camera moved from the monitor still to its live stream", printer_id)
    return True
