"""The newest firmware for a Prusa printer, from Prusa's public releases (Buddy boards: MK3.5 and later, MINI, XL, CORE One).

PrusaLink takes G-code only and answers 415 to a firmware file, and only Prusa Connect may send one. So the file has a
link here and goes to the printer on a USB stick.
"""

from __future__ import annotations

import logging
import re
import time

import httpx

logger = logging.getLogger(__name__)

RELEASES = "https://api.github.com/repos/prusa3d/Prusa-Firmware-Buddy/releases?per_page=20"
KEEP_SECONDS = 6 * 3600
HOW = "Copy the file to a USB stick, put it in the printer and restart it. PrusaLink doesn't take firmware."

_kept: tuple[float, list[dict]] | None = None


async def releases() -> list[dict]:
    """Prusa's finished releases, newest version first. Asked every six hours at most, and not again right after a miss."""
    global _kept
    if _kept and time.monotonic() - _kept[0] < KEEP_SECONDS:
        return _kept[1]
    found: list[dict] = []
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            answer = await client.get(RELEASES, headers={"Accept": "application/vnd.github+json"})
            answer.raise_for_status()
            found = [
                r for r in answer.json() if not r.get("prerelease") and not r.get("draft") and _parts(r["tag_name"])
            ]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
        logger.info("Prusa's firmware list can't be read: %s", type(error).__name__)
        # Ten minutes until the next try.
        _kept = (time.monotonic() - KEEP_SECONDS + 600, _kept[1] if _kept else [])
        return _kept[1]
    found.sort(key=lambda r: _parts(r["tag_name"]) or (), reverse=True)
    _kept = (time.monotonic(), found)
    return found


def _parts(version: str | None) -> tuple[int, int, int, int] | None:
    """``9.2.0+1234`` as numbers. A test version (``9.2.0-beta``) comes before the finished one."""
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)(-)?", version or "")
    return (int(m[1]), int(m[2]), int(m[3]), 0 if m[4] else 1) if m else None


def _names(text: str) -> set[str]:
    return {n for n in re.sub(r"[ -]", "", text.upper()).split("_") if n}


def files_for(model: str | None, release: dict) -> list[dict]:
    """The release's files for this model. A MINI has one for each second language."""
    wanted = re.sub(r"[^A-Z0-9.+]", "", (model or "").upper().replace("PRUSA", ""))
    indx = "INDX" in wanted
    wanted = wanted.replace("INDX", "")
    wanted = re.sub(r"(HF|IS|5T)$", "", wanted)
    if not wanted:
        return []
    found = []
    for asset in release.get("assets") or []:
        name, _, _ = str(asset.get("name") or "").partition("_firmware_")
        names = _names(name)
        if asset.get("name", "").endswith(".bbf") and wanted in names and ("INDX" in names) is indx:
            found.append(asset)
    return found


async def check(model: str | None, installed: str | None) -> dict:
    """The answer of the firmware check for one printer."""
    nothing = {
        "latest_version": None,
        "update_available": False,
        "download_url": None,
        "release_notes": None,
        "available_versions": [],
    }
    for release in await releases():
        files = files_for(model, release)
        if not files:
            continue  # a release for other printers
        have, newest = _parts(installed), _parts(release["tag_name"])
        return {
            **nothing,
            "latest_version": release["tag_name"].lstrip("v"),
            "update_available": bool(have and newest and newest > have),
            # Several files: the release's page, where a person picks the language.
            "download_url": files[0].get("browser_download_url") if len(files) == 1 else release.get("html_url"),
            "release_notes": HOW,
        }
    return nothing
