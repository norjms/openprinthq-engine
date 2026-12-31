"""Usage waits for a Spoolman that does not answer (OpenPrintHQ).

Spoolman being down for the minute in which a print ended used to lose that print's grams for good: the figures were
dropped with a line in the log, and the spools went on showing more than there is. Now they are kept:

* Spoolman does not answer at all: the whole print is kept, with the printer's trays and the slots' spools as they were
  when it ended, because both have moved on by the time Spoolman is back;
* it stops answering between two spools, or a printer with a length and one spool is charged: that spool's part is kept.

``run_waiting`` looks once a minute and writes them in order. A spool that is gone from Spoolman by then is dropped with
a line in the log.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
from sqlalchemy import delete, select

from backend.app.core.database import async_session

logger = logging.getLogger(__name__)

CHECK_SECONDS = 60
#: What the tracking row holds; the names are ActivePrintSpoolman's.
_TRACKED = (
    "archive_id",
    "filament_usage",
    "ams_trays",
    "slot_to_tray",
    "layer_usage",
    "filament_properties",
    "tray_remain_start",
    "tray_now_at_start",
)


class StillWaitingError(Exception):
    """Spoolman went away again before anything of a kept print was written."""


#: While a kept print is written: its printer's state and slots when it ended.
_past: ContextVar[SimpleNamespace | None] = ContextVar("spoolman_waiting_past", default=None)


def past(printer_id: int | None) -> SimpleNamespace | None:
    """``state`` and ``slots`` of the kept print being written, when it is this printer's."""
    kept = _past.get()
    return kept if kept is not None and kept.printer_id == printer_id else None


def _plain(value):
    """``value`` when it can be kept as JSON, else None."""
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return None
    return value


def _state_now(printer_id: int) -> dict | None:
    from backend.app.services.printer_manager import printer_manager

    state = printer_manager.get_status(printer_id)
    if state is None:
        return None
    out = {key: value for key, value in vars(state).items() if key != "raw_data" and _plain(value) is not None}
    raw = getattr(state, "raw_data", None)
    if isinstance(raw, dict):
        out["raw_data"] = {key: value for key, value in raw.items() if _plain(value) is not None}
    return out


async def _slots_now(db, printer_id: int) -> list[list[int]]:
    from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

    rows = await db.execute(
        select(
            SpoolmanSlotAssignment.ams_id, SpoolmanSlotAssignment.tray_id, SpoolmanSlotAssignment.spoolman_spool_id
        ).where(SpoolmanSlotAssignment.printer_id == printer_id)
    )
    return [list(row) for row in rows]


async def keep_print(kind: str, printer_id: int, archive_id: int, tracking, **told) -> None:
    """Keep a print that ended while Spoolman did not answer. ``told`` is what the printer said about its end."""
    if past(printer_id) is not None:
        raise StillWaitingError
    from backend.app.models.spoolman_waiting_usage import SpoolmanWaitingUsage

    async with async_session() as db:
        payload = {
            "tracking": {name: getattr(tracking, name, None) for name in _TRACKED},
            "state": _state_now(printer_id),
            "slots": await _slots_now(db, printer_id),
            "told": told,
        }
        db.add(SpoolmanWaitingUsage(printer_id=printer_id, archive_id=archive_id, kind=kind, payload=payload))
        await db.commit()
    logger.warning(
        "[SPOOLMAN] Not reachable: the usage of archive %s on printer %s is kept until it answers",
        archive_id,
        printer_id,
    )


def may_have_arrived(exc: BaseException) -> bool:
    """Whether Spoolman may have booked a request that failed: it was sent, and no answer came."""
    cause = exc.__cause__
    return isinstance(cause, httpx.TransportError) and not isinstance(
        cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
    )


async def keep_charge(
    printer_id: int,
    spool_id: int,
    *,
    grams: float | None = None,
    length_mm: float | None = None,
    archive_id: int | None = None,
    print_name: str | None = None,
    status: str = "completed",
    asked: bool = False,
) -> bool:
    """Keep one spool's part of a print. ``asked``: Spoolman may have booked it already. Never raises."""
    from backend.app.models.spoolman_waiting_usage import SpoolmanWaitingUsage

    try:
        async with async_session() as db:
            db.add(
                SpoolmanWaitingUsage(
                    printer_id=printer_id,
                    archive_id=archive_id,
                    kind="charge",
                    payload={
                        "spool_id": spool_id,
                        "grams": grams,
                        "length_mm": length_mm,
                        "print_name": print_name,
                        "status": status,
                        "asked_at": datetime.now(timezone.utc).isoformat() if asked else None,
                    },
                )
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 - accounting must not break the end of a print
        logger.warning("[SPOOLMAN] Could not keep the usage of spool %s: %s", spool_id, exc)
        return False
    logger.warning("[SPOOLMAN] The usage of spool %s is kept until Spoolman answers", spool_id)
    return True


def _booked_since(spool: dict, asked_at: str | None) -> bool:
    """Whether the spool was used at or after the request nobody answered: then that request did arrive."""
    if not asked_at or not spool.get("last_used"):
        return False
    try:
        used = datetime.fromisoformat(str(spool["last_used"]).replace("Z", "+00:00"))
    except ValueError:
        return False
    if used.tzinfo is None:
        used = used.replace(tzinfo=timezone.utc)
    # Spoolman stamps the start of the request, up to its timeout before ours; clocks differ a little.
    return used >= datetime.fromisoformat(asked_at) - timedelta(seconds=30)


async def _write_charge(client, row) -> None:
    from backend.app.services.external_usage import DEFAULT_DIAMETER_MM, density_for, length_to_grams
    from backend.app.services.spoolman_tracking import _PrintCost, _record_usage_history

    told = row.payload
    spool = await client.get_spool(told["spool_id"])
    if _booked_since(spool, told.get("asked_at")):
        logger.info("[SPOOLMAN] Spool %s: the kept usage had arrived after all", told["spool_id"])
        return
    grams = told.get("grams")
    if grams is None:
        filament = spool.get("filament") or {}
        density = filament.get("density") or density_for(filament.get("material"))
        diameter = filament.get("diameter") or DEFAULT_DIAMETER_MM
        grams = round(length_to_grams(float(told["length_mm"]), float(density), float(diameter)), 2)
    await client.use_spool(told["spool_id"], grams)
    logger.info("[SPOOLMAN] Kept usage: %.2fg -> spool %s", grams, told["spool_id"])
    if row.archive_id is not None:
        cost = _PrintCost()
        cost.add(grams, spool, "Kept", spool_id=told["spool_id"])
        async with async_session() as db:
            await _record_usage_history(db, row.printer_id, row.archive_id, told.get("status") or "completed", cost)


async def _note_asked(row) -> None:
    from backend.app.models.spoolman_waiting_usage import SpoolmanWaitingUsage

    async with async_session() as db:
        kept = await db.get(SpoolmanWaitingUsage, row.id)
        if kept is not None:
            kept.payload = {**kept.payload, "asked_at": datetime.now(timezone.utc).isoformat()}
            await db.commit()


async def _write_print(row) -> None:
    from backend.app.services import spoolman_tracking

    told = row.payload
    state = SimpleNamespace(**told["state"]) if told.get("state") else None
    slots = {(ams_id, tray_id): spool_id for ams_id, tray_id, spool_id in told.get("slots") or []}
    token = _past.set(SimpleNamespace(printer_id=row.printer_id, state=state, slots=slots))
    try:
        tracking = SimpleNamespace(**told["tracking"])
        if row.kind == "finished":
            await spoolman_tracking.report_usage(row.printer_id, row.archive_id, kept=tracking)
        else:
            async with async_session() as db:
                await spoolman_tracking.cleanup_tracking(
                    row.printer_id, row.archive_id, db, kept=tracking, **(told.get("told") or {})
                )
    finally:
        _past.reset(token)


async def run_waiting() -> int:
    """Write what waits, oldest first. Returns how many are left."""
    from backend.app.models.spoolman_waiting_usage import SpoolmanWaitingUsage
    from backend.app.services.spoolman import SpoolmanClientError, SpoolmanNotFoundError, SpoolmanUnavailableError
    from backend.app.services.spoolman_tracking import _get_spoolman_client_with_fallback

    async with async_session() as db:
        rows = list((await db.execute(select(SpoolmanWaitingUsage).order_by(SpoolmanWaitingUsage.id))).scalars())
        if not rows:
            return 0
        from backend.app.api.routes.settings import get_setting

        if (await get_setting(db, "spoolman_enabled") or "").lower() != "true":
            return len(rows)
        for row in rows:
            db.expunge(row)
    client = await _get_spoolman_client_with_fallback()
    if client is None:
        return len(rows)
    left = len(rows)
    for row in rows:
        try:
            if row.kind == "charge":
                await _write_charge(client, row)
            elif row.archive_id is not None:  # else the print's own record was deleted meanwhile
                await _write_print(row)
        except (SpoolmanUnavailableError, StillWaitingError) as exc:
            if row.kind == "charge" and may_have_arrived(exc):
                await _note_asked(row)
            return left  # it went away again
        except (SpoolmanNotFoundError, SpoolmanClientError) as exc:
            logger.warning("[SPOOLMAN] Kept usage dropped: %s", exc)
        except Exception as exc:  # noqa: BLE001 - one that can't be written must not hold up the rest
            logger.warning("[SPOOLMAN] Kept usage of printer %s dropped: %s", row.printer_id, exc)
        async with async_session() as db:
            await db.execute(delete(SpoolmanWaitingUsage).where(SpoolmanWaitingUsage.id == row.id))
            await db.commit()
        left -= 1
    return left


async def waiting_loop() -> None:
    """Background task: ``run_waiting`` once a minute."""
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        try:
            await run_waiting()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("[SPOOLMAN] Writing kept usage failed: %s", exc)
