"""Filament accounting for non-Bambu printers (Klipper today).

Bambu prints are charged to spools by ``usage_tracker`` (built-in inventory) or
``spoolman_tracking`` (Spoolman mode), both driven off the 3MF archive and the
AMS mapping. Neither can run for an external printer: there is no archive and
no AMS, and ``on_print_complete`` returns before reaching them. So a Klipper
printer used to consume filament without any spool ever being charged.

What an external printer does give us is the extruded length of the job
(Moonraker's ``print_stats.filament_used``, in mm). That is the actual amount
fed, including for a cancelled or failed job, so it is charged as-is.

Which spool: the one assigned to the printer's single feed slot. External
printers have no AMS, so the binding uses the external-spool slot
(``ams_id=255, tray_id=0``). If the printer has exactly one assignment on some
other slot, that one is used instead, so a binding made from a UI that picked a
different slot number still works.

A printer with a spool per toolhead (the Snapmaker U1, OpenPrintHQ) has one
binding per toolhead on ``ams_id=255``. A job from the hub's queue is charged to
every toolhead it used, by what the sliced file says each takes
(``job_filament``). For a job started elsewhere the printer is asked what it
knows of the file. Where that says nothing, the job is charged to the one
toolhead it used, and not at all when it used several, since Moonraker reports
one length for the whole job and splitting it would be a guess.

A Spoolman that does not answer gets the charge later (``spoolman_waiting``).

Both inventory modes are handled here so they stay in step.
"""

from __future__ import annotations

import logging
import math

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spool_usage_history import SpoolUsageHistory
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment

logger = logging.getLogger(__name__)

EXTERNAL_AMS_ID = 255
EXTERNAL_TRAY_ID = 0
DEFAULT_DIAMETER_MM = 1.75

_DENSITIES = {
    "PLA-CF": 1.29,
    "PLA": 1.24,
    "PETG": 1.27,
    "PET": 1.38,
    "ABS": 1.04,
    "ASA": 1.07,
    "TPU": 1.21,
    "PA-CF": 1.20,
    "PA": 1.14,
    "PC": 1.20,
    "PVA": 1.23,
    "HIPS": 1.04,
    "PP": 0.90,
}


def density_for(material: str | None) -> float:
    """Typical density in g/cm3; PLA when unknown. Longest prefix wins (PLA-CF before PLA)."""
    mat = (material or "").strip().upper()
    for key in sorted(_DENSITIES, key=len, reverse=True):
        if mat == key or mat.startswith(key):
            return _DENSITIES[key]
    return 1.24


def length_to_grams(length_mm: float, density: float, diameter_mm: float = DEFAULT_DIAMETER_MM) -> float:
    radius_cm = (diameter_mm / 10.0) / 2.0
    volume_cm3 = math.pi * radius_cm * radius_cm * (length_mm / 10.0)
    return volume_cm3 * density


def _pick(rows: list, ams_attr: str = "ams_id", tray_attr: str = "tray_id", toolheads_used: list[int] | None = None):
    feeds = [r for r in rows if getattr(r, ams_attr) == EXTERNAL_AMS_ID]
    if len(feeds) > 1 or toolheads_used is not None and len(set(toolheads_used)) > 1:
        # One spool per toolhead: only a job on exactly one toolhead is charged.
        used = set(toolheads_used or [])
        if len(used) != 1:
            return None
        tool = used.pop()
        return next((r for r in feeds if getattr(r, tray_attr) == tool), None)
    for r in rows:
        if getattr(r, ams_attr) == EXTERNAL_AMS_ID and getattr(r, tray_attr) == EXTERNAL_TRAY_ID:
            return r
    return rows[0] if len(rows) == 1 else None


def _pick_each(rows: list, lengths: dict[int, float], tray_attr: str = "tray_id") -> list[tuple]:
    """``(binding or None, millimeters)`` for each toolhead of a job whose split is known."""
    feeds = {getattr(r, tray_attr): r for r in rows if r.ams_id == EXTERNAL_AMS_ID}
    if len(lengths) == 1 and len(rows) == 1:
        # One spool and one filament: whichever tool the file calls it.
        return [(rows[0], next(iter(lengths.values())))]
    return [(feeds.get(head), mm) for head, mm in sorted(lengths.items())]


async def _spoolman_enabled(db: AsyncSession) -> tuple[bool, str]:
    rows = (
        (await db.execute(select(Settings).where(Settings.key.in_(("spoolman_enabled", "spoolman_url")))))
        .scalars()
        .all()
    )
    values = {r.key: r.value for r in rows}
    return (values.get("spoolman_enabled", "false").lower() == "true", (values.get("spoolman_url") or "").strip())


async def record_external_print_usage(
    db: AsyncSession,
    *,
    printer_id: int,
    filament_used_mm: float | None,
    print_name: str | None,
    status: str,
    toolheads_used: list[int] | None = None,
    toolhead_lengths: dict[int, float] | None = None,
) -> dict | None:
    """Charge an external printer's job to its assigned spool, or to each toolhead's.

    ``toolhead_lengths`` is what each toolhead used (``job_filament``), when that is known.

    Returns ``{"spool_id", "grams", "mode"}`` when a spool was charged, else None.
    For a job on several toolheads ``grams`` is the whole job's and ``charges``
    lists each spool's part.
    Never raises: accounting must not break print-complete handling.
    """
    try:
        if toolhead_lengths:
            return await _charge_each(db, printer_id, toolhead_lengths, print_name, status)
        if not isinstance(filament_used_mm, (int, float)) or filament_used_mm <= 0:
            return None
        enabled, url = await _spoolman_enabled(db)
        if enabled:
            return await _charge_spoolman(
                db, printer_id, float(filament_used_mm), url, toolheads_used, print_name=print_name, status=status
            )
        return await _charge_internal(db, printer_id, float(filament_used_mm), print_name, status, toolheads_used)
    except Exception as exc:  # noqa: BLE001
        logger.warning("External usage accounting failed for printer %s: %s", printer_id, exc)
        return None


async def _charge_each(
    db: AsyncSession, printer_id: int, lengths: dict[int, float], print_name: str | None, status: str
) -> dict | None:
    """Charge each toolhead's spool. One that fails or has no spool doesn't stop the others."""
    enabled, url = await _spoolman_enabled(db)
    model = SpoolmanSlotAssignment if enabled else SpoolAssignment
    rows = list((await db.execute(select(model).where(model.printer_id == printer_id))).scalars().all())
    charges: list[dict] = []
    loose = 0.0
    for row, mm in _pick_each(rows, lengths):
        charge = None
        if row is not None:
            try:
                if enabled:
                    charge = await _charge_spoolman_spool(
                        row.spoolman_spool_id, printer_id, mm, url, print_name=print_name, status=status
                    )
                else:
                    charge = await _charge_internal_spool(db, row.spool_id, printer_id, mm, print_name, status)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not charge toolhead %s of printer %s: %s", row.tray_id, printer_id, exc)
        if charge is not None:
            charges.append(charge)
        else:
            loose += length_to_grams(mm, density_for(None))
            logger.info("[USAGE] external printer %s: %.1f mm of a job went to no spool", printer_id, mm)
    if not charges:
        return None
    if len(charges) == 1 and not loose:
        return charges[0]
    return {
        "spool_id": charges[0]["spool_id"],
        "grams": round(sum(c["grams"] for c in charges) + loose, 2),
        "mode": charges[0]["mode"],
        "charges": charges,
    }


async def _charge_internal(
    db: AsyncSession,
    printer_id: int,
    length_mm: float,
    print_name: str | None,
    status: str,
    toolheads_used: list[int] | None = None,
) -> dict | None:
    rows = list(
        (await db.execute(select(SpoolAssignment).where(SpoolAssignment.printer_id == printer_id))).scalars().all()
    )
    chosen = _pick(rows, toolheads_used=toolheads_used)
    if chosen is None:
        return None
    return await _charge_internal_spool(db, chosen.spool_id, printer_id, length_mm, print_name, status)


async def _charge_internal_spool(
    db: AsyncSession, spool_id: int, printer_id: int, length_mm: float, print_name: str | None, status: str
) -> dict | None:
    spool = await db.get(Spool, spool_id)
    if spool is None:
        return None

    grams = round(length_to_grams(length_mm, density_for(spool.material)), 2)
    # Added in SQL, as a Bambu print's usage is (usage_tracker._charge_spool),
    # so a weight set by hand or on the scale meanwhile is not overwritten.
    from backend.app.services.usage_tracker import _charge_spool

    if not await _charge_spool(db, spool, grams):
        return None
    label = float(spool.label_weight or 0)
    cost = round(grams / 1000.0 * spool.cost_per_kg, 4) if spool.cost_per_kg is not None else None
    db.add(
        SpoolUsageHistory(
            spool_id=spool.id,
            printer_id=printer_id,
            print_name=print_name,
            weight_used=grams,
            percent_used=int(round(grams / label * 100)) if label > 0 else 0,
            status=status,
            cost=cost,
        )
    )
    await db.commit()
    logger.info(
        "[USAGE] external printer %s: %.1f mm -> %.2f g charged to spool %s", printer_id, length_mm, grams, spool.id
    )
    return {"spool_id": spool.id, "grams": grams, "mode": "internal"}


async def _charge_spoolman(
    db: AsyncSession,
    printer_id: int,
    length_mm: float,
    url: str,
    toolheads_used: list[int] | None = None,
    *,
    print_name: str | None = None,
    status: str = "completed",
) -> dict | None:
    rows = list(
        (await db.execute(select(SpoolmanSlotAssignment).where(SpoolmanSlotAssignment.printer_id == printer_id)))
        .scalars()
        .all()
    )
    chosen = _pick(rows, toolheads_used=toolheads_used)
    if chosen is None:
        return None
    return await _charge_spoolman_spool(
        chosen.spoolman_spool_id, printer_id, length_mm, url, print_name=print_name, status=status
    )


async def _charge_spoolman_spool(
    spool_id: int,
    printer_id: int,
    length_mm: float,
    url: str,
    *,
    print_name: str | None = None,
    status: str = "completed",
) -> dict:
    from backend.app.services import spoolman_waiting
    from backend.app.services.spoolman import SpoolmanUnavailableError, get_spoolman_client, init_spoolman_client

    client = await get_spoolman_client()
    if client is None or client.base_url != url.rstrip("/"):
        client = await init_spoolman_client(url)

    told = {"print_name": print_name, "status": status}
    try:
        spool = await client.get_spool(spool_id)
    except SpoolmanUnavailableError:
        if not await spoolman_waiting.keep_charge(printer_id, spool_id, length_mm=length_mm, **told):
            raise
        # The spool's density isn't known now; the figure is for the print log.
        grams = round(length_to_grams(length_mm, density_for(None)), 2)
        return {"spool_id": spool_id, "grams": grams, "mode": "spoolman", "waiting": True}
    filament = spool.get("filament") or {}
    density = filament.get("density") or density_for(filament.get("material"))
    diameter = filament.get("diameter") or DEFAULT_DIAMETER_MM
    grams = round(length_to_grams(length_mm, float(density), float(diameter)), 2)
    # Charged by weight rather than Spoolman's use_length so both inventory
    # modes go through one conversion, and the grams are known for the log.
    try:
        await client.use_spool(spool_id, grams)
    except SpoolmanUnavailableError as exc:
        asked = spoolman_waiting.may_have_arrived(exc)
        if not await spoolman_waiting.keep_charge(printer_id, spool_id, grams=grams, asked=asked, **told):
            raise
        return {"spool_id": spool_id, "grams": grams, "mode": "spoolman", "waiting": True}
    logger.info(
        "[USAGE] external printer %s: %.1f mm -> %.2f g charged to Spoolman spool %s",
        printer_id,
        length_mm,
        grams,
        spool_id,
    )
    return {"spool_id": spool_id, "grams": grams, "mode": "spoolman"}
