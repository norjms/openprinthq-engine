"""Print time the printer itself reports, used for maintenance hours (OPHQ).

Some printers keep their own count of time spent printing:

- Klipper (Moonraker): ``/server/history/totals`` ``job_totals.total_print_time``,
  in seconds, since Moonraker's job history began.
- Bambu H2C and H3C: each hotend's own print time (``nozzle_info`` ``p_t``), in
  seconds. A hotend keeps its count when it moves between rack slots.

Others give no machine total (PrusaLink, OctoPrint, the H2D and older Bambu
firmware), and the hub's own runtime counter stays their source.

The stored total only moves forward. Each read adds what the printer's counters
went up by since the last read: a counter that drops (Moonraker history
cleared) or a hotend that leaves adds nothing, and a hotend first seen after
the first read adds only what it prints from then on. On the first read the
total is the printer's whole count, and every maintenance task's
``last_performed_hours`` moves by the gap between that and the hub's count, so
the switch changes no task's hours since it was last done.

Counters come in groups that print at the same time. A single toolhead (the
H3C's rack, or a Klipper machine) is one group. The H2C prints with its left
hotend and its right side (the right hotend and the rack that feeds it) on the
same jobs, so each side is a group and the machine total is the larger side.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

import httpx
from sqlalchemy import select, update

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 300
FIRST_POLL_DELAY_SECONDS = 60

SOURCE_MOONRAKER = "moonraker"
SOURCE_BAMBU_HOTENDS = "bambu_hotends"

# Serial text Bambu firmware sends for a hotend it can't read.
_NO_SERIAL = {"", "N/A", "NA", "NONE", "NULL", "0"}

_task: asyncio.Task | None = None


# ---------------------------------------------------------------------------
# Reading the counters
# ---------------------------------------------------------------------------


def _seconds(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return int(value)


def bambu_counter_groups(nozzle_rack: list[dict] | None) -> dict[str, dict[str, int]] | None:
    """The hotends' print-time counters, grouped by the toolhead they print on.

    None when no hotend reports any time (the H2D, firmware without ``p_t``).
    """
    entries = [n for n in (nozzle_rack or []) if isinstance(n, dict)]
    # The H3C's rack entries carry a home position; one toolhead uses them all.
    single_toolhead = any(isinstance(n.get("addr_id"), int) and not isinstance(n.get("addr_id"), bool) for n in entries)
    groups: dict[str, dict[str, int]] = {}
    for n in entries:
        secs = _seconds(n.get("print_time_s"))
        if secs is None:
            continue
        serial = str(n.get("serial_number") or "").strip()
        key = f"sn:{serial}" if serial.upper() not in _NO_SERIAL else f"id:{n.get('id')}"
        if single_toolhead:
            group = "toolhead"
        elif n.get("id") == 0:
            group = "left"
        else:
            group = "right"
        groups.setdefault(group, {})[key] = secs
    if not groups or sum(sum(g.values()) for g in groups.values()) <= 0:
        return None
    return groups


async def moonraker_counter_groups(client) -> dict[str, dict[str, int]] | None:
    """Moonraker's job history total, or None when it can't be read."""
    base = getattr(client, "_http_base", None)
    if not base:
        return None
    headers = {"X-Api-Key": client.api_key} if getattr(client, "api_key", None) else {}
    try:
        async with httpx.AsyncClient(timeout=8.0) as http:
            resp = await http.get(f"{base}/server/history/totals", headers=headers)
            if resp.status_code != 200:
                return None
            totals = (resp.json().get("result") or {}).get("job_totals") or {}
    except Exception as exc:  # noqa: BLE001 - an unreachable printer keeps its stored total
        logger.debug("Moonraker history totals failed: %s", exc)
        return None
    secs = _seconds(totals.get("total_print_time"))
    if secs is None:
        return None
    return {"moonraker": {"total_print_time": secs}}


async def read_counter_groups(client, state) -> tuple[str, dict[str, dict[str, int]]] | None:
    """(source, counter groups) for a connected printer that reports its print time."""
    from backend.app.services.bambu_mqtt import BambuMQTTClient
    from backend.app.services.klipper.moonraker_client import MoonrakerClient

    if isinstance(client, BambuMQTTClient):
        groups = bambu_counter_groups(getattr(state, "nozzle_rack", None))
        return (SOURCE_BAMBU_HOTENDS, groups) if groups else None
    if isinstance(client, MoonrakerClient):
        groups = await moonraker_counter_groups(client)
        return (SOURCE_MOONRAKER, groups) if groups else None
    return None


# ---------------------------------------------------------------------------
# Keeping the running total
# ---------------------------------------------------------------------------


def advance(state: dict | None, source: str, groups: dict[str, dict[str, int]]) -> dict:
    """The stored counter state after one read. ``state`` is not changed."""
    new = {
        "v": 1,
        "source": source,
        "groups": {},
        "offset_s": 0,
        "rebase_h": 0.0,
    }
    if state:
        new["offset_s"] = int(state.get("offset_s") or 0)
        new["rebase_h"] = float(state.get("rebase_h") or 0.0)
        for name, g in (state.get("groups") or {}).items():
            new["groups"][name] = {"total": int(g.get("total") or 0), "last": dict(g.get("last") or {})}
    for name, counters in groups.items():
        g = new["groups"].get(name)
        if g is None:
            # A side first seen now: its whole count is the printer's own history.
            new["groups"][name] = {"total": sum(counters.values()), "last": dict(counters)}
            continue
        added = 0
        for key, value in counters.items():
            before = g["last"].get(key)
            if before is not None and value > before:
                added += value - before
        g["total"] += added
        # Keep hotends that left, so one coming back adds only what it printed.
        g["last"].update(counters)
    return new


def total_seconds(state: dict | None) -> int | None:
    if not state or not state.get("groups"):
        return None
    return max(int(g.get("total") or 0) for g in state["groups"].values()) + int(state.get("offset_s") or 0)


def load_state(printer) -> dict | None:
    raw = getattr(printer, "reported_print_counters", None)
    if not raw:
        return None
    try:
        state = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def hub_hours(printer) -> float:
    """The hub's own count: runtime while RUNNING plus the baseline a user set."""
    return (getattr(printer, "runtime_seconds", 0) or 0) / 3600.0 + (getattr(printer, "print_hours_offset", 0.0) or 0.0)


def printer_total_hours(printer) -> float:
    """Print hours for maintenance and wear: the printer's own count when it reports one."""
    reported = getattr(printer, "reported_print_seconds", None)
    if reported is not None:
        return reported / 3600.0
    return hub_hours(printer)


def printer_hours_source(printer) -> str:
    return "printer" if getattr(printer, "reported_print_seconds", None) is not None else "hub"


def new_item_start_hours(printer) -> float:
    """Where a new maintenance task's hour clock starts.

    The hub's count starts at 0 when a printer is added, so a new task counts
    from there. A printer-reported count started long before, so a new task on
    such a printer starts at the hub's zero moved onto the printer's scale.
    """
    state = load_state(printer)
    if state is None or getattr(printer, "reported_print_seconds", None) is None:
        return 0.0
    return float(state.get("rebase_h") or 0.0)


def set_total_hours(printer, total_hours: float) -> bool:
    """Set a printer-reported total by hand (offset on top of the counters).

    False when the printer has no reported count; the caller then sets the
    hub's offset as before.
    """
    state = load_state(printer)
    counted = total_seconds({**state, "offset_s": 0}) if state else None
    if counted is None:
        return False
    state["offset_s"] = int(round(total_hours * 3600)) - counted
    printer.reported_print_counters = json.dumps(state, sort_keys=True)
    printer.reported_print_seconds = max(0, total_seconds(state) or 0)
    return True


async def record_reading(
    db, printer, source: str, groups: dict[str, dict[str, int]], now: datetime | None = None
) -> None:
    """Fold one reading into the printer's stored total (caller commits)."""
    from backend.app.models.maintenance import PrinterMaintenance

    before = load_state(printer)
    first = before is None or getattr(printer, "reported_print_seconds", None) is None
    state = advance(before, source, groups)
    secs = total_seconds(state) or 0
    if first:
        # Keep every task's hours since it was last done as they were on the
        # hub's count; only the scale changes.
        gap = secs / 3600.0 - hub_hours(printer)
        state["rebase_h"] = gap
        await db.execute(
            update(PrinterMaintenance)
            .where(PrinterMaintenance.printer_id == printer.id)
            .values(last_performed_hours=PrinterMaintenance.last_performed_hours + gap)
        )
        logger.info(
            "[%s] Maintenance hours now come from the printer (%s): %.1f h, was %.1f h on the hub's count",
            printer.name,
            source,
            secs / 3600.0,
            hub_hours(printer),
        )
    printer.reported_print_counters = json.dumps(state, sort_keys=True)
    printer.reported_print_seconds = secs
    printer.reported_print_source = source
    printer.reported_print_at = (now or datetime.now(timezone.utc)).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Background poll
# ---------------------------------------------------------------------------


async def poll_once() -> int:
    """Read every connected printer that reports print time. Returns how many were read."""
    from backend.app.core.database import async_session
    from backend.app.models.printer import Printer
    from backend.app.services.printer_manager import printer_manager

    async with async_session() as db:
        ids = (await db.execute(select(Printer.id).where(Printer.is_active.is_(True)))).scalars().all()

    read = 0
    for pid in ids:
        state = printer_manager.get_status(pid)
        client = printer_manager.get_client(pid)
        if not state or not state.connected or client is None:
            continue
        try:
            reading = await read_counter_groups(client, state)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Printer %s print time read failed: %s", pid, exc)
            continue
        if not reading:
            continue
        source, groups = reading
        try:
            async with async_session() as db:
                printer = await db.get(Printer, pid)
                if printer is None:
                    continue
                await record_reading(db, printer, source, groups)
                await db.commit()
                read += 1
        except Exception as exc:  # noqa: BLE001 - the next poll tries again
            logger.warning("Printer %s print time save failed: %s", pid, exc)
    return read


async def _loop() -> None:
    await asyncio.sleep(FIRST_POLL_DELAY_SECONDS)
    while True:
        try:
            await poll_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Printer print time poll failed: %s", exc)
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


def start_reported_print_time() -> None:
    global _task
    if _task is None:
        _task = asyncio.create_task(_loop())
        logger.info("Printer-reported print time polling started")


def stop_reported_print_time() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        _task = None
