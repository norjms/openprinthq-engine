"""What a file on a Prusa printer takes, read over PrusaLink (OpenPrintHQ).

PrusaLink names the file it prints and nothing of its filament. The file itself says it: a binary one (.bgcode) in the
metadata before the first G-code, a plain one in the slicer's settings at its start or end. The printer answers every
download with the whole file, a range is ignored (MK4S, firmware 9.2.0), so of a binary file only the start is read and
the connection closed. A plain one has to go by in full; only its two ends are kept.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path

import httpx

from backend.app.services.job_filament import (
    BGCODE_MAGIC,
    HEAD_BYTES,
    TAIL_BYTES,
    bgcode_metadata_end,
    planned_lengths,
)

logger = logging.getLogger(__name__)

TIMEOUT_S = 240.0
_MAX_METADATA_BYTES = 8 * 1024 * 1024
_MAX_FILE_BYTES = 500 * 1024 * 1024


def _lengths_in(data: bytes) -> dict[int, float]:
    with tempfile.NamedTemporaryFile(suffix=".gcode", delete=False) as fh:
        fh.write(data)
        path = Path(fh.name)
    try:
        return planned_lengths(path)
    finally:
        path.unlink(missing_ok=True)


async def read_planned_lengths(client: httpx.AsyncClient, url: str) -> dict[int, float]:
    """Millimeters each tool takes. Empty when the file doesn't say; raises when it can't be read."""
    head, tail, size = bytearray(), bytearray(), 0
    looked_at_head = False
    async with asyncio.timeout(TIMEOUT_S), client.stream("GET", url, follow_redirects=False) as answer:
        answer.raise_for_status()
        if answer.status_code != 200:
            return {}
        async for chunk in answer.aiter_bytes():
            size += len(chunk)
            if len(head) < 4 or head.startswith(BGCODE_MAGIC):
                head += chunk
                if not head.startswith(BGCODE_MAGIC):
                    continue
                if bgcode_metadata_end(head):
                    return await asyncio.to_thread(_lengths_in, bytes(head))
                if size > _MAX_METADATA_BYTES:
                    return {}
                continue
            if len(head) < HEAD_BYTES:
                head += chunk
                continue
            if not looked_at_head:
                looked_at_head = True
                if found := await asyncio.to_thread(_lengths_in, bytes(head)):
                    return found
            if size > _MAX_FILE_BYTES:
                logger.info("A file on a Prusa printer is larger than %s bytes; not read to its end", _MAX_FILE_BYTES)
                return {}
            tail += chunk
            if len(tail) > 2 * TAIL_BYTES:
                del tail[:-TAIL_BYTES]
    # A line cut where the middle was dropped must not run into the one after it.
    gap = b"" if size == len(head) + len(tail) else b"\n"
    return await asyncio.to_thread(_lengths_in, bytes(head) + gap + bytes(tail))
