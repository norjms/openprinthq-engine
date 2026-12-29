"""The firmware check of Klipper printers: Moonraker's update manager, and the Snapmaker U1, which has none.

It reads and compares. Nothing is installed on a printer.
"""

from __future__ import annotations

import logging
import re

import httpx

from backend.app.services import github_releases
from backend.app.services.firmware_answer import (
    FAILED,
    NEWER_DEVELOP,
    NO_SOURCE,
    UP_TO_DATE,
    UPDATE_AVAILABLE,
    answer,
)

logger = logging.getLogger(__name__)

PAXX = "paxx12/SnapmakerU1-Extended-Firmware"
PAXX_UNREAD = "The list of paxx12's firmware on GitHub couldn't be read. Try again in ten minutes."


async def check(printer, installed: str | None) -> dict:
    """The answer for one printer. *installed* is Klipper's ``software_version``."""
    if "paxx12" in (installed or "").lower():
        return await paxx(installed or "")
    return await update_manager(printer)


async def paxx(installed: str) -> dict:
    """paxx12's firmware for the Snapmaker U1: ``2.1.2-paxx12-25``, or ``2.2.0-paxx12-develop-7a94b56`` for a build of the
    newest code."""
    develop = re.search(r"paxx12-develop-([0-9a-f]{7,40})\b", installed, re.I)
    number = re.search(r"paxx12-(\d+)\b", installed, re.I)
    if not develop and not number:
        return answer(FAILED, "This version of paxx12's firmware has a name the check doesn't know.")
    found = await github_releases.releases(PAXX)
    if found is None:
        return answer(FAILED, PAXX_UNREAD)

    if number:
        finished = []
        for r in found:
            m = re.search(r"paxx12-(\d+)$", r["tag_name"])
            if m and not r.get("prerelease"):
                finished.append((int(m[1]), r))
        if not finished:
            return answer(FAILED, PAXX_UNREAD)
        newest, release = max(finished, key=lambda x: x[0])
        return answer(
            UPDATE_AVAILABLE if newest > int(number[1]) else UP_TO_DATE,
            latest=release["tag_name"].lstrip("v"),
            url=release.get("html_url"),
        )

    rolling = next((r for r in found if r["tag_name"] == "rolling"), None)
    name = re.search(r"v?(\S*paxx12-develop-([0-9a-f]{7,40}))\b", (rolling or {}).get("name") or "", re.I)
    if not rolling or not name or not develop:
        return answer(FAILED, PAXX_UNREAD)
    have, newest = develop[1].lower(), name[2].lower()
    if have.startswith(newest) or newest.startswith(have):
        return answer(UP_TO_DATE, latest=name[1], url=rolling.get("html_url"))
    # Other code is not yet newer code: the printer can have a build that isn't out.
    way = await github_releases.read(f"{PAXX}/compare/{have}...{newest}")
    status = way.get("status") if isinstance(way, dict) else None
    if status == "ahead":
        return answer(NEWER_DEVELOP, latest=name[1], url=rolling.get("html_url"))
    if status in ("behind", "identical"):
        return answer(UP_TO_DATE, latest=name[1], url=rolling.get("html_url"))
    return answer(FAILED, "The printer's build couldn't be compared with the newest one on GitHub.", latest=name[1])


async def update_manager(printer) -> dict:
    url = f"http://{printer.ip_address}:{printer.moonraker_port or 7125}/machine/update/status"
    headers = {}
    if getattr(printer, "moonraker_api_key", None):
        headers["X-Api-Key"] = printer.moonraker_api_key
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            told = await client.get(url, params={"refresh": "false"}, headers=headers)
            if told.status_code == 404:
                return _no_update_manager(printer)
            told.raise_for_status()
            result = told.json()["result"]
            parts = result.get("version_info") or {k: v for k, v in result.items() if isinstance(v, dict)}
    except httpx.HTTPStatusError as error:
        logger.info("Moonraker firmware check of printer %s: %s", printer.id, error.response.status_code)
        if error.response.status_code in (401, 403):
            return answer(FAILED, "The printer's Moonraker wants an API key, or refused the one it was given.")
        return answer(FAILED, "The printer's Moonraker answered with an error.")
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        logger.info("Moonraker firmware check of printer %s: %s", printer.id, type(error).__name__)
        return answer(FAILED, "The printer didn't answer.")
    except (ValueError, KeyError, TypeError, AttributeError):
        return answer(FAILED, "The printer's Moonraker gave an answer that can't be read.")

    outdated, unread, compared = [], [], 0
    for name, part in parts.items():
        if not isinstance(part, dict):
            continue
        if name == "system":
            if part.get("package_count"):
                outdated.append(f"system ({part['package_count']} pkg)")
            continue
        have, newest = part.get("version"), part.get("remote_version")
        if have is None and newest is None:
            continue
        if have in (None, "", "?") or newest in (None, "", "?"):
            unread.append(str(name))
            continue
        compared += 1
        if str(have) != str(newest):
            outdated.append(f"{name} → {newest}")
    if outdated:
        return answer(
            UPDATE_AVAILABLE, latest=", ".join(outdated), notes="Update via Mainsail/Fluidd → Update Manager."
        )
    if unread:
        return answer(FAILED, f"Moonraker couldn't read the versions of {', '.join(unread)}.")
    if not compared:
        return answer(FAILED, "Moonraker's update manager hasn't compared anything yet.")
    return answer(UP_TO_DATE)


def _no_update_manager(printer) -> dict:
    model = re.sub(r"[ _-]", "", f"{printer.model or ''} {printer.name or ''}".upper())
    if "SNAPMAKER" in model or re.search(r"\bU1", model):
        # https://id.snapmaker.com/api/device/firmware/latest answers "Missing authorization" (December 2026).
        return answer(
            NO_SOURCE, "Snapmaker shows its list of versions only to its own printers. Look on the printer's screen."
        )
    return answer(NO_SOURCE, "This printer's Moonraker has no update manager.")
