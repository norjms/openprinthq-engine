"""The public lists of versions the firmware checks read: a project's releases on GitHub, and other pages."""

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


async def ask(url: str, *, params: dict | None = None, text: bool = False, key: str | None = None):
    """What a public list of versions answers, or None when it can't be read.

    Asked every six hours at most, and every ten minutes after a miss. An older answer never stands in for a miss: the
    printer would be called up to date by a list nobody has seen for days.
    """
    key = key or str(httpx.URL(url, params=params or {}))
    kept = _kept.get(key)
    if kept and time.monotonic() - kept[0] < (RETRY_SECONDS if kept[1] is None else KEEP_SECONDS):
        return kept[1]
    found = None
    headers = {"Accept": "application/vnd.github+json"} if url.startswith(API) else {}
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            told = await client.get(url, params=params, headers=headers)
            told.raise_for_status()
            found = told.text if text else told.json()
    except (httpx.HTTPError, ValueError) as error:
        logger.info("%s can't be read: %s", url.split("?")[0], type(error).__name__)
    _kept[key] = (time.monotonic(), found)
    return found


async def read(path: str):
    """GitHub's answer for ``owner/repo/...``, or None when it can't be read."""
    return await ask(API + path, key=path)


async def releases(repo: str, count: int = 20) -> list[dict] | None:
    """The project's releases as GitHub lists them, test versions among them."""
    found = await read(f"{repo}/releases?per_page={count}")
    if not isinstance(found, list):
        return None
    return [r for r in found if isinstance(r, dict) and r.get("tag_name") and not r.get("draft")]
