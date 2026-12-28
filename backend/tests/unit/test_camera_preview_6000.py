"""Preview image over the port 6000 file channel when port 322 gives no frame.

With LAN Only Liveview off, H2-series printers close port 322 and every RTSP
capture fails. The slicers still show a picture by asking the printer's port
6000 file channel for the in-memory JPEG at mem:/26; the capture path now does
the same as a fallback. These tests run the wire exchange against a local fake
printer (plain TCP instead of TLS) and check the fallback wiring.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.services import camera as camera_service

JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 200 + b"\xff\xd9"


def _frame(body: bytes, magic: int = 0x0102013F) -> bytes:
    return struct.pack("<IIII", len(body), magic, 0, 0) + body


def _answer(obj: dict, binary: bytes = b"") -> bytes:
    text = json.dumps(obj, separators=(",", ":")).encode()
    return _frame(text + (b"\n\n" + binary if binary else b""))


def _download_frames(image: bytes, md5: str | None = None, chunk: int = 20480) -> list[bytes]:
    out = [
        _answer(
            {
                "cmdtype": 4,
                "result": 1,
                "reply": {"mem_dl_param_size": 12, "offset": 0, "size": 0, "total": len(image)},
            },
            b'{"result":0}',
        )
    ]
    pieces = [image[i : i + chunk] for i in range(0, len(image), chunk)]
    for n, piece in enumerate(pieces):
        last = n == len(pieces) - 1
        reply = {"offset": n * chunk, "size": len(piece), "total": len(image)}
        if last:
            reply["file_md5"] = md5 or hashlib.md5(image).hexdigest()
        out.append(_answer({"cmdtype": 4, "frag_id": n, "result": 0 if last else 1, "reply": reply}, piece))
    return out


async def _read_request(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    header = await reader.readexactly(16)
    size, magic = struct.unpack_from("<II", header)
    return magic, await reader.readexactly(size)


class _FakePrinter:
    """A port 6000 file channel that records what it was asked and answers from a script."""

    def __init__(self, download_answer: list[bytes], access_code: str = "12345678") -> None:
        self.download_answer = download_answer
        self.access_code = access_code
        self.requests: list[tuple[int, bytes]] = []
        self.server: asyncio.Server | None = None
        self.port = 0

    async def __aenter__(self) -> _FakePrinter:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            login = await _read_request(reader)
            self.requests.append(login)
            writer.write(_frame(b"\x00\x00\x00\x00", magic=0x0101013F))
            setup = await _read_request(reader)
            self.requests.append(setup)
            writer.write(_answer({"mtype": 12291, "sequence": 0, "result": 0, "reply": {}}))
            download = await _read_request(reader)
            self.requests.append(download)
            for part in self.download_answer:
                writer.write(part)
            await writer.drain()
            await reader.read()  # until the client closes
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()


@pytest.fixture
def plain_tcp(monkeypatch):
    """Talk plain TCP to the fake printer: no TLS context, port from the fake."""
    monkeypatch.setattr(camera_service, "_create_ssl_context", lambda: None)


async def _fetch(fake: _FakePrinter, code: str = "12345678") -> bytes | None:
    with patch.object(camera_service, "PREVIEW_PORT", fake.port):
        return await camera_service.read_preview_frame("127.0.0.1", code, timeout=5)


async def test_preview_frame_reassembles_jpeg_and_skips_param_blob(plain_tcp):
    async with _FakePrinter(_download_frames(JPEG)) as fake:
        image = await _fetch(fake)

    assert image == JPEG
    login_magic, login = fake.requests[0]
    assert login_magic == 0x0101013F
    assert login == b"bblp\x00\x00\x00\x0012345678"
    _, download = fake.requests[2]
    req = json.loads(download)
    assert req["cmdtype"] == 4
    assert req["req"] == {"path": "mem:/26", "offset": 0}


async def test_preview_frame_refused_while_printing_returns_none(plain_tcp):
    async with _FakePrinter([_answer({"cmdtype": 4, "result": 27, "sequence": 1})]) as fake:
        assert await _fetch(fake) is None


async def test_preview_that_never_starts_sending_gives_up_quickly_and_is_left_alone_for_a_while(plain_tcp):
    # An H2C takes the login and the setup but never answers the download request.
    camera_service._preview_refused_until.clear()
    camera_service._preview_silent.clear()
    async with _FakePrinter([]) as fake:
        with (
            patch.object(camera_service, "PREVIEW_FIRST_REPLY_S", 0.2),
            patch.object(camera_service, "PREVIEW_PORT", fake.port),
        ):
            loop = asyncio.get_running_loop()
            started = loop.time()
            assert await camera_service.preview_frame_if_allowed("127.0.0.1", "12345678", timeout=5) is None
            assert loop.time() - started < 2
    left = camera_service._preview_refused_until["127.0.0.1"] - loop.time()
    assert left > camera_service.PREVIEW_RETRY_AFTER_S  # the long back-off, not the one after a refusal
    assert "127.0.0.1" not in camera_service._preview_silent
    camera_service._preview_refused_until.clear()


async def test_preview_frame_md5_mismatch_returns_none(plain_tcp):
    async with _FakePrinter(_download_frames(JPEG, md5="0" * 32)) as fake:
        assert await _fetch(fake) is None


async def test_preview_frame_not_jpeg_returns_none(plain_tcp):
    async with _FakePrinter(_download_frames(b"not a jpeg at all" * 10)) as fake:
        assert await _fetch(fake) is None


async def test_preview_frame_closed_port_returns_none(plain_tcp):
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    with patch.object(camera_service, "PREVIEW_PORT", port):
        assert await camera_service.read_preview_frame("127.0.0.1", "12345678", timeout=2) is None


async def test_rtsp_failure_falls_back_to_preview_for_h2_models():
    rtsp = AsyncMock(return_value=None)
    preview = AsyncMock(return_value=JPEG)
    with (
        patch.object(camera_service, "rtsp_port_open", AsyncMock(return_value=True)),
        patch.object(camera_service, "_capture_rtsp_frame_bytes", rtsp),
        patch.object(camera_service, "read_preview_frame", preview),
    ):
        frame = await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.5", "code", "H2D", 15)

    assert frame == JPEG
    rtsp.assert_awaited_once()
    preview.assert_awaited_once_with("192.0.2.5", "code", timeout=10.0)


async def test_rtsp_frame_wins_without_touching_port_6000():
    rtsp = AsyncMock(return_value=JPEG)
    preview = AsyncMock(return_value=b"other")
    with (
        patch.object(camera_service, "rtsp_port_open", AsyncMock(return_value=True)),
        patch.object(camera_service, "_capture_rtsp_frame_bytes", rtsp),
        patch.object(camera_service, "read_preview_frame", preview),
    ):
        frame = await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.5", "code", "H2C", 15)

    assert frame == JPEG
    preview.assert_not_awaited()


async def test_chamber_image_models_never_use_the_preview_path():
    chamber = AsyncMock(return_value=None)
    preview = AsyncMock(return_value=JPEG)
    with (
        patch.object(camera_service, "read_chamber_image_frame", chamber),
        patch.object(camera_service, "read_preview_frame", preview),
    ):
        frame = await camera_service._capture_camera_frame_bytes_uncoalesced("192.0.2.5", "code", "P1S", 15)

    assert frame is None
    preview.assert_not_awaited()
