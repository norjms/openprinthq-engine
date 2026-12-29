"""The firmware check of Duet, Elegoo and FlashForge printers (docs/firmware-check.md has every brand).

It reads and compares. Nothing is installed on a printer, and a list hears a printer's model at most.
"""

from __future__ import annotations

import html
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

RRF = "Duet3D/RepRapFirmware"
# The address Elegoo's resin printers ask themselves. It answers with the newest version for a model, or with none.
ELEGOO = "https://mms.chituiot.com/mainboardVersionUpdate/getInfo.do7"
FLASHFORGE = "https://wiki.flashforge.com/en/"
# By the model as FlashForge writes it, without spaces: its page and the name in front of each version there.
FLASHFORGE_PAGES = {
    "ADVENTURER5M": ("adventurer-series/manual/firmware-release-history", r"Adventurer ?5M(?: ?Series)?"),
    "AD5X": ("ad5x/manual/firmware_release_history", r"AD5X"),
    "CREATOR5PRO": ("creator-series/creator-5-series/manual/firmware-release-history", r"Creator ?5 ?Pro"),
    "CREATOR5": ("creator-series/creator-5-series/manual/firmware-release-history", r"Creator ?5"),
}


def _parts(version: str | None) -> tuple[int, int, int, int, str] | None:
    """``V1.4.5``, ``01.05.02`` and ``3.7.0-beta.2+1`` as something that sorts. A test version comes before its finished one."""
    m = re.match(r"v?(\d+)\.(\d+)(?:\.(\d+))?(?:-?(alpha|beta|rc)[.\d]*)?", (version or "").strip(), re.I)
    if not m:
        return None
    return (int(m[1]), int(m[2]), int(m[3] or 0), 0 if m[4] else 1, m[0].lower() if m[4] else "")


def _compared(installed: str | None, newest: str, **more) -> dict:
    have, new = _parts(installed), _parts(newest)
    if not have or not new:
        return answer(FAILED, NOT_TOLD, latest=newest, **more)
    return answer(UPDATE_AVAILABLE if new > have else UP_TO_DATE, latest=newest, **more)


async def duet(client) -> dict:
    """RepRapFirmware's newest finished release that still has a file for this board: 3.7 has none for a Duet 2."""
    installed = getattr(getattr(client, "state", None), "firmware_version", None)
    file = getattr(client, "firmware_file", None)
    if not installed or not file:
        return answer(FAILED, NOT_TOLD)
    found = await github_releases.releases(RRF, 60)
    if found is None:
        return answer(FAILED, "Duet3D's list of versions on GitHub couldn't be read. Try again in ten minutes.")
    fitting = [
        r
        for r in found
        if not r.get("prerelease")
        and _parts(r["tag_name"])
        and any(str(a.get("name") or "").lower() == file.lower() for a in r.get("assets") or [])
    ]
    if not fitting:
        return answer(NO_SOURCE, "Duet3D's list has no version for this board.")
    newest = max(fitting, key=lambda r: _parts(r["tag_name"]) or ())
    return _compared(
        installed,
        newest["tag_name"].lstrip("v"),
        url=newest.get("html_url"),
        notes="Upload the release's zip file on the System page of Duet Web Control.",
    )


async def elegoo(client) -> dict:
    """The newest version Elegoo's own list has for the model the printer says it is."""
    installed = getattr(getattr(client, "state", None), "firmware_version", None)
    machine = getattr(client, "machine_name", None)
    if not installed or not machine:
        return answer(FAILED, NOT_TOLD)
    # Asked as if the printer had no version: with its own the list says "no update" for a model it doesn't know, too.
    told = await github_releases.ask(
        ELEGOO,
        params={"machineType": machine, "machineId": "0", "version": "0.0.0", "lan": "en", "firmwareType": "1"},
    )
    if not isinstance(told, dict) or not told.get("success"):
        return answer(FAILED, "Elegoo's list of versions couldn't be read. Try again in ten minutes.")
    newest = (told.get("data") or {}).get("version")
    if not newest:
        return answer(NO_SOURCE, "Elegoo's list of versions doesn't have this model. Look on the printer's screen.")
    return _compared(installed, str(newest), notes="Update it on the printer's screen.")


async def flashforge(client, model: str | None) -> dict:
    """The release history in FlashForge's wiki."""
    installed = getattr(getattr(client, "state", None), "firmware_version", None)
    said = re.sub(r"[^A-Z0-9]", "", f"{getattr(client, 'machine_type', None) or model or ''}".upper())
    page = next((v for k, v in FLASHFORGE_PAGES.items() if k in said), None)
    if page is None:
        return answer(NO_SOURCE, NO_LIST) if installed or said else answer(FAILED, NOT_TOLD)
    url = FLASHFORGE + page[0]
    told = await github_releases.ask(url, text=True)
    page_text = told if isinstance(told, str) else ""
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page_text)).split())
    # "Adventurer5M Series-5.2.1-2.2.3-20261216": the firmware, what runs the motors, the day.
    found = re.findall(rf"\b{page[1]} ?- ?(\d+\.\d+\.\d+)(?:-\d+\.\d+\.\d+)*-20\d{{6}}\b", text)
    if not found:
        return answer(FAILED, "FlashForge's list of versions couldn't be read. Try again in ten minutes.")
    newest = max(found, key=lambda v: _parts(v) or ())
    return _compared(installed, newest, url=url, notes="Update it on the printer's screen.")
