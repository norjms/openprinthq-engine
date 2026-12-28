"""Unified alarm feed: what every printer is reporting (OpenPrintHQ farm feature).

See services/alarm_feed.py and docs/alarm-feed.md.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import RequirePermissionIfAuthEnabled, RequirePrinterPermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import (
    PrinterScope,
    column_in_scope,
    get_printer_scope,
    is_printer_visible,
    visible_printer_ids,
)
from backend.app.models.printer import Printer
from backend.app.models.printer_alarm import AlarmSuppression, PrinterAlarm
from backend.app.services import alarm_feed, auto_clear
from backend.app.services.hms_errors import hms_wiki_code
from backend.app.services.printer_manager import printer_manager

router = APIRouter(tags=["alarms"])

Severity = Literal["fatal", "serious", "warning"]


class AlarmOut(BaseModel):
    id: int
    printer_id: int
    printer_name: str | None = None
    source: str
    code: str
    severity: str
    message: str
    first_seen: datetime | None
    last_seen: datetime | None
    cleared_at: datetime | None
    active: bool
    acknowledged_at: datetime | None
    acknowledged_by: str | None
    # Bambu's full HMS code, and the same as the wiki and Bambu Handy write it (HMS_0C00-0100-0002-0017).
    full_code: str | None = None
    hms_code: str | None = None
    dismissed_at: datetime | None = None
    dismissed_by: str | None = None
    # Whether the engine clears it by itself. None: it always waits for somebody.
    clears_itself: bool | None = None
    # What PUT /printers/{id}/auto-clear calls it. The full code for an alert that doesn't stop a print.
    auto_clear_code: str | None = None


class SuppressionOut(BaseModel):
    id: int
    printer_id: int
    printer_name: str | None = None
    source: str
    code: str
    message: str | None
    created_at: datetime | None
    created_by: str | None


class AlarmSummary(BaseModel):
    active: int
    unacknowledged: int
    by_severity: dict[str, int]
    printers: list[int]


class AutoClearChoice(BaseModel):
    source: str
    code: str
    message: str
    # What to know before turning it on.
    note: str
    # False: it stops no print, and is only taken off the list.
    pauses: bool
    on: bool
    # How often this printer reported it in the last 90 days, and when last.
    seen: int
    last_seen: datetime | None


class AutoClearEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source: str
    code: str
    message: str
    job: str | None
    at: datetime
    tries: int
    result: Literal["trying", "went_on", "gave_up", "left_alone", "ended", "cleared"]
    why: str | None


class KeptOut(BaseModel):
    what: str
    why: str


class AutoClearOut(BaseModel):
    printer_id: int
    window_minutes: int
    every_seconds: int
    max_tries: int
    choices: list[AutoClearChoice]
    kept_out: list[KeptOut]
    recent: list[AutoClearEventOut]


class AutoClearBody(BaseModel):
    source: str = Field(max_length=20)
    code: str = Field(max_length=40)
    on: bool
    by: str | None = Field(default=None, max_length=100)


class AckBody(BaseModel):
    by: str | None = Field(default=None, max_length=100)


_RANK = case({"fatal": 0, "serious": 1, "warning": 2}, value=PrinterAlarm.severity, else_=3)


async def _picked(rows: list[PrinterAlarm]) -> dict[int, frozenset[tuple[str, str]]]:
    return {i: await auto_clear.picks(i) for i in {r.printer_id for r in rows}}


def _out(row: PrinterAlarm, names: dict[int, str], picked: dict[int, frozenset[tuple[str, str]]]) -> AlarmOut:
    key = auto_clear.rule_key(row.source, row.code, row.full_code)
    return AlarmOut(
        id=row.id,
        printer_id=row.printer_id,
        printer_name=names.get(row.printer_id),
        source=row.source,
        code=row.code,
        severity=row.severity,
        message=row.message,
        first_seen=row.first_seen,
        last_seen=row.last_seen,
        cleared_at=row.cleared_at,
        active=row.cleared_at is None,
        acknowledged_at=row.acknowledged_at,
        acknowledged_by=row.acknowledged_by,
        full_code=row.full_code,
        hms_code=hms_wiki_code(row.full_code),
        dismissed_at=row.dismissed_at,
        dismissed_by=row.dismissed_by,
        clears_itself=key in picked.get(row.printer_id, frozenset()) if key else None,
        auto_clear_code=key[1] if key else None,
    )


def _sup_out(row: AlarmSuppression, names: dict[int, str]) -> SuppressionOut:
    return SuppressionOut(
        id=row.id,
        printer_id=row.printer_id,
        printer_name=names.get(row.printer_id),
        source=row.source,
        code=row.code,
        message=row.message,
        created_at=row.created_at,
        created_by=row.created_by,
    )


async def _names(db: AsyncSession, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    return dict((await db.execute(select(Printer.id, Printer.name).where(Printer.id.in_(ids)))).all())


async def _visible_alarm(db: AsyncSession, scope: PrinterScope | None, alarm_id: int) -> PrinterAlarm:
    row = await db.get(PrinterAlarm, alarm_id)
    if row is None or not await is_printer_visible(db, scope, row.printer_id):
        raise HTTPException(404, "Alarm not found")
    return row


@router.get("/alarms", response_model=list[AlarmOut])
async def list_alarms(
    state: Literal["active", "cleared", "all"] = "active",
    printer_id: int | None = None,
    severity: list[Severity] | None = Query(None, description="Repeat to allow several"),
    unacknowledged: bool = False,
    include_dismissed: bool = Query(False, description="Active list: also the alarms someone dismissed"),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db, scope="function"),
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
    scope: PrinterScope | None = Depends(get_printer_scope),
):
    """The farm's alarms. Active ones come worst first, then newest; cleared and all come newest first.

    The active list leaves out dismissed alarms unless include_dismissed is set.
    """
    q = select(PrinterAlarm)
    in_scope = column_in_scope(PrinterAlarm.printer_id, await visible_printer_ids(db, scope))
    if in_scope is not None:
        q = q.where(in_scope)
    if state == "active":
        q = q.where(PrinterAlarm.cleared_at.is_(None)).order_by(_RANK, PrinterAlarm.first_seen.desc())
        if not include_dismissed:
            q = q.where(PrinterAlarm.dismissed_at.is_(None))
    else:
        if state == "cleared":
            q = q.where(PrinterAlarm.cleared_at.is_not(None))
        q = q.order_by(PrinterAlarm.first_seen.desc(), PrinterAlarm.id.desc())
    if printer_id is not None:
        q = q.where(PrinterAlarm.printer_id == printer_id)
    if severity:
        q = q.where(PrinterAlarm.severity.in_(severity))
    if unacknowledged:
        q = q.where(PrinterAlarm.acknowledged_at.is_(None))
    rows = (await db.execute(q.limit(limit).offset(offset))).scalars().all()
    names = await _names(db, {r.printer_id for r in rows})
    picked = await _picked(list(rows))
    return [_out(r, names, picked) for r in rows]


@router.get("/alarms/summary", response_model=AlarmSummary)
async def alarm_summary(
    db: AsyncSession = Depends(get_db, scope="function"),
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
    scope: PrinterScope | None = Depends(get_printer_scope),
):
    """Counts for a badge: active alarms, unacknowledged ones, by severity, and which printers have any.

    Dismissed alarms are not counted.
    """
    q = select(PrinterAlarm.printer_id, PrinterAlarm.severity, PrinterAlarm.acknowledged_at).where(
        PrinterAlarm.cleared_at.is_(None), PrinterAlarm.dismissed_at.is_(None)
    )
    in_scope = column_in_scope(PrinterAlarm.printer_id, await visible_printer_ids(db, scope))
    if in_scope is not None:
        q = q.where(in_scope)
    rows = (await db.execute(q)).all()
    by = dict.fromkeys(alarm_feed.SEVERITIES, 0)
    for _pid, sev, _ack in rows:
        by[sev] = by.get(sev, 0) + 1
    return AlarmSummary(
        active=len(rows),
        unacknowledged=sum(1 for r in rows if r[2] is None),
        by_severity=by,
        printers=sorted({r[0] for r in rows}),
    )


@router.post("/alarms/{alarm_id}/ack")
async def ack_alarm(
    alarm_id: int,
    body: AckBody | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    scope: PrinterScope | None = Depends(get_printer_scope),
):
    """Acknowledge one alarm. It stays in the feed until the printer stops reporting it."""
    await _visible_alarm(db, scope, alarm_id)
    n = await alarm_feed.acknowledge([alarm_id], None, body.by if body else None)
    return {"acknowledged": n}


@router.post("/alarms/{alarm_id}/dismiss")
async def dismiss_alarm(
    alarm_id: int,
    body: AckBody | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    scope: PrinterScope | None = Depends(get_printer_scope),
):
    """Dismiss one alarm: it leaves the active list now. If the printer clears it and reports it again, it is new."""
    await _visible_alarm(db, scope, alarm_id)
    n = await alarm_feed.dismiss([alarm_id], body.by if body else None)
    return {"dismissed": n}


@router.post("/alarms/{alarm_id}/suppress", response_model=SuppressionOut)
async def suppress_alarm(
    alarm_id: int,
    body: AckBody | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    scope: PrinterScope | None = Depends(get_printer_scope),
):
    """Stop alerting about this alarm's code on its printer (no alarm, no notification) and dismiss it."""
    row = await _visible_alarm(db, scope, alarm_id)
    sup = await alarm_feed.suppress(row.printer_id, row.source, row.code, row.message, body.by if body else None)
    return _sup_out(sup, await _names(db, {sup.printer_id}))


@router.get("/alarm-suppressions", response_model=list[SuppressionOut])
async def list_suppressions(
    printer_id: int | None = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
    scope: PrinterScope | None = Depends(get_printer_scope),
):
    """The alarm codes nobody wants alerts for, per printer, newest first."""
    q = select(AlarmSuppression).order_by(AlarmSuppression.created_at.desc(), AlarmSuppression.id.desc())
    in_scope = column_in_scope(AlarmSuppression.printer_id, await visible_printer_ids(db, scope))
    if in_scope is not None:
        q = q.where(in_scope)
    if printer_id is not None:
        q = q.where(AlarmSuppression.printer_id == printer_id)
    rows = (await db.execute(q)).scalars().all()
    names = await _names(db, {r.printer_id for r in rows})
    return [_sup_out(r, names) for r in rows]


@router.delete("/alarm-suppressions/{suppression_id}")
async def delete_suppression(
    suppression_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
    scope: PrinterScope | None = Depends(get_printer_scope),
):
    """Alert about a suppressed code again."""
    row = await db.get(AlarmSuppression, suppression_id)
    if row is None or not await is_printer_visible(db, scope, row.printer_id):
        raise HTTPException(404, "Suppression not found")
    await alarm_feed.unsuppress(suppression_id)
    return {"removed": 1}


@router.post("/printers/{printer_id}/alarms/ack")
async def ack_printer_alarms(
    printer_id: int,
    body: AckBody | None = None,
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
):
    """Acknowledge every unacknowledged alarm on a printer."""
    n = await alarm_feed.acknowledge(None, printer_id, body.by if body else None)
    return {"acknowledged": n}


async def _auto_clear_of(db: AsyncSession, printer_id: int) -> AutoClearOut:
    printer = await db.get(Printer, printer_id)
    if printer is None:
        raise HTTPException(404, "Printer not found")
    source = alarm_feed.source_of(printer_manager.get_client(printer_id)) or printer.connection_type or "bambu"
    return AutoClearOut.model_validate(await auto_clear.overview(db, printer_id, source, printer.serial_number))


@router.get("/printers/{printer_id}/auto-clear", response_model=AutoClearOut)
async def get_auto_clear(
    printer_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_READ),
):
    """The alerts this printer can clear by itself, which of them are on, what is never offered, and what was done."""
    return await _auto_clear_of(db, printer_id)


@router.put("/printers/{printer_id}/auto-clear", response_model=AutoClearOut)
async def set_auto_clear(
    printer_id: int,
    body: AutoClearBody,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=RequirePrinterPermissionIfAuthEnabled(Permission.PRINTERS_CONTROL),
):
    """Turn one of them on or off. When it pauses a print near its start, the engine tells the printer to go on. One
    that pauses nothing is taken off the list when it comes, and the printer is sent nothing."""
    if await db.get(Printer, printer_id) is None:
        raise HTTPException(404, "Printer not found")
    try:
        await auto_clear.pick(printer_id, body.source, body.code, body.on, body.by)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return await _auto_clear_of(db, printer_id)


@router.get("/alarms/{alarm_id}", response_model=AlarmOut)
async def get_alarm(
    alarm_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _=RequirePermissionIfAuthEnabled(Permission.PRINTERS_READ),
    scope: PrinterScope | None = Depends(get_printer_scope),
):
    row = await _visible_alarm(db, scope, alarm_id)
    printer = await db.get(Printer, row.printer_id)
    return _out(row, {row.printer_id: printer.name} if printer else {}, await _picked([row]))
