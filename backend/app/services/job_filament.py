"""What each toolhead of an external printer used in a job the hub sent (OpenPrintHQ).

A Klipper printer reports one extruded length for the whole job, and PrusaLink and OctoPrint report none. The sliced file
says how much each of its tools takes, so with the two together a job can be charged to every spool that fed it:

* the printer reports a length: that length, divided as the file divides it. For a job that ended early the file is read
  up to that length, because a color that only comes at the top was not used yet;
* it reports none: the file's own figures, and for a job that ended early the part of them the progress stands for.

A job from the hub's queue has its file here. For one started elsewhere, on the printer or from a slicer, the printer is
asked: Moonraker and OctoPrint read a file's filament per tool, and a Duet counts what it fed (``outside_job_lengths``).
PrusaLink says only which file it printed, so the figures are read from the printer's copy of it when the print is over.
The file's tools are not always the toolheads: a project with eight filaments prints on a Snapmaker U1's four through the
map the job was sent with.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import struct
import zlib
from pathlib import Path

from sqlalchemy import select

from backend.app.services import plate_gcode
from backend.app.services.gcode_filaments import parse_config_lines

logger = logging.getLogger(__name__)

HEAD_BYTES = 128 * 1024
TAIL_BYTES = 512 * 1024
_MM_KEY = "filament used [mm]"

BGCODE_MAGIC = b"GCDE"
_BGCODE_GCODE_BLOCK = 1
_BGCODE_THUMBNAIL_BLOCK = 5
_BGCODE_MAX_METADATA = 4 * 1024 * 1024

_TOOL = re.compile(rb"^T(\d{1,2})(?:\s|;|$)")
_E = re.compile(rb"\sE(-?(?:\d+\.?\d*|\.\d+))")


def _lengths(value: str | None) -> dict[int, float]:
    out: dict[int, float] = {}
    for tool, text in enumerate(re.split(r"[;,]", value or "")):
        try:
            mm = float(text)
        except ValueError:
            continue
        if mm > 0:
            out[tool] = mm
    return out


def bgcode_metadata_end(data: bytes | bytearray) -> bool:
    """Whether the start of a binary G-code file holds all the metadata: it reaches the first G-code block."""
    if len(data) < 10 or data[:4] != BGCODE_MAGIC:
        return False
    checksum = 4 if struct.unpack_from("<H", data, 8)[0] == 1 else 0
    at = 10
    while at + 12 <= len(data):
        kind, compression, size = struct.unpack_from("<HHI", data, at)
        if kind == _BGCODE_GCODE_BLOCK:
            return True
        stored, at = (struct.unpack_from("<I", data, at + 8)[0], at + 12) if compression else (size, at + 8)
        at += (6 if kind == _BGCODE_THUMBNAIL_BLOCK else 2) + stored + checksum
    return False


def _bgcode_metadata(path: Path) -> dict[str, str]:
    """The metadata of a binary G-code file (Prusa's .bgcode): its blocks before the first G-code one."""
    out: dict[str, str] = {}
    with path.open("rb") as fh:
        header = fh.read(10)
        if len(header) < 10 or header[:4] != BGCODE_MAGIC:
            return {}
        checksum = 4 if struct.unpack("<H", header[8:10])[0] == 1 else 0
        while len(block := fh.read(8)) == 8:
            kind, compression, size = struct.unpack("<HHI", block)
            if kind == _BGCODE_GCODE_BLOCK:
                break
            stored = size
            if compression:
                stored = struct.unpack("<I", fh.read(4))[0]
            fh.seek(6 if kind == _BGCODE_THUMBNAIL_BLOCK else 2, 1)
            if kind == _BGCODE_THUMBNAIL_BLOCK or compression > 1 or max(size, stored) > _BGCODE_MAX_METADATA:
                fh.seek(stored + checksum, 1)
                continue
            data = fh.read(stored)
            fh.seek(checksum, 1)
            if compression:
                data = zlib.decompressobj().decompress(data, _BGCODE_MAX_METADATA)
            for line in data.decode("utf-8", errors="replace").splitlines():
                key, sep, value = line.partition("=")
                if sep:
                    out[key.strip().lower()] = value.strip()
    return out


def planned_lengths(path: Path) -> dict[int, float]:
    """Millimeters each tool takes, as the slicer wrote it into the G-code. Tools that take nothing are left out."""
    with path.open("rb") as fh:
        if fh.read(4) == BGCODE_MAGIC:
            return _lengths(_bgcode_metadata(path).get(_MM_KEY))
        fh.seek(0)
        text = fh.read(HEAD_BYTES)
        size = path.stat().st_size
        if size > HEAD_BYTES:
            fh.seek(max(HEAD_BYTES, size - TAIL_BYTES))
            text += b"\n" + fh.read()
    return _lengths(parse_config_lines(text.decode("utf-8", errors="replace")).get(_MM_KEY))


def lengths_until(path: Path, stop_mm: float) -> dict[int, float]:
    """Millimeters each tool had fed when the G-code reached ``stop_mm`` in all. Empty for binary G-code."""
    fed: dict[int, float] = {}
    tool, total, position, relative = 0, 0.0, 0.0, False
    with path.open("rb") as fh:
        if fh.read(4) == BGCODE_MAGIC:
            return {}
        fh.seek(0)
        for line in fh:
            first = line[:1]
            if first == b"G":
                code = line.split(None, 1)[0]
                if code not in (b"G0", b"G1", b"G2", b"G3", b"G92"):
                    continue
                found = _E.search(line.split(b";", 1)[0])
                if not found:
                    continue
                value = float(found[1])
                if code == b"G92":
                    position = value
                    continue
                step = value if relative else value - position
                position = value
                fed[tool] = fed.get(tool, 0.0) + step
                total += step
                if total >= stop_mm:
                    break
            elif first == b"T":
                if found := _TOOL.match(line):
                    tool = int(found[1])
            elif first == b"M":
                code = line.split(None, 1)[0]
                if code == b"M83":
                    relative = True
                elif code == b"M82":
                    relative = False
    return {t: mm for t, mm in fed.items() if mm > 0}


def _scaled(lengths: dict[int, float], total: float) -> dict[int, float]:
    whole = sum(lengths.values())
    return {tool: mm * total / whole for tool, mm in lengths.items()} if whole > 0 else {}


def _to_heads(lengths: dict[int, float], mapping: list[int] | None) -> dict[int, float]:
    out: dict[int, float] = {}
    for tool, mm in lengths.items():
        head = tool
        if mapping and tool < len(mapping) and isinstance(mapping[tool], int) and mapping[tool] >= 0:
            head = mapping[tool]
        out[head] = out.get(head, 0.0) + mm
    return out


def job_lengths(
    path: Path,
    *,
    completed: bool,
    measured_mm: float | None,
    progress: float | None,
    mapping: list[int] | None,
) -> dict[int, float]:
    """Millimeters per toolhead for a job that ended. Empty when the file or the printer doesn't say enough."""
    planned = planned_lengths(path)
    if not planned:
        return {}
    if measured_mm:
        shares = planned
        if not completed and len(planned) > 1:
            shares = lengths_until(path, measured_mm) or planned
        return _to_heads(_scaled(shares, measured_mm), mapping)
    if completed:
        return _to_heads(planned, mapping)
    if not progress or progress <= 0:
        return {}
    part = min(float(progress), 100.0) / 100.0
    return _to_heads({tool: mm * part for tool, mm in planned.items()}, mapping)


def _read(path: Path, filename: str, plate_id: int | None, **job) -> dict[int, float]:
    if not plate_gcode.is_sliced_3mf(filename):
        return job_lengths(path, **job)
    plain = plate_gcode.extract(path, plate_id)
    try:
        return job_lengths(plain, **job)
    finally:
        plain.unlink(missing_ok=True)


def _int_list(value) -> list[int] | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, list) and value and all(isinstance(v, int) for v in value) else None


async def queued_job_lengths(db, item, data: dict) -> dict[int, float] | None:
    """Millimeters per toolhead for the queue job ``item`` that just ended, or None. Never raises."""
    from backend.app.core.config import settings
    from backend.app.models.library import LibraryFile

    if item is None or not item.library_file_id or data.get("_reconciled"):
        return None  # how far a print got while the hub was away is not known
    try:
        row = (
            await db.execute(
                select(LibraryFile.file_path, LibraryFile.filename).where(LibraryFile.id == item.library_file_id)
            )
        ).first()
        if row is None:
            return None
        path = Path(row.file_path)
        if not path.is_absolute():
            path = settings.base_dir / row.file_path
        measured = data.get("filament_used_mm")
        return (
            await asyncio.to_thread(
                _read,
                path,
                row.filename,
                item.plate_id,
                completed=data.get("status", "completed") == "completed",
                measured_mm=float(measured) if isinstance(measured, (int, float)) and measured > 0 else None,
                progress=data.get("last_progress"),
                # What the job was sent with, else what the printer had set when it started.
                mapping=_int_list(item.ams_mapping) or _int_list(data.get("toolhead_map")),
            )
            or None
        )
    except Exception as exc:  # noqa: BLE001 - accounting must not break print-complete handling
        logger.warning("Queue item %s: could not read what each toolhead used: %s", item.id, exc)
        return None


def _numbers(value) -> dict[int, float]:
    """``{tool: amount}`` of a list or of ``{"tool0": ...}``-style keys, without the tools that take nothing."""
    pairs = enumerate(value) if isinstance(value, list) else value.items() if isinstance(value, dict) else ()
    out: dict[int, float] = {}
    for tool, amount in pairs:
        if isinstance(amount, (int, float)) and not isinstance(amount, bool) and amount > 0:
            out[int(tool)] = float(amount)
    return out


async def outside_job_lengths(printer, data: dict) -> dict[int, float] | None:
    """Millimeters per toolhead for a job the hub did not send, from what the printer knows of it. Never raises."""
    if data.get("_reconciled"):
        return None
    try:
        measured = data.get("filament_used_mm")
        measured = float(measured) if isinstance(measured, (int, float)) and measured > 0 else None
        heads = data.get("toolheads_used") or []
        shares = _numbers(data.get("planned_filament_mm"))
        if not shares and measured and len(set(heads)) > 1:
            # Moonraker gives grams per tool: the same division, near enough, between spools of one print.
            from backend.app.services.klipper import moonraker_files

            told = await moonraker_files.file_info(
                printer.ip_address,
                str(data.get("filename") or ""),
                port=printer.moonraker_port or 7125,
                api_key=printer.moonraker_api_key,
            )
            shares = _numbers((told or {}).get("filament_weights"))
        if not shares and not measured and data.get("printer_file"):
            from backend.app.services.printer_manager import printer_manager

            client = printer_manager.get_client(printer.id)
            if hasattr(client, "planned_lengths_of"):
                shares = await client.planned_lengths_of(str(data["printer_file"]))
        if not shares:
            return None
        if measured:
            lengths = _scaled(shares, measured)
        elif data.get("status", "completed") == "completed":
            lengths = shares
        else:
            part = min(max(float(data.get("last_progress") or 0), 0.0), 100.0) / 100.0
            lengths = {tool: mm * part for tool, mm in shares.items()}
        by_head = _to_heads(lengths, _int_list(data.get("toolhead_map")))
        if heads and measured and data.get("status") != "completed":
            # A job that ended early did not reach every color: only the toolheads that ran are charged.
            ran = {head: mm for head, mm in by_head.items() if head in heads}
            by_head = _scaled(ran, measured)
        return {head: mm for head, mm in by_head.items() if mm > 0} or None
    except Exception as exc:  # noqa: BLE001 - accounting must not break print-complete handling
        logger.warning("Printer %s: could not tell what each toolhead used: %s", getattr(printer, "id", None), exc)
        return None
