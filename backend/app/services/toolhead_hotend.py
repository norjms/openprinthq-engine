"""Which rack hotend is on the toolhead of a direct-rack printer, and which was last.

The H3C and P3C keep every hotend in a rack the toolhead picks from. Each
hotend reports its home rack position as ``addr_id`` in ``device.nozzle.info``;
the one on the toolhead is the entry whose id is below 0x10 (Bambu Studio,
``DevNozzleSystemParser::ParseV2_0``: id hex digit 1 set means "on the rack").

A print's end G-code parks the hotend again, and the printer then reports
nothing about which one it was: ``src_id`` and ``tar_id`` read 255 on an idle
P3C. Z homing needs a hotend on the toolhead (HMS 0300_0003 "No Tool detected
on the Toolhead"), so Home has to pick one up first, and only the engine can
remember which. This module records the hotend each time one is seen on the
toolhead and keeps it in the settings table, so it survives a restart.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Rack positions are reported from 0x10 up; a hotend's nozzle_exchange
# position is its addr_id plus this (Studio DevNozzle::GetNozzlePosId).
RACK_POS_BASE = 0x10
# nozzle_exchange's position for the toolhead itself (Studio PageHotend
# take_hotend: CtrlNozzleExchange(rack_pos, 0)).
TOOLHEAD_POS = 0

_SETTING_PREFIX = "toolhead_last_hotend:"

# printer_id -> addr_id last written to the settings table
_last_written: dict[int, int] = {}
# printer_id -> addr_id last seen on the toolhead (also loaded from settings)
_last_seen: dict[int, int] = {}


def _addr(entry: Any) -> int | None:
    if not isinstance(entry, dict):
        return None
    addr = entry.get("addr_id")
    if isinstance(addr, bool) or not isinstance(addr, int) or addr < 0:
        return None
    return addr


def _rack(state: Any) -> list:
    rack = getattr(state, "nozzle_rack", None)
    return rack if isinstance(rack, list) else []


def _entry_id(entry: dict) -> int | None:
    raw = entry.get("id")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw


def is_direct_rack(state: Any) -> bool:
    """True when the printer reports a direct-connected hotend rack (H3C, P3C).

    Only those report ``addr_id`` per hotend; the H2C's rack does not, and its
    Home is left alone.
    """
    return any(_addr(n) is not None for n in (_rack(state)))


def mounted_hotend(state: Any) -> int | None:
    """Rack position (addr_id) of the hotend on the toolhead, or None when empty."""
    for entry in _rack(state):
        addr = _addr(entry)
        entry_id = _entry_id(entry) if isinstance(entry, dict) else None
        if addr is not None and entry_id is not None and entry_id < RACK_POS_BASE:
            return addr
    return None


def rack_hotends(state: Any) -> list[dict]:
    """The hotends sitting in the rack, for a picker: position and what they hold."""
    out: list[dict] = []
    for entry in _rack(state):
        addr = _addr(entry)
        entry_id = _entry_id(entry) if isinstance(entry, dict) else None
        if addr is None or entry_id is None or entry_id < RACK_POS_BASE:
            continue
        out.append(
            {
                "addr_id": addr,
                "position": addr + 1,
                "nozzle_type": str(entry.get("type", "") or ""),
                "nozzle_diameter": str(entry.get("diameter", "") or ""),
                "filament_color": str(entry.get("filament_color", "") or ""),
                "filament_id": str(entry.get("filament_id", "") or ""),
            }
        )
    out.sort(key=lambda h: h["addr_id"])
    return out


def remembered(printer_id: int) -> int | None:
    """The last hotend seen on the toolhead, from memory only (no database read)."""
    return _last_seen.get(printer_id)


async def last_hotend(db, printer_id: int) -> int | None:
    """The last hotend seen on the toolhead, loading the saved value if needed."""
    if printer_id in _last_seen:
        return _last_seen[printer_id]
    from backend.app.api.routes.settings import get_setting

    raw = await get_setting(db, f"{_SETTING_PREFIX}{printer_id}")
    try:
        value = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        value = None
    if value is not None and value >= 0:
        _last_seen[printer_id] = value
        _last_written[printer_id] = value
        return value
    return None


async def observe(printer_id: int, state: Any) -> bool:
    """Record the hotend on the toolhead when it changes. Returns True on a write.

    Called from the printer status-change callback: a dict lookup on the hot
    path, and a settings write only when a different hotend is mounted.
    """
    if not is_direct_rack(state):
        return False
    addr = mounted_hotend(state)
    if addr is None:
        return False
    _last_seen[printer_id] = addr
    if _last_written.get(printer_id) == addr:
        return False

    from backend.app.api.routes.settings import set_setting
    from backend.app.core.database import async_session

    async with async_session() as db:
        await set_setting(db, f"{_SETTING_PREFIX}{printer_id}", str(addr))
        await db.commit()
    _last_written[printer_id] = addr
    logger.info("Printer %s: hotend at rack position %s is on the toolhead", printer_id, addr + 1)
    return True


def forget(printer_id: int) -> None:
    """Drop the in-memory record (tests, and a printer that is removed)."""
    _last_seen.pop(printer_id, None)
    _last_written.pop(printer_id, None)
