"""What a print started on a Prusa itself takes, read from the printer's copy of its file."""

import struct

import httpx
import pytest

from backend.app.services.job_filament import HEAD_BYTES, TAIL_BYTES
from backend.app.services.octoprint.octoprint_client import PrusaLinkClient
from backend.app.services.octoprint.prusalink_file import read_planned_lengths


def _block(kind: int, body: bytes, params: bytes = b"\0\0") -> bytes:
    return struct.pack("<HHI", kind, 0, len(body)) + params + body + b"\0\0\0\0"


BINARY = (
    b"GCDE"
    + struct.pack("<IH", 1, 1)
    + _block(0, b"Producer=PrusaSlicer")
    + _block(3, b"printer_model=MK4S\nfilament used [mm]=2512.5")
    + _block(5, b"p" * 40_000, params=b"\0" * 6)
)
MOVES = b"G1 X1 Y1 E.1\n"


async def _read(content, served: list[int] | None = None) -> dict[int, float]:
    async def body():
        for at in range(0, len(content), 1000):
            if served is not None:
                served.append(at)
            yield content[at : at + 1000]

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body()))) as http:
        return await read_planned_lengths(http, "http://192.0.2.9/usb/CLIP~1.BGC")


async def test_of_a_binary_file_only_the_start_is_read():
    served: list[int] = []
    whole = BINARY + _block(1, MOVES * 200_000)
    assert await _read(whole, served) == {0: 2512.5}
    assert len(served) < 60  # of about 2600


async def test_a_plain_file_says_it_at_its_end():
    tail = b"; filament used [mm] = 0.00, 1234.50\n; filament used [g] = 0.00, 3.68\n"
    assert await _read(MOVES * ((HEAD_BYTES + 3 * TAIL_BYTES) // len(MOVES)) + tail) == {1: 1234.5}
    assert await _read(MOVES * 20 + tail) == {1: 1234.5}


async def test_or_at_its_start_and_then_the_rest_is_left():
    served: list[int] = []
    text = b"; filament used [mm] = 77.0\n" + MOVES * (4 * HEAD_BYTES // len(MOVES))
    assert await _read(text, served) == {0: 77.0}
    assert len(served) < len(text) // 1000


async def test_a_file_that_does_not_say_it():
    assert await _read(MOVES * 30) == {}
    assert await _read(b"") == {}


@pytest.mark.parametrize("status", [401, 404, 500])
async def test_a_printer_that_does_not_give_it(status):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(status))) as http:
        with pytest.raises(httpx.HTTPStatusError):
            await read_planned_lengths(http, "http://192.0.2.9/usb/a.gcode")


async def test_the_end_of_a_print_carries_where_its_file_is():
    now = {"id": 7, "state": "PRINTING", "ref": "/usb/CLIP~1.BGC"}
    ended = []

    def answer(req: httpx.Request):
        if req.url.path == "/api/v1/status":
            job = {"job": {"id": now["id"], "progress": 5}} if now["id"] else {}
            return httpx.Response(200, json={"printer": {"state": now["state"]}, **job})
        if req.url.path == "/api/v1/job":
            refs = {"refs": {"download": now["ref"]}} if now["ref"] else {}
            return httpx.Response(200, json={"id": now["id"], "file": {"name": "CLIP~1.BGC", **refs}})
        return httpx.Response(200, json={"firmware": "9.2.0"})

    printer = PrusaLinkClient("192.0.2.9", serial_number="prusalink:1", api_key="k")
    printer._on_print_complete = lambda d: ended.append(d["printer_file"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        await printer._poll_once(http)
        now.update(id=None, state="FINISHED")
        await printer._poll_once(http)
        assert ended == ["/usb/CLIP~1.BGC"]
        # The next print never carries the file of the one before.
        now.update(id=8, state="PRINTING", ref=None)
        await printer._poll_once(http)
        now.update(id=None, state="STOPPED")
        await printer._poll_once(http)
        assert ended[1] is None


async def test_only_the_printers_own_address_is_asked():
    printer = PrusaLinkClient("192.0.2.9", api_key="k")
    assert await printer.planned_lengths_of("//203.0.113.5/x") == {}
    assert await printer.planned_lengths_of("http://203.0.113.5/x") == {}
