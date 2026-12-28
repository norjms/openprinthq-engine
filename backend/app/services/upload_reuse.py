"""Not sending a printer the same file twice (OPHQ-91).

Klipper: the file stays in the printer's own store, so it is enough to see that it is still the one that was sent.

Bambu: a finished print's file is taken off the card, because some models start a file they find there when they are
switched on (#374). With ``keep_file_for_next_copy`` it stays only while the very next job of that printer is another
copy and starts by itself; the moment that isn't so anymore, it is deleted. What is kept is written down, so a restart
of the engine in between doesn't forget it.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.print_queue import PrintQueueItem

logger = logging.getLogger(__name__)

SETTING, KEPT_KEY = "keep_file_for_next_copy", "kept_printer_files"
# printer -> (name on the printer, sha256, size, when the printer says it was written)
_ON_KLIPPER: dict[int, tuple[str, str, int, float]] = {}
# printer -> {"path", "sha", "size"}: the last file sent to a Bambu printer
SENT: dict[int, dict] = {}


def digest(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest(), path.stat().st_size


# --- Klipper --------------------------------------------------------------------------------------------------------
def klipper_sent(printer_id: int, name: str, sha: str, meta: dict | None) -> None:
    if meta and meta.get("modified"):
        _ON_KLIPPER[printer_id] = (name, sha, int(meta.get("size") or 0), float(meta["modified"]))
    else:
        _ON_KLIPPER.pop(printer_id, None)


def klipper_has(printer_id: int, name: str, sha: str, size: int, meta: dict | None) -> bool:
    known = _ON_KLIPPER.get(printer_id)
    if not known or not meta or known[:2] != (name, sha):
        return False
    return int(meta.get("size") or -1) == known[2] == size and float(meta.get("modified") or 0) == known[3]


# --- Bambu ----------------------------------------------------------------------------------------------------------
async def _kept(db: AsyncSession) -> dict[str, dict]:
    from backend.app.api.routes.settings import get_setting

    try:
        got = json.loads(await get_setting(db, KEPT_KEY) or "{}")
    except (TypeError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


async def _keep(db: AsyncSession, kept: dict) -> None:
    from backend.app.api.routes.settings import set_setting

    await set_setting(db, KEPT_KEY, json.dumps(kept))
    await db.commit()


def _another_copy(done: PrintQueueItem, nxt: PrintQueueItem | None) -> bool:
    if nxt is None or nxt.manual_start or nxt.scheduled_time or nxt.require_previous_success:
        return False
    same = (nxt.archive_id and nxt.archive_id == done.archive_id) or (
        nxt.library_file_id and nxt.library_file_id == done.library_file_id
    )
    return bool(same) and nxt.plate_id == done.plate_id and bool(nxt.gcode_injection) == bool(done.gcode_injection)


async def _next_for(db: AsyncSession, printer_id: int) -> PrintQueueItem | None:
    return (
        await db.execute(
            select(PrintQueueItem)
            .where(PrintQueueItem.status == "pending", PrintQueueItem.printer_id == printer_id)
            .order_by(PrintQueueItem.priority.desc(), PrintQueueItem.position, PrintQueueItem.id)
            .limit(1)
        )
    ).scalar_one_or_none()


async def keep_after_print(db: AsyncSession, printer_id: int, paths: list[str]) -> bool:
    """Whether the file of the print that just ended stays for the next job. Written down when it does."""
    from backend.app.api.routes.settings import get_setting, setting_is_true

    sent = SENT.get(printer_id)
    if not sent or sent["path"] not in paths or not setting_is_true(await get_setting(db, SETTING)):
        return False
    done = (
        await db.execute(
            select(PrintQueueItem)
            .where(PrintQueueItem.printer_id == printer_id, PrintQueueItem.started_at.is_not(None))
            .order_by(PrintQueueItem.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    # A printer that is switched off after the print would find the file when it comes back on.
    if done is None or done.auto_off_after or not _another_copy(done, await _next_for(db, printer_id)):
        return False
    await _keep(db, {**await _kept(db), str(printer_id): {**sent, "archive_id": done.archive_id, "item_id": done.id}})
    logger.info("Kept %s on printer %s for the next copy", sent["path"], printer_id)
    return True


async def take(db: AsyncSession, printer_id: int, path: str, sha: str, size: int) -> tuple[bool, str | None]:
    """For a job about to be sent: ``(the kept file is this one, an old file to delete)``. Kept no longer after this."""
    kept = await _kept(db)
    mine = kept.pop(str(printer_id), None)
    if mine is None:
        return False, None
    await _keep(db, kept)
    if mine.get("path") == path:
        return mine.get("sha") == sha and mine.get("size") == size, None
    return False, mine.get("path")


async def no_longer_wanted(db: AsyncSession, busy: set[int]) -> list[tuple[int, str]]:
    """Kept files whose next copy was cancelled, held or moved: to be deleted now."""
    out, kept = [], await _kept(db)
    for key, mine in kept.items():
        pid = int(key)
        if pid in busy:
            continue
        done = await db.get(PrintQueueItem, mine.get("item_id") or 0)
        if done is None or not _another_copy(done, await _next_for(db, pid)):
            out.append((pid, mine["path"]))
    return out


async def forget(db: AsyncSession, printer_id: int) -> None:
    kept = await _kept(db)
    if kept.pop(str(printer_id), None) is not None:
        await _keep(db, kept)
