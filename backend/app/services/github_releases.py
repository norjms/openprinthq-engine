"""The releases of a project on GitHub, for the firmware checks."""

from __future__ import annotations

import logging
import time

import httpx

logger = logging.getLogger(__name__)

API = "https://api.github.com/repos/"
KEEP_SECONDS = 6 * 3600
RETRY_SECONDS = 600

# By address: when it was read or tried, and the answer. None is a try that failed.
_kept: dict[str, tuple[float, object]] = {}


async def read(path: str):
    """GitHub's answer for ``owner/repo/...``, or None when it can't be read.

    Asked every six hours at most, and every ten minutes after a miss. An older answer never stands in for a miss: the
    printer would be called up to date by a list nobody has seen for days.
    """
    kept = _kept.get(path)
    if kept and time.monotonic() - kept[0] < (RETRY_SECONDS if kept[1] is None else KEEP_SECONDS):
        return kept[1]
    found = None
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            told = await client.get(API + path, headers={"Accept": "application/vnd.github+json"})
            told.raise_for_status()
            found = told.json()
    except (httpx.HTTPError, ValueError) as error:
        logger.info("%s on GitHub can't be read: %s", path.split("?")[0], type(error).__name__)
    _kept[path] = (time.monotonic(), found)
    return found


async def releases(repo: str) -> list[dict] | None:
    """The project's releases as GitHub lists them, test versions among them."""
    found = await read(f"{repo}/releases?per_page=20")
    if not isinstance(found, list):
        return None
    return [r for r in found if isinstance(r, dict) and r.get("tag_name") and not r.get("draft")]
