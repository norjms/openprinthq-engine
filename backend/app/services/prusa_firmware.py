"""The newest firmware for a Prusa printer, from Prusa's public releases.

PrusaLink takes G-code only and answers 415 to a firmware file, and only Prusa Connect may send one. So the file has a
link here and goes to the printer on a USB stick.
"""

from __future__ import annotations

import re

from backend.app.services import github_releases
from backend.app.services.firmware_answer import (
    FAILED,
    NO_LIST,
    NO_SOURCE,
    NOT_TOLD,
    UP_TO_DATE,
    UPDATE_AVAILABLE,
    answer,
)

BUDDY = "prusa3d/Prusa-Firmware-Buddy"
# The boards before them: MK3, MK3S, MK3S+.
MK3 = "prusa3d/Prusa-Firmware"
HOW = "Copy the file to a USB stick, put it in the printer and restart it. PrusaLink doesn't take firmware."
HOW_MK3 = "Send the file to the printer with PrusaSlicer's firmware updater over USB. PrusaLink doesn't take firmware."


async def releases(repo: str) -> list[dict] | None:
    """Prusa's finished releases, newest version first, or None when they can't be read."""
    found = await github_releases.releases(repo)
    if found is None:
        return None
    found = [r for r in found if not r.get("prerelease") and _parts(r["tag_name"])]
    return sorted(found, key=lambda r: _parts(r["tag_name"]) or (), reverse=True)


def _parts(version: str | None) -> tuple[int, int, int, int] | None:
    """``9.2.0+1234`` as numbers. A test version (``9.2.0-beta``) comes before the finished one."""
    # An MK3 writes its build number like a test version's name: ``3.14.1-8237`` is a finished one.
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)(-(?=[A-Za-z]))?", version or "")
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


def mk3_files_for(model: str | None, release: dict) -> list[dict]:
    """The same for an MK3, MK3S or MK3S+: ``MK3S_MK3S+_FW_3.14.1_MULTILANG.hex``."""
    m = re.search(r"MK3S?\+?(?![\w.+])", (model or "").upper())
    if not m:
        return []
    wanted, found = m[0], []
    for asset in release.get("assets") or []:
        name = str(asset.get("name") or "")
        if name.endswith(".hex") and wanted in name.upper().split("_") and not name.upper().startswith("MMU"):
            found.append(asset)
    return found


async def check(model: str | None, installed: str | None) -> dict:
    """The answer of the firmware check for one printer."""
    old_board = bool(re.search(r"MK3S?\+?(?![\w.+])", (model or "").upper()))
    repo, pick, how = (MK3, mk3_files_for, HOW_MK3) if old_board else (BUDDY, files_for, HOW)
    found = await releases(repo)
    if found is None:
        return answer(FAILED, "Prusa's list of versions on GitHub couldn't be read. Try again in ten minutes.")
    for release in found:
        files = pick(model, release)
        if not files:
            continue  # a release for other printers
        have, newest = _parts(installed), _parts(release["tag_name"])
        status = FAILED if not have or not newest else UPDATE_AVAILABLE if newest > have else UP_TO_DATE
        return answer(
            status,
            NOT_TOLD if status == FAILED else None,
            latest=release["tag_name"].lstrip("v"),
            # Several files: the release's page, where a person picks the language.
            url=files[0].get("browser_download_url") if len(files) == 1 else release.get("html_url"),
            notes=how,
        )
    return answer(NO_SOURCE, NO_LIST)
