"""The model picture of a Bambu print whose file the engine never had.

A print sent through Bambu's cloud (Bambu Studio, OrcaSlicer, Handy, MakerWorld)
is kept on the printer's own storage on the H2 and newer models, which cannot be
read over FTPS. Its archive is a fallback without a 3MF, so there was no picture
to take from the file: the printer card and the history had none.

Bambu's cloud lists each such print as a task under the same id the printer
reports as ``subtask_id``, with a picture of the plate. This module asks for
that one task with the Bambu account the engine is already signed in to
(read-only) and keeps the picture beside the archive, so it is asked for once
per print and page loads are served from disk.

A picture is only ever added where an archive has none; a 3MF that turns up
later replaces it (``replace_cloud_cover``). The task must be of the printer
the archive is for, so an id another printer or the engine itself minted never
lends its picture.

The picture's address is signed and works for anyone who has it: it is never
logged, stored or returned, and neither is the token.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select, update

from backend.app.core import database
from backend.app.core.config import settings
from backend.app.core.tasks import spawn_background_task
from backend.app.models.archive import PrintArchive
from backend.app.models.print_log import INCLUDE_OPEN_RUNS, PrintLogEntry
from backend.app.models.printer import Printer
from backend.app.services.bambu_cloud import BambuCloudError, BambuCloudService
from backend.app.services.printer_capabilities import is_bambu
from backend.app.utils.archive_paths import archive_dir

logger = logging.getLogger(__name__)

MAX_PICTURE_BYTES = 8_000_000
# After a try that settled nothing (cloud unreachable, no picture yet), this long until the next one, so page
# loads in between are answered without asking again.
RETRY_S = 60
# A print's own tries at its start: the cloud may still be making the picture.
START_RETRIES_S = (RETRY_S + 5, 5 * 60, 30 * 60)
# Between the prints of one pass over the history.
FILL_PAUSE_S = 1.0
# On the extra_data of a finished print the cloud has no picture for: later passes leave it alone.
CHECKED_KEY = "cloud_cover_checked"
_KEPT_ANSWERS = 32


class Outcome(Enum):
    FOUND = "found"
    NONE = "none"  # the account has no such print
    LATER = "later"  # nothing settled: unreachable, refused for now, or the picture is not there yet
    SIGNED_OUT = "signed_out"


@dataclass(frozen=True)
class Cover:
    data: bytes
    media_type: str

    @property
    def suffix(self) -> str:
        return {"image/jpeg": ".jpg", "image/webp": ".webp"}.get(self.media_type, ".png")


@dataclass(frozen=True)
class Answer:
    outcome: Outcome
    cover: Cover | None = None


_LATER = Answer(Outcome.LATER)
_NONE = Answer(Outcome.NONE)

# By (serial, task id). Only settled answers are kept.
_answers: OrderedDict[tuple[str, str], Answer] = OrderedDict()
_retry_after: dict[tuple[str, str], float] = {}
_inflight: dict[tuple[str, str], asyncio.Task[Answer]] = {}


def cloud_task_id(subtask_id: object) -> str | None:
    """``subtask_id`` as a cloud task id, or None for a print that names none ("0" for one started over LAN)."""
    value = str(subtask_id or "").strip()
    return value if value.isascii() and value.isdigit() and len(value) <= 20 and int(value) > 0 else None


def picture_type(data: bytes) -> str | None:
    """The media type of a PNG, JPEG or WebP picture, from its first bytes; None for anything else."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def _download(client: httpx.AsyncClient, url: str) -> Cover | None:
    """The picture at the cloud's signed address, without the account's token and without following it elsewhere."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        return None
    data = bytearray()
    async with client.stream("GET", url, follow_redirects=False) as response:
        if response.status_code != 200:
            return None
        async for chunk in response.aiter_bytes():
            data += chunk
            if len(data) > MAX_PICTURE_BYTES:
                return None
    media_type = picture_type(bytes(data[:16]))
    return Cover(bytes(data), media_type) if media_type else None


async def _ask(serial: str, task_id: str) -> Answer:
    from backend.app.services.camera_cloud import _cloud_credentials

    credentials = await _cloud_credentials()
    if credentials is None:
        return Answer(Outcome.SIGNED_OUT)
    token, region = credentials
    cloud = BambuCloudService(region=region)
    cloud.set_token(token)
    try:
        task = await cloud.get_print_task(task_id)
        if task is None or str(task.get("deviceId") or "").strip().upper() != serial.strip().upper():
            return _NONE
        url = task.get("cover")
        if not isinstance(url, str) or not url:
            return _LATER
        cover = await _download(cloud.http_client, url)
        return Answer(Outcome.FOUND, cover) if cover else _LATER
    except (BambuCloudError, httpx.HTTPError, httpx.InvalidURL) as e:
        # The type only: the message of an httpx error can carry the signed address.
        logger.info("[COVER] Bambu's cloud did not give the picture of print %s (%s)", task_id, type(e).__name__)
        return _LATER
    finally:
        await cloud.close()


async def cloud_cover(serial: str, task_id: str) -> Answer:
    """The cloud's picture of one print, asked for once however many requests want it."""
    key = (serial, task_id)
    if key in _answers:
        _answers.move_to_end(key)
        return _answers[key]
    if _retry_after.get(key, 0.0) > time.monotonic():
        return _LATER
    task = _inflight.get(key)
    if task is None:
        task = spawn_background_task(_ask_and_keep(key), name=f"cloud-cover-{task_id}")
        _inflight[key] = task
    # shield: a page that is closed must not stop the request others wait on.
    return await asyncio.shield(task)


async def _ask_and_keep(key: tuple[str, str]) -> Answer:
    try:
        answer = await _ask(*key)
        if answer.outcome in (Outcome.FOUND, Outcome.NONE):
            _retry_after.pop(key, None)
            _answers[key] = answer
            while len(_answers) > _KEPT_ANSWERS:
                _answers.popitem(last=False)
        elif answer.outcome is Outcome.LATER:
            now = time.monotonic()
            for old in [k for k, until in _retry_after.items() if until <= now]:
                del _retry_after[old]
            _retry_after[key] = now + RETRY_S
        return answer
    finally:
        _inflight.pop(key, None)


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f".{path.name}.part")
    part.write_bytes(data)
    os.replace(part, path)


def _discard(path: Path) -> None:
    path.unlink(missing_ok=True)
    # The folder too when nothing else is in it: rmdir takes only an empty one.
    with contextlib.suppress(OSError):
        path.parent.rmdir()


async def ensure_archive_cover(archive_id: int) -> Answer:
    """Give the archive the cloud's picture of its print if it has none, and say what came of it.

    NONE for an archive that already has a picture and for a print the cloud
    cannot know (not a Bambu printer, no task id).
    """
    async with database.async_session() as db:
        archive = await db.get(PrintArchive, archive_id)
        if archive is None or archive.deleted_at is not None or archive.printer_id is None or archive.thumbnail_path:
            return _NONE
        printer = await db.get(Printer, archive.printer_id)
        task_id = cloud_task_id(archive.subtask_id)
        if printer is None or not is_bambu(printer) or task_id is None:
            return _NONE
        serial, file_path = printer.serial_number, archive.file_path or ""
        folder = archive_dir(archive)

    answer = await cloud_cover(serial, task_id)
    if answer.cover is None:
        return answer

    path = folder / f"cloud_thumbnail{answer.cover.suffix}"  # SEC-PATH-OK: constant name, one of three suffixes
    relative = str(path.relative_to(settings.base_dir))
    await asyncio.to_thread(_write, path, answer.cover.data)
    async with database.async_session() as db:
        # Only if it still has none, and is still the archive the folder was worked out for.
        added = await db.scalar(
            update(PrintArchive)
            .where(
                PrintArchive.id == archive_id,
                PrintArchive.deleted_at.is_(None),
                PrintArchive.thumbnail_path.is_(None),
                PrintArchive.file_path == file_path,
            )
            .values(thumbnail_path=relative)
            .returning(PrintArchive.id)
        )
        if added is not None:
            await db.execute(
                update(PrintLogEntry)
                .where(PrintLogEntry.archive_id == archive_id, PrintLogEntry.thumbnail_path.is_(None))
                .values(thumbnail_path=relative)
                .execution_options(**{INCLUDE_OPEN_RUNS: True})
            )
            await db.commit()
        else:
            kept = await db.scalar(select(PrintArchive.thumbnail_path).where(PrintArchive.id == archive_id))
            if kept != relative:
                await asyncio.to_thread(_discard, path)
            return answer

    logger.info("[COVER] Archive %s: added the model picture from Bambu's cloud", archive_id)
    from backend.app.core.websocket import ws_manager

    await ws_manager.send_archive_updated({"id": archive_id})
    return answer


async def replace_cloud_cover(archive_id: int, old_path: str | None) -> None:
    """The archive got its 3MF, and with it the file's own picture: its runs show that one, and the cloud's goes."""
    if not old_path or not Path(old_path).name.startswith("cloud_thumbnail."):
        return
    async with database.async_session() as db:
        new_path = await db.scalar(select(PrintArchive.thumbnail_path).where(PrintArchive.id == archive_id))
        if not new_path or new_path == old_path:
            return
        await db.execute(
            update(PrintLogEntry)
            .where(PrintLogEntry.archive_id == archive_id, PrintLogEntry.thumbnail_path == old_path)
            .values(thumbnail_path=new_path)
            .execution_options(**{INCLUDE_OPEN_RUNS: True})
        )
        await db.commit()
    old = settings.base_dir / old_path  # SEC-PATH-OK: DB-stored, written by ensure_archive_cover above
    await asyncio.to_thread(_discard, old)


async def _cover_at_start(archive_id: int) -> None:
    for wait in (*START_RETRIES_S, None):
        answer = await ensure_archive_cover(archive_id)
        if answer.outcome is not Outcome.LATER or wait is None:
            return
        await asyncio.sleep(wait)


def add_cover_at_start(archive_id: int) -> None:
    """In the background: the history gets its picture whether or not anyone opens the printer's page."""
    spawn_background_task(_cover_at_start(archive_id), name=f"cloud-cover-archive-{archive_id}")


async def fill_missing_covers(*, recheck: bool = False) -> int:
    """Add the cloud's picture to the prints already in the history that have none; how many were added.

    Finished prints the account does not have are marked and left alone from
    then on, except with ``recheck``: after a sign-in, which may be to another
    account. Stops early while the cloud does not answer.
    """
    async with database.async_session() as db:
        rows = await db.execute(
            select(PrintArchive.id, PrintArchive.subtask_id, PrintArchive.status, PrintArchive.extra_data)
            .where(
                PrintArchive.thumbnail_path.is_(None),
                PrintArchive.deleted_at.is_(None),
                PrintArchive.printer_id.is_not(None),
                PrintArchive.subtask_id.is_not(None),
            )
            .order_by(PrintArchive.id.desc())
        )
        wanted = [
            (archive_id, status)
            for archive_id, subtask_id, status, extra in rows.all()
            if cloud_task_id(subtask_id) and (recheck or not (extra or {}).get(CHECKED_KEY))
        ]
    added = unanswered = 0
    for archive_id, status in wanted:
        answer = await ensure_archive_cover(archive_id)
        if answer.outcome is Outcome.SIGNED_OUT:
            break
        if answer.outcome is Outcome.FOUND:
            added += 1
        unanswered = unanswered + 1 if answer.outcome is Outcome.LATER else 0
        if unanswered >= 3:
            break
        # Not on a running print: its extra_data is still being written elsewhere.
        if answer.outcome is Outcome.NONE and status != "printing":
            await _mark_checked(archive_id)
        await asyncio.sleep(FILL_PAUSE_S)
    if added:
        logger.info("[COVER] Added the model picture from Bambu's cloud to %d print(s) in the history", added)
    return added


async def _mark_checked(archive_id: int) -> None:
    async with database.async_session() as db:
        archive = await db.get(PrintArchive, archive_id)
        if archive is not None and not archive.thumbnail_path:
            archive.extra_data = {**(archive.extra_data or {}), CHECKED_KEY: True}
            await db.commit()


async def _fill_after(delay_s: float, recheck: bool) -> None:
    if delay_s:
        await asyncio.sleep(delay_s)
    if recheck:
        # Answers from the account signed in before.
        _answers.clear()
        _retry_after.clear()
    await fill_missing_covers(recheck=recheck)


def fill_missing_covers_soon(*, delay_s: float = 0.0, recheck: bool = False) -> None:
    spawn_background_task(_fill_after(delay_s, recheck), name="cloud-cover-fill")
