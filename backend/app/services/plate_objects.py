"""The objects on a plate, and leaving some of them out of a job that hasn't started (OPHQ-81, OPHQ-93).

A Bambu printer is told which ones once it prints: its firmware takes that from the second layer on. A Klipper printer
gets it in the file: an ``EXCLUDE_OBJECT NAME=...`` before the first object, so nothing of a left out one is printed.
"""

from __future__ import annotations

import logging
import re
import tempfile
import zipfile
from collections.abc import Iterable
from pathlib import Path

logger = logging.getLogger(__name__)

_DEFINE = re.compile(rb"^EXCLUDE_OBJECT_DEFINE\b.*?\bNAME=(\"[^\"]+\"|\S+)(.*)$")
_CENTER = re.compile(rb"\bCENTER=([-\d.]+),([-\d.]+)")
_START = re.compile(rb"^EXCLUDE_OBJECT_START\b")
MAX_OBJECTS = 64  # what a Bambu printer takes


def _defined(lines: Iterable[bytes]) -> dict[int, dict]:
    """The objects a Klipper G-code names before the first one is printed, numbered from 1."""
    found: dict[int, dict] = {}
    for line in lines:
        if _START.match(line):
            break
        if m := _DEFINE.match(line.strip()):
            raw = m[1].decode("utf-8", "replace").strip('"')
            c = _CENTER.search(m[2])
            found[len(found) + 1] = {
                "name": re.sub(r"_id_\d+_copy_(\d+)$", lambda k: f" ({int(k[1]) + 1})", raw, flags=re.I),
                "gcode_name": raw,
                "x": float(c[1]) if c else None,
                "y": float(c[2]) if c else None,
            }
    return found


def objects_of(path: Path, filename: str, plate_id: int | None = None) -> tuple[dict[int, dict], str | None]:
    """``(objects by number, how)``: how they can be left out is "klipper", "bambu", or None when they can't."""
    if not filename.lower().endswith(".3mf"):
        with open(path, "rb") as f:
            found = _defined(f)
        return found, "klipper" if found else None
    try:
        with zipfile.ZipFile(path) as z:
            plates = {int(m[1]): n for n in z.namelist() if (m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n))}
            name = plates.get(plate_id or 0) or (plates[min(plates)] if plates else None)
            if name:
                with z.open(name) as f:
                    # Bambu's own G-code never has these lines; its start is enough to know.
                    found = _defined(line for _, line in zip(range(200_000), f, strict=False))
                if found:
                    return found, "klipper"
    except (OSError, zipfile.BadZipFile):
        return {}, None
    from backend.app.services.archive import extract_printable_objects_from_archive

    got = extract_printable_objects_from_archive(path, plate_number=plate_id)
    found = got[0] if isinstance(got, tuple) else got
    return found or {}, "bambu" if found else None


def check(ids: list[int] | None, objects: dict[int, dict]) -> list[int] | None:
    """The numbers to leave out as they are stored, or ValueError with what is wrong with them."""
    wanted = sorted(set(ids or []))
    if not wanted:
        return None
    if not objects:
        raise ValueError("This file doesn't say which objects are on its plate, so none can be left out")
    if unknown := [i for i in wanted if i not in objects]:
        raise ValueError(f"The plate has no object {', '.join(map(str, unknown))}")
    if len(wanted) >= len(objects):
        raise ValueError("At least one object has to be printed")
    return wanted


def without(gcode: Path, ids: list[int]) -> Path:
    """A copy of a Klipper G-code that leaves the objects out. The caller deletes it."""
    with open(gcode, "rb") as f:
        objects = _defined(f)
    check(ids, objects)
    names = [objects[i]["gcode_name"] for i in ids]
    added = "".join(f'EXCLUDE_OBJECT NAME="{n}"\n' if " " in n else f"EXCLUDE_OBJECT NAME={n}\n" for n in names)
    with open(gcode, "rb") as src, tempfile.NamedTemporaryFile(suffix=".gcode", delete=False) as out:
        done = False
        for line in src:
            if not done and _START.match(line):
                out.write(added.encode())
                done = True
            out.write(line)
        return Path(out.name)


def source_of(item_or_file) -> tuple[Path, str] | None:
    """Path and name of the file behind a loaded archive or library file."""
    from backend.app.core.config import settings

    if item_or_file is None or not item_or_file.file_path:
        return None
    path = Path(item_or_file.file_path)
    if not path.is_absolute():
        path = settings.base_dir / path  # SEC-PATH-OK: file_path is DB-stored, internally generated
    if not path.is_file():
        return None
    name = item_or_file.filename or path.name
    # A sliced project kept as plain .3mf reads the same way
    return path, name if name.lower().endswith((".3mf", ".gcode")) else path.name


def answer(source: tuple[Path, str] | None, plate_id: int | None, left_out: Iterable[int] = ()) -> dict:
    objects, how = objects_of(source[0], source[1], plate_id) if source else ({}, None)
    out = set(left_out)
    return {
        "can_skip": bool(how) and 1 < len(objects) <= (MAX_OBJECTS if how == "bambu" else 10_000),
        "kind": how,
        "objects": [
            {"id": i, "name": o["name"], "x": o.get("x"), "y": o.get("y"), "skipped": i in out}
            for i, o in objects.items()
        ],
    }


# --- a Bambu printer, while it prints -------------------------------------------------------------------------------
_TRIES: dict[int, tuple[int, int]] = {}  # printer -> (queue item, how often it was told)
MAX_TRIES = 3


async def tell_printer(printer_id: int, client) -> bool:
    """Tell a printing Bambu printer what its queue item leaves out. True when something was sent."""
    from sqlalchemy import select

    from backend.app.core.database import async_session
    from backend.app.models.print_queue import PrintQueueItem

    if not hasattr(client, "skip_objects"):
        return False
    async with async_session() as db:
        item = (
            await db.execute(
                select(PrintQueueItem)
                .where(PrintQueueItem.printer_id == printer_id, PrintQueueItem.status == "printing")
                .order_by(PrintQueueItem.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if item is None or not item.skip_objects:
        return False
    # The printer reports what it left out; what it refused is gone from the list again.
    todo = [i for i in item.skip_objects if i not in (client.state.skipped_objects or [])]
    told = _TRIES.get(printer_id, (0, 0))
    count = told[1] if told[0] == item.id else 0
    if not todo or count >= MAX_TRIES:
        return False
    _TRIES[printer_id] = (item.id, count + 1)
    sent = client.skip_objects(todo)
    logger.info("Queue item %s: printer %s told to leave out objects %s (sent=%s)", item.id, printer_id, todo, sent)
    return bool(sent)


__all__ = ["MAX_OBJECTS", "answer", "check", "objects_of", "source_of", "tell_printer", "without"]
