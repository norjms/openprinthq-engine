"""A snapshot skips the RTSP capture when the printer has closed port 322.

With LAN Only Liveview off the H2-series printers close port 322. Each
snapshot used to start ffmpeg against it anyway and log an ERROR before it
took the preview or cloud frame. The capture now checks the port first, as
the live view already does, and goes straight to the fallback.
"""

from unittest.mock import AsyncMock, patch

from backend.app.services import camera as camera_service

JPEG = b"\xff\xd8\xff\xe0" + b"C" * 300 + b"\xff\xd9"


async def test_closed_rtsp_port_goes_straight_to_the_fallback():
    rtsp = AsyncMock(return_value=JPEG)
    fallback = AsyncMock(return_value=JPEG)
    with (
        patch.object(camera_service, "rtsp_port_open", AsyncMock(return_value=False)) as port,
        patch.object(camera_service, "_capture_rtsp_frame_bytes", rtsp),
        patch.object(camera_service, "_capture_fallback_frame_bytes", fallback),
    ):
        frame = await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.30", "code", "H2C", 15)

    assert frame == JPEG
    port.assert_awaited_once_with("192.0.2.30", "H2C", timeout=2.0)
    rtsp.assert_not_awaited()
    fallback.assert_awaited_once()


async def test_open_rtsp_port_still_captures_over_rtsp():
    rtsp = AsyncMock(return_value=JPEG)
    fallback = AsyncMock(return_value=None)
    with (
        patch.object(camera_service, "rtsp_port_open", AsyncMock(return_value=True)),
        patch.object(camera_service, "_capture_rtsp_frame_bytes", rtsp),
        patch.object(camera_service, "_capture_fallback_frame_bytes", fallback),
    ):
        frame = await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.31", "code", "H2D", 15)

    assert frame == JPEG
    rtsp.assert_awaited_once()
    fallback.assert_not_awaited()


async def test_models_without_a_fallback_are_not_probed():
    """A model with no preview or cloud fallback keeps its RTSP capture as before."""
    port = AsyncMock(return_value=False)
    rtsp = AsyncMock(return_value=JPEG)
    with (
        patch.object(camera_service, "supports_preview_frame", return_value=False),
        patch.object(camera_service, "rtsp_port_open", port),
        patch.object(camera_service, "_capture_rtsp_frame_bytes", rtsp),
    ):
        frame = await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.32", "code", "X1C", 15)

    assert frame == JPEG
    port.assert_not_awaited()
    rtsp.assert_awaited_once()
