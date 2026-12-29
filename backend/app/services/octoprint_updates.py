"""OctoPrint's own updater. It knows OctoPrint and its plugins, never the printer's firmware."""

from __future__ import annotations

import logging

import httpx

from backend.app.services.firmware_answer import FAILED, UP_TO_DATE, UPDATE_AVAILABLE, answer
from backend.app.services.octoprint.octoprint_client import OctoPrintClient

logger = logging.getLogger(__name__)

ABOUT = "This is OctoPrint and its plugins. OctoPrint doesn't tell the printer's own firmware."


async def check(client) -> dict:
    """Ask the OctoPrint that *client*, the printer's connection, talks to."""
    if not isinstance(client, OctoPrintClient):
        return answer(FAILED, "OctoPrint isn't connected.")
    try:
        async with httpx.AsyncClient(timeout=15.0, headers=client._headers(), verify=False) as http:  # nosec B501
            told = await http.get(f"{client.base_url}/plugin/softwareupdate/check")
            if told.status_code in (401, 403):
                return answer(FAILED, "OctoPrint's key may not look for updates.")
            told.raise_for_status()
            parts = told.json()["information"]
            outdated, unread = [], []
            for key, part in parts.items():
                name = part.get("displayName") or key
                if part.get("updateAvailable"):
                    newest = ((part.get("information") or {}).get("remote") or {}).get("value")
                    outdated.append(f"{name} → {newest}" if newest else name)
                elif part.get("error"):
                    unread.append(name)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
        logger.info("OctoPrint's updater can't be read: %s", type(error).__name__)
        return answer(FAILED, "OctoPrint's updater couldn't be read.")
    if outdated:
        return answer(
            UPDATE_AVAILABLE,
            ABOUT,
            latest=", ".join(outdated),
            notes="Update in OctoPrint's settings, Software Update.",
        )
    if unread or not parts:
        return answer(FAILED, f"OctoPrint couldn't check {', '.join(unread) or 'anything'}.")
    return answer(UP_TO_DATE, ABOUT)
