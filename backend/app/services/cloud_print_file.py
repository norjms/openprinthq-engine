"""The file of a print that was sent through Bambu's cloud.

Bambu Studio, OrcaSlicer, Handy and MakerWorld put a cloud print's 3MF in
Bambu's storage and send the printer a signed address of it, good for about an
hour. The H2 and newer models keep the file on storage FTPS cannot read, so
without it such a print has an archive without a 3MF: no grams, no spool
charged, and nothing to stand in for the file when somebody prints it again
on the printer's screen (``main._archived_3mf_for_repeat``).

The engine reads the same address the printer was given, once, as the print
starts. Only an address in Bambu's own storage is asked, a redirect is not
followed, and the address is never logged or stored: it works for anyone who
has it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import zipfile
from pathlib import Path
from typing import TypeGuard
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 500_000_000
TIMEOUT_S = 120.0
_MAX_NAME_LENGTH = 200

# The buckets slicers upload prints to (or-cloud-upload-prod in us-west-2), and Bambu's own domains.
_HOSTS = re.compile(
    r"(?:[a-z0-9-]*cloud-upload-prod\.s3[.-][a-z0-9-]+\.amazonaws\.com"
    r"|(?:[a-z0-9-]+\.)+(?:bambulab\.com|bambulab\.cn|bblmw\.com))",
    re.IGNORECASE,
)


def is_cloud_print_url(url: object) -> TypeGuard[str]:
    """Whether ``url`` is a file in Bambu's own cloud storage."""
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.username is None
        and port in (None, 443)
        and _HOSTS.fullmatch(parts.hostname or "") is not None
    )


def cloud_print_filename(title: str | None, printer_id: int) -> str:
    """What the archive calls the file: the print's title. The address names it by a number."""
    name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]+', "_", title or "").strip(" .")[:_MAX_NAME_LENGTH]
    name = re.sub(r"(?:\.gcode)?\.3mf$", "", name, flags=re.IGNORECASE)
    return f"{name or f'cloud_print_{printer_id}'}.gcode.3mf"


async def fetch_cloud_print_file(url: str, target: Path, *, client: httpx.AsyncClient | None = None) -> bool:
    """Read the print's 3MF into ``target``. False, and nothing left behind, when that didn't work."""
    if not is_cloud_print_url(url):
        return False
    part = target.with_name(target.name + ".part")
    own = client is None
    client = client or httpx.AsyncClient(timeout=httpx.Timeout(20.0))
    try:
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        async with asyncio.timeout(TIMEOUT_S), client.stream("GET", url, follow_redirects=False) as response:
            if response.status_code != 200:
                logger.info("Bambu's cloud did not give the print's file (HTTP %s)", response.status_code)
                return False
            size = 0
            with open(part, "wb") as out:
                async for chunk in response.aiter_bytes(1 << 20):
                    size += len(chunk)
                    if size > MAX_FILE_BYTES:
                        logger.info("The print's file in Bambu's cloud is larger than %s bytes", MAX_FILE_BYTES)
                        return False
                    await asyncio.to_thread(out.write, chunk)
        if not await asyncio.to_thread(zipfile.is_zipfile, part):
            logger.info("What Bambu's cloud gave for the print is not a 3MF (%s bytes)", size)
            return False
        await asyncio.to_thread(part.replace, target)
        return True
    except (httpx.HTTPError, httpx.InvalidURL, OSError) as e:
        # The type only: the message of an httpx error can carry the signed address. OSError covers the time limit.
        logger.info("Could not read the print's file from Bambu's cloud (%s)", type(e).__name__)
        return False
    finally:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
        if own:
            await client.aclose()
