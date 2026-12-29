"""What a firmware check can say about one printer.

"No update found" is not an answer: a healthy printer and a check that failed both come to that. So every check says which it is.
"""

from __future__ import annotations

UP_TO_DATE = "up_to_date"  # compared with the newest version, and the same or newer
UPDATE_AVAILABLE = "update_available"
# A newer build of firmware that changes with every commit. Said, but not counted as an update.
NEWER_DEVELOP = "newer_develop_build"
FAILED = "failed"  # there is a list, and it or the printer couldn't be read
NO_SOURCE = "no_source"  # nobody publishes a list this can read
OFF = "off"  # the setting "Check printer firmware"


def answer(
    status: str,
    reason: str | None = None,
    *,
    latest: str | None = None,
    url: str | None = None,
    notes: str | None = None,
) -> dict:
    return {
        "status": status,
        "reason": reason,
        "latest_version": latest,
        "update_available": status == UPDATE_AVAILABLE,
        "download_url": url,
        "release_notes": notes,
        "available_versions": [],
    }


NOT_TOLD = "The printer hasn't told its version yet."
NO_LIST = "There is no list of versions for this printer that OpenPrintHQ can read."
