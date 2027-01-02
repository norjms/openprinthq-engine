"""Unified alarm feed (OpenPrintHQ farm feature).

One list of the problems every printer is reporting, whatever the transport:

- ``bambu``: HMS codes, severity fatal, serious or common (info and Bambu's
  internal codes are left out), described from the bundled HMS catalog;
- ``bambu``: a print the printer ended without a reason anyone can read
  (``unexplained``), and a print it was sent and did not start
  (``print_not_started``, from the queue's start watchdog). These are the
  farm's own notes about a print, kept until the printer starts one;
- ``klipper``: a print that ended in error with Klipper's message, and a Klippy
  shutdown or disconnect with the reason Klipper gives; the exceptions of a
  Snapmaker U1, and Creality's coded messages when it pauses;
- ``prusalink``: ATTENTION (filament runout, MMU, a detected crash: the printer
  waits for someone) and ERROR;
- ``elegoo``, ``elegoo_cc2``, ``anycubic``: the numbers they send, as codes;
- ``octoprint``, ``duet``, ``flashforge``, ``mks``, ``snapmaker``: the printer's
  error state, with its own message when it sends one.

Codes and messages are passed on as the printer sends them. The hub says them in
plain words (docs/printer-errors.md in norjms/openprinthq).

``observe()`` runs on every printer status change. It works out the printer's
active alarms (``active_alarms()``, pure) and diffs them against the open rows:
a new alarm is inserted, one still reported has ``last_seen`` refreshed (at most
once a minute), and one no longer reported is cleared after a short grace, so a
code that flaps on and off (Bambu chamber temperature warnings do) stays one
row. An alarm dismissed during a print stays dismissed until that print ends,
however often the printer drops it and reports it again. One somebody lets the
printer clear by itself although it stops nothing (auto_clear.STANDING) is
dismissed the moment it comes. Nothing is cleared
while the printer is disconnected: no news is not good
news. Rows are kept for ``RETENTION_DAYS`` after they clear.

Status updates arrive concurrently (a Bambu printer sends several MQTT reports
a second), so ``observe()`` runs one at a time per printer: two calls that both
saw an alarm as new would otherwise insert it twice, and only one of the copies
would ever be cleared. Loading the open rows (at start-up, or after
``forget()``) clears any such extra copy, keeping the oldest.

Notifications: Bambu HMS errors already notify from main.py, so the feed only
notifies (``on_printer_error``) for new fatal or serious alarms from the other
transports, and for PrusaLink ATTENTION.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import delete, select, update

from backend.app.core import database
from backend.app.models.printer_alarm import AlarmSuppression, PrinterAlarm

logger = logging.getLogger(__name__)

SEVERITIES = ("fatal", "serious", "warning")
# Bambu HMS severity: 1 fatal, 2 serious, 3 common, 4 info (the message level
# bambu_mqtt.hms_level() reads from the high half of an hms[] code).
_HMS_SEVERITY = {1: "fatal", 2: "serious", 3: "warning"}
# HMS codes that are not problems (the printer reports its own cancel as one).
HMS_IGNORE = frozenset({"0500_400E"})

# The farm's own notes about a print (_note()): it ended without a reason anyone
# can read, or the queue sent it and the printer did not start it.
UNEXPLAINED = "unexplained"
NOT_STARTED = "print_not_started"
_NOTES = (UNEXPLAINED, NOT_STARTED)
_ACTIVE_STATES = frozenset({"RUNNING", "PREPARE", "SLICING", "PAUSE"})
# What the codes around an internal one are about, by its module and part.
_INTERNAL_ABOUT = {"05000600": "Other codes of this group are about the printer's cameras."}

CLEAR_GRACE_S = 30.0
# "The printer refused a command" counts once the printer has reported it this long, or again after taking it back.
VERIFY_SETTLES_S = 30.0
# A code that comes back this soon after clearing reopens its alarm (keeping who
# saw or dismissed it) instead of raising a new one. Some codes come and go for
# hours: an H2D reports a dirty nozzle camera lens for about 2.5 minutes, drops
# it for about one, and reports it again.
REOPEN_WITHIN_S = 5 * 60.0
# A dismissed fault that comes back this close to a pause is what paused the print.
_PAUSED_BY_S = 60.0
TOUCH_EVERY_S = 60.0
RETENTION_DAYS = 90
_PRUNE_EVERY_S = 6 * 3600.0


def _clock() -> float:
    """Monotonic seconds; tests replace this, never time.monotonic itself."""
    return time.monotonic()


_CLASS_SOURCE = {
    "BambuMQTTClient": "bambu",
    "MoonrakerClient": "klipper",
    "DuetClient": "duet",
    "FlashForgeClient": "flashforge",
    "MKSClient": "mks",
    "SnapmakerClient": "snapmaker",
    "ElegooSDCPClient": "elegoo",
    "ElegooCC2Client": "elegoo_cc2",
    "AnycubicClient": "anycubic",
    "ObicoClient": "obico",
}


@dataclass(frozen=True)
class Alarm:
    source: str
    code: str
    severity: str
    message: str
    full_code: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.code)


def source_of(client) -> str | None:
    """Which transport a printer client is (None for an unknown object)."""
    if client is None:
        return None
    flavor = getattr(client, "flavor", None)
    if flavor:
        return str(flavor)
    return _CLASS_SOURCE.get(type(client).__name__)


def hms_short_code(err) -> str:
    """The catalog code (MMMM_EEEE) of a Bambu HMS error."""
    code_int = int(str(err.code).replace("0x", ""), 16) if err.code else 0
    return f"{(int(err.attr) >> 16) & 0xFFFF:04X}_{code_int & 0xFFFF:04X}"


def settling(state, full_code: str | None) -> bool:
    """Whether an error is one the printer may take back by itself in a moment, so nobody is told of it yet.

    Only HMS_MQTT_VERIFY_FAILED, a command the printer could not verify: it is
    about that one command, and goes away with the next one that passes.
    """
    from backend.app.services.bambu_mqtt import HMS_MQTT_VERIFY_FAILED

    since = getattr(state, "verify_failed_since", None)
    return (
        since is not None
        and str(full_code or "").upper() == HMS_MQTT_VERIFY_FAILED
        and _clock() - since < VERIFY_SETTLES_S
    )


def _hms_alarms(state) -> list[Alarm]:
    from backend.app.services.hms_errors import describe_fault, get_error_description, is_internal_code

    out: dict[str, Alarm] = {}
    for err in getattr(state, "hms_errors", None) or []:
        severity = _HMS_SEVERITY.get(int(getattr(err, "severity", 4) or 4))
        if severity is None:
            continue
        try:
            short = hms_short_code(err)
        except (TypeError, ValueError):
            continue
        if short in HMS_IGNORE:
            continue
        full_code = getattr(err, "full_code", None) or None
        # Internal codes (no published text) are not shown by Bambu Studio either.
        if is_internal_code(full_code) or settling(state, full_code):
            continue
        # The parser resolves the text per model (#2926); the catalogue lookups
        # cover states built without it (no full code: the short form, as the
        # notification path does).
        text = (
            getattr(err, "description", None)
            or describe_fault(full_code)
            or get_error_description(short)
            or getattr(err, "message", "")
            or f"Unknown error (code {short.replace('_', '-')})"
        )
        prev = out.get(short)
        if prev is None or SEVERITIES.index(severity) < SEVERITIES.index(prev.severity):
            out[short] = Alarm("bambu", short, severity, text, full_code.upper() if full_code else None)
    return list(out.values())


def active_alarms(state, source: str | None) -> list[Alarm]:
    """The alarms a printer state shows right now. Pure: no I/O."""
    if state is None or source in (None, "obico"):
        return []
    if source == "bambu":
        return _hms_alarms(state)
    raw = getattr(state, "raw_data", None) or {}
    gcode_state = str(getattr(state, "state", "") or "").upper()
    alarms: list[Alarm] = []
    if source == "klipper":
        klippy = raw.get("klippy_alarm")
        if klippy:
            reason = str(raw.get("klippy_reason") or "").strip()
            alarms.append(
                Alarm(
                    "klipper",
                    f"klippy_{klippy}",
                    "fatal",
                    reason or f"Klipper reports {klippy}: the firmware is not running",
                )
            )
        last = str(raw.get("klipper_last_error") or "").strip()
        message = (raw.get("klipper_message") or "").strip() or last
        if gcode_state == "FAILED" and message:
            alarms.append(Alarm("klipper", "print_error", "serious", message))
        elif gcode_state == "PAUSE" and '"msg"' in last:
            # Creality's and Snapmaker's firmware say why they paused in a coded message.
            alarms.append(Alarm("klipper", "print_error", "serious", last))
        return alarms + _reported("klipper", raw)
    if source == "prusalink":
        text = str(raw.get("printer_state_text") or "").upper()
        # Only PrusaLink on a Raspberry Pi (MK3) says why; the Buddy firmware (MK4, XL, MINI, CORE One) sends the state alone.
        why = str(raw.get("printer_message") or "").strip()
        if text == "ATTENTION":
            alarms.append(
                Alarm(
                    "prusalink",
                    "attention",
                    "warning",
                    why
                    or "The printer needs attention (filament runout, MMU or a detected crash); resume it at the printer",
                )
            )
        elif text == "ERROR" or gcode_state == "FAILED":
            alarms.append(Alarm("prusalink", "printer_error", "serious", why or "The printer reports an error"))
        return alarms
    alarms = _reported(source, raw)
    if gcode_state == "FAILED" and not alarms:
        why = str(raw.get("printer_message") or "").strip()
        alarms.append(Alarm(source, "printer_error", "serious", why or "The printer reports an error"))
    return alarms


def _reported(source: str, raw: dict) -> list[Alarm]:
    """The faults a client read from its printer: raw_data["printer_faults"], [{code, message, severity}]."""
    out: dict[str, Alarm] = {}
    for f in raw.get("printer_faults") or []:
        code = str(f.get("code") or "").strip()[:40]
        if not code or code in out:
            continue
        severity = f.get("severity") if f.get("severity") in SEVERITIES else "serious"
        out[code] = Alarm(source, code, severity, str(f.get("message") or "").strip() or f"Printer error {code}")
    return list(out.values())


# ---------------------------------------------------------------- state

# printer_id -> {(source, code): [row_id, last_touch_monotonic, missing_since or None, message]}
_open: dict[int, dict[tuple[str, str], list]] = {}
# printer_id -> the (source, code) pairs suppressed on it
_suppressed: dict[int, frozenset[tuple[str, str]]] = {}
# printer_id -> {code: text} of the farm's own notes, until the printer starts a print
_notes: dict[int, dict[str, str]] = {}
# printer_id -> when its print began, None between prints; missing: not looked yet
_print_began: dict[int, datetime | None] = {}
# printer_id -> when it was first seen paused (monotonic), while it is
_paused_at: dict[int, float] = {}
# printer_id -> {(source, code): when a dismissed alarm came back dismissed (monotonic)}, for _PAUSED_BY_S
_held: dict[int, dict[tuple[str, str], float]] = {}
# printer_id -> {(source, code): full code} of the open alarms auto_clear keeps off the list
_filed: dict[int, dict[tuple[str, str], str]] = {}
_last_prune = 0.0


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _load(printer_id: int) -> dict[tuple[str, str], list]:
    """The printer's open rows by (source, code). Extra open copies of one alarm are cleared, the oldest kept."""
    async with database.async_session() as db:
        rows = (
            await db.execute(
                select(PrinterAlarm)
                .where(PrinterAlarm.printer_id == printer_id, PrinterAlarm.cleared_at.is_(None))
                .order_by(PrinterAlarm.first_seen, PrinterAlarm.id)
            )
        ).scalars()
        from backend.app.services import auto_clear

        now = _clock()
        out: dict[tuple[str, str], list] = {}
        extra: list[int] = []
        filed = _filed[printer_id] = {}
        for r in rows:
            if (r.source, r.code) in out:
                extra.append(r.id)
            else:
                out[(r.source, r.code)] = [r.id, now, None, r.message]
                if r.full_code and r.dismissed_by == auto_clear.BY and (r.source, r.full_code) in auto_clear.STANDING:
                    filed[(r.source, r.code)] = r.full_code
        if extra:
            await db.execute(update(PrinterAlarm).where(PrinterAlarm.id.in_(extra)).values(cleared_at=_now()))
            await db.commit()
            logger.info("[ALARM] printer %s: cleared %d duplicate open alarm row(s)", printer_id, len(extra))
        return out


# Per printer, remembering the event loop each lock was made in: a lock left held
# by a task whose loop has gone (a test that ended mid-observe) must not block the
# next loop. The loop itself is kept, since a new loop can reuse a dead one's id().
_locks: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


async def _follow_print(printer_id: int, gcode_state: str) -> None:
    """Keep when the printer's print began and when it paused. A state it cannot name changes nothing."""
    if gcode_state in ("", "UNKNOWN"):
        return
    if gcode_state == "PAUSE":
        _paused_at.setdefault(printer_id, _clock())
    else:
        _paused_at.pop(printer_id, None)
    if gcode_state not in _ACTIVE_STATES:
        _print_began[printer_id] = None
        _held.pop(printer_id, None)
        return
    if _print_began.get(printer_id) is not None:
        return
    began = None
    if printer_id not in _print_began:
        # The engine started during this print: its record says since when.
        from backend.app.models.archive import PrintArchive

        async with database.async_session() as db:
            began = (
                await db.execute(
                    select(PrintArchive.started_at)
                    .where(PrintArchive.printer_id == printer_id, PrintArchive.status == "printing")
                    .order_by(PrintArchive.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        if began is not None and began.tzinfo is not None:
            began = began.astimezone(timezone.utc).replace(tzinfo=None)
    _print_began[printer_id] = began or _now()


def print_began(printer_id: int) -> datetime | None:
    """When the printer's print began (naive UTC), None between prints or when nothing was seen of it yet."""
    return _print_began.get(printer_id)


def _stops_print(printer_id: int, a: Alarm) -> bool:
    """Whether an alarm that comes back is why the printer is paused, so it has to show although it was dismissed.

    Bambu's hms[] codes (16 characters) also describe a lasting condition, which
    a print that goes on after a pause reports again: those count only when they
    come with the pause. Anything else reported while paused is about the pause.
    """
    paused = _paused_at.get(printer_id)
    return paused is not None and (len(a.full_code or "") != 16 or _clock() - paused <= _PAUSED_BY_S)


def filed_by_itself(printer_id: int) -> set[tuple[str, str]]:
    """The (source, full code) pairs auto_clear keeps off this printer's list now."""
    return {(source, full) for (source, _), full in _filed.get(printer_id, {}).items()}


async def _file(printer_id: int, state, client, current: dict[tuple[str, str], Alarm]) -> set[tuple[str, str]]:
    """Which current alarms auto_clear keeps off the list.

    Codes that share a short code share a row, so another one that is up beside
    a filed one takes its place in ``current`` and shows.
    """
    from backend.app.services import auto_clear

    off = await auto_clear.hidden(printer_id, state, client)
    if not off:
        return set()
    errors = getattr(state, "hms_errors", None) or []
    rest = [e for e in errors if str(getattr(e, "full_code", "") or "").upper() not in off]
    others = {a.key: a for a in _hms_alarms(SimpleNamespace(hms_errors=rest))}
    out = set()
    for k, a in current.items():
        if a.full_code in off:
            if k in others:
                current[k] = others[k]
            else:
                out.add(k)
    return out


async def observe(printer_id: int, state, client=None) -> list[Alarm]:
    """Diff the printer's active alarms against the open rows. Returns new alarms."""
    loop = asyncio.get_running_loop()
    held = _locks.get(printer_id)
    if held is None or held[0] is not loop:
        held = _locks[printer_id] = (loop, asyncio.Lock())
    lock = held[1]
    async with lock:
        return await _observe(printer_id, state, client)


def _dismiss_row(row: PrinterAlarm, now: datetime, who: str) -> None:
    row.dismissed_at = row.acknowledged_at = now
    row.dismissed_by = row.acknowledged_by = who


async def _observe(printer_id: int, state, client=None) -> list[Alarm]:
    from backend.app.services import auto_clear

    if client is None:
        from backend.app.services.printer_manager import printer_manager

        client = printer_manager.get_client(printer_id)
    source = source_of(client)
    if source is None or not getattr(state, "connected", False):
        return []
    known = _open.get(printer_id)
    if known is None:
        known = _open[printer_id] = await _load(printer_id)
        # The notes outlive a restart in their open rows.
        for (_, code), entry in known.items():
            if code in _NOTES:
                _notes.setdefault(printer_id, {}).setdefault(code, entry[3])
    gcode_state = str(getattr(state, "state", "") or "").upper()
    await _follow_print(printer_id, gcode_state)
    current = {a.key: a for a in active_alarms(state, source)}
    if gcode_state in _ACTIVE_STATES:
        _notes.pop(printer_id, None)
    for code, text in _notes.get(printer_id, {}).items():
        current[(source, code)] = Alarm(source, code, "serious", text)
    if current:
        muted = await suppressed(printer_id)
        current = {k: a for k, a in current.items() if k not in muted}
    off = await _file(printer_id, state, client, current) if current and source == "bambu" else set()
    if not current and not known:
        return []

    mono = _clock()
    new = [a for k, a in current.items() if k not in known]
    touch = [k for k in current if k in known and mono - known[k][1] >= TOUCH_EVERY_S]
    # Text that changed (a catalog update, or a row recorded before the code had text).
    retext = [k for k in current if k in known and known[k][3] != current[k].message]
    gone: list[tuple[str, str]] = []
    for k, entry in known.items():
        if k in current:
            entry[2] = None
        elif entry[2] is None:
            entry[2] = mono
        elif mono - entry[2] >= CLEAR_GRACE_S:
            gone.append(k)

    # Dismissed, back, and the print paused right after: it is why, so it shows.
    held = _held.get(printer_id, {})
    for k in [k for k, since in held.items() if mono - since > _PAUSED_BY_S]:
        held.pop(k)
    shown = [k for k in held if k in current and k in known and k not in off] if printer_id in _paused_at else []
    # Kept off the list by auto_clear, and back on it when it may be why the print stopped or nobody wants that any more.
    filed = _filed.setdefault(printer_id, {})
    hide = [k for k in off if k in known and k not in filed]
    back = [k for k in filed if k in current and k in known and k not in off]

    if new or touch or gone or retext or shown or hide or back:
        now = _now()
        async with database.async_session() as db:
            rows = []
            reopened: list[Alarm] = []
            newly_off = [current[k] for k in hide]
            for a in new:
                row = await _recently_cleared(db, printer_id, a, now)
                if row is not None:
                    row.cleared_at = None
                    row.last_seen = now
                    row.severity = a.severity
                    row.message = a.message[:2000]
                    row.full_code = a.full_code
                    rows.append((a.key, row))
                    reopened.append(a)
                    if a.key in off:
                        if row.dismissed_at is None:
                            _dismiss_row(row, now, auto_clear.BY)
                            newly_off.append(a)
                        continue
                    if row.dismissed_by == auto_clear.BY and (a.source, a.full_code) in auto_clear.STANDING:
                        row.dismissed_at = row.dismissed_by = row.acknowledged_at = row.acknowledged_by = None
                    if row.dismissed_at is not None and printer_id not in _paused_at:
                        _held.setdefault(printer_id, {})[a.key] = mono
                    continue
                row = PrinterAlarm(
                    printer_id=printer_id,
                    source=a.source,
                    code=a.code[:40],
                    severity=a.severity,
                    message=a.message[:2000],
                    full_code=a.full_code,
                    first_seen=now,
                    last_seen=now,
                )
                if a.key in off:
                    _dismiss_row(row, now, auto_clear.BY)
                    newly_off.append(a)
                db.add(row)
                rows.append((a.key, row))
            if touch:
                await db.execute(
                    update(PrinterAlarm).where(PrinterAlarm.id.in_([known[k][0] for k in touch])).values(last_seen=now)
                )
            for k in retext:
                a = current[k]
                await db.execute(
                    update(PrinterAlarm)
                    .where(PrinterAlarm.id == known[k][0])
                    .values(message=a.message[:2000], full_code=a.full_code)
                )
            if shown:
                await db.execute(
                    update(PrinterAlarm)
                    .where(PrinterAlarm.id.in_([known[k][0] for k in shown]))
                    .values(dismissed_at=None, dismissed_by=None, acknowledged_at=None, acknowledged_by=None)
                )
            if hide:
                await db.execute(
                    update(PrinterAlarm)
                    .where(PrinterAlarm.id.in_([known[k][0] for k in hide]), PrinterAlarm.dismissed_at.is_(None))
                    .values(dismissed_at=now, dismissed_by=auto_clear.BY)
                )
            if back:
                await db.execute(
                    update(PrinterAlarm)
                    .where(PrinterAlarm.id.in_([known[k][0] for k in back]), PrinterAlarm.dismissed_by == auto_clear.BY)
                    .values(dismissed_at=None, dismissed_by=None, acknowledged_at=None, acknowledged_by=None)
                )
            if gone:
                await db.execute(
                    update(PrinterAlarm).where(PrinterAlarm.id.in_([known[k][0] for k in gone])).values(cleared_at=now)
                )
            await db.commit()
            for key, row in rows:
                known[key] = [row.id, mono, None, row.message]
        for k in back:
            filed.pop(k, None)
        for k in off:
            filed[k] = current[k].full_code or k[1]
        for k in gone:
            filed.pop(k, None)
        if newly_off:
            await auto_clear.filed(printer_id, state, newly_off)
        if back:
            await auto_clear.shown(printer_id, state, [current[k] for k in back])
        new = [a for a in new if a not in reopened and a.key not in off]
        for k in touch:
            known[k][1] = mono
        for k in retext:
            known[k][3] = current[k].message
        for k in gone:
            known.pop(k, None)
        for k in shown:
            held.pop(k, None)
    if new:
        logger.warning(
            "[ALARM] printer %s: %s", printer_id, "; ".join(f"{a.severity} {a.code}: {a.message}" for a in new)
        )
        await _notify(printer_id, source, new)
    await _maybe_prune()
    return new


async def _note(printer_id: int, code: str, text: str, state=None, client=None) -> None:
    """Note something about a printer's last print, as an alarm.

    It stays until the printer starts a print or someone clears it, and a new
    note shows again after the last one was cleared.
    """
    _notes.setdefault(printer_id, {})[code] = text
    async with database.async_session() as db:
        await db.execute(
            update(PrinterAlarm)
            .where(
                PrinterAlarm.printer_id == printer_id, PrinterAlarm.code == code, PrinterAlarm.dismissed_at.is_not(None)
            )
            .where(
                PrinterAlarm.cleared_at.is_(None)
                | (PrinterAlarm.cleared_at >= _now() - timedelta(seconds=REOPEN_WITHIN_S))
            )
            .values(dismissed_at=None, dismissed_by=None, acknowledged_at=None, acknowledged_by=None)
        )
        await db.commit()
    if state is None:
        from backend.app.services.printer_manager import printer_manager

        state = printer_manager.get_status(printer_id)
    if state is not None:
        await observe(printer_id, state, client)


_LOOK = "Look at the printer's screen for a question or an error."
_NOT_STARTED_TEXT = {
    "waiting": f"The printer took the print but has not started it yet. {_LOOK}",
    "again": "The printer did not start the print it was sent. The job is back in the queue and will be sent again. "
    f"{_LOOK} If it happens again, turn the printer off and on.",
    "stopped": "The printer did not start the print it was sent. The queue tried several times and has stopped. "
    f"{_LOOK} Turn the printer off and on, then start the job again.",
}


async def print_not_started(printer_id: int, stage: str, state=None, client=None) -> None:
    """The queue sent a print and the printer has not started it: ``waiting`` for it, going to send it ``again``,
    or ``stopped`` sending it."""
    await _note(printer_id, NOT_STARTED, _NOT_STARTED_TEXT[stage], state, client)


def print_not_waited_for(printer_id: int) -> None:
    """Nobody waits for the print any more (it was cancelled): its note goes with the printer's next report."""
    if _notes.get(printer_id, {}).get(NOT_STARTED) == _NOT_STARTED_TEXT["waiting"]:
        _notes[printer_id].pop(NOT_STARTED)


async def print_ended(printer_id: int, hms_errors: list[dict], state=None, client=None) -> None:
    """A Bambu print failed. Notes it when none of the printer's codes says why.

    Bambu publishes no text for some codes, and its printers can show one of
    them for weeks, through prints that went well, so the code is named and not
    called the reason.
    """
    from backend.app.services.hms_errors import describe_fault, get_error_description, hms_wiki_code

    if client is None:
        from backend.app.services.printer_manager import printer_manager

        client = printer_manager.get_client(printer_id)
    if source_of(client) != "bambu":
        return
    silent: list[str] = []
    for e in hms_errors:
        if int(e.get("severity") or 4) > 2:
            continue
        full = str(e.get("full_code") or "").upper()
        short = hms_short_code(SimpleNamespace(attr=e.get("attr") or 0, code=str(e.get("code") or "")))
        if short in HMS_IGNORE or e.get("description") or describe_fault(full) or get_error_description(short):
            return
        silent.append(full or short)
    text = "The printer ended the print and did not say why."
    if silent:
        code = min(silent)
        text += f" The only code it shows is {hms_wiki_code(code) or code}, which Bambu Lab publishes no text for."
        if about := _INTERNAL_ABOUT.get(code[:8]):
            text += f" {about}"
    text += " Look at the printer's screen. If the next print does not start either, turn the printer off and on."
    await _note(printer_id, UNEXPLAINED, text, state, client)


async def _recently_cleared(db, printer_id: int, a: Alarm, now: datetime) -> PrinterAlarm | None:
    """The alarm's own row if the printer cleared it less than REOPEN_WITHIN_S ago, or during the present print
    after someone dismissed it, unless it is what paused the print (_stops_print)."""
    recent = now - timedelta(seconds=REOPEN_WITHIN_S)
    row = (
        await db.execute(
            select(PrinterAlarm)
            .where(
                PrinterAlarm.printer_id == printer_id,
                PrinterAlarm.source == a.source,
                PrinterAlarm.code == a.code[:40],
                PrinterAlarm.cleared_at.is_not(None),
                PrinterAlarm.cleared_at >= min(recent, _print_began.get(printer_id) or recent),
            )
            .order_by(PrinterAlarm.cleared_at.desc(), PrinterAlarm.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None or row.cleared_at >= recent:
        return row
    if row.dismissed_at is None or a.code in _NOTES or _stops_print(printer_id, a):
        return None
    return row


async def _notify(printer_id: int, source: str, new: list[Alarm]) -> None:
    if source == "bambu":
        return  # main.py's HMS handler already notifies
    # Prints that failed or never started have notifications of their own.
    new = [a for a in new if a.code not in _NOTES]
    worth = [a for a in new if a.severity in ("fatal", "serious") or (a.source, a.code) == ("prusalink", "attention")]
    if not worth:
        return
    from backend.app.models.printer import Printer
    from backend.app.services.notification_service import notification_service

    try:
        async with database.async_session() as db:
            printer = await db.get(Printer, printer_id)
            name = printer.name if printer else f"Printer {printer_id}"
            for a in worth:
                await notification_service.on_printer_error(printer_id, name, "Printer alarm", db, a.message)
    except Exception as e:  # noqa: BLE001
        logger.warning("[ALARM] notification failed for printer %s: %s", printer_id, e)


async def _maybe_prune() -> None:
    global _last_prune
    mono = _clock()
    if _last_prune and mono - _last_prune < _PRUNE_EVERY_S:
        return
    _last_prune = mono
    try:
        cutoff = _now() - timedelta(days=RETENTION_DAYS)
        async with database.async_session() as db:
            await db.execute(
                delete(PrinterAlarm).where(PrinterAlarm.cleared_at.is_not(None), PrinterAlarm.cleared_at < cutoff)
            )
            await db.commit()
    except Exception as e:  # noqa: BLE001
        logger.debug("[ALARM] prune failed: %s", e)


async def acknowledge(alarm_ids: list[int] | None, printer_id: int | None, who: str | None) -> int:
    """Acknowledge alarms by id, or every unacknowledged alarm of a printer."""
    async with database.async_session() as db:
        q = update(PrinterAlarm).where(PrinterAlarm.acknowledged_at.is_(None))
        if alarm_ids is not None:
            q = q.where(PrinterAlarm.id.in_(alarm_ids))
        if printer_id is not None:
            q = q.where(PrinterAlarm.printer_id == printer_id)
        res = await db.execute(q.values(acknowledged_at=_now(), acknowledged_by=(who or None)))
        await db.commit()
    return res.rowcount or 0


async def dismiss(alarm_ids: list[int], who: str | None) -> int:
    """Dismiss alarms: they leave the active list (and count as acknowledged) while the printer still reports them.

    During a print they stay away until it ends. Otherwise the printer clearing
    the code and reporting it again after REOPEN_WITHIN_S makes a new alarm.
    """
    if not alarm_ids:
        return 0
    now = _now()
    async with database.async_session() as db:
        res = await db.execute(
            update(PrinterAlarm)
            .where(PrinterAlarm.id.in_(alarm_ids), PrinterAlarm.dismissed_at.is_(None))
            .values(dismissed_at=now, dismissed_by=(who or None))
        )
        await db.execute(
            update(PrinterAlarm)
            .where(PrinterAlarm.id.in_(alarm_ids), PrinterAlarm.acknowledged_at.is_(None))
            .values(acknowledged_at=now, acknowledged_by=(who or None))
        )
        await db.commit()
    return res.rowcount or 0


async def suppressed(printer_id: int) -> frozenset[tuple[str, str]]:
    """The (source, code) pairs nobody wants alerts for on this printer. Cached."""
    out = _suppressed.get(printer_id)
    if out is None:
        async with database.async_session() as db:
            rows = (
                await db.execute(
                    select(AlarmSuppression.source, AlarmSuppression.code).where(
                        AlarmSuppression.printer_id == printer_id
                    )
                )
            ).all()
        out = _suppressed[printer_id] = frozenset((r[0], r[1]) for r in rows)
    return out


async def suppress(printer_id: int, source: str, code: str, message: str | None, who: str | None) -> AlarmSuppression:
    """Stop alerting about one code on one printer, and dismiss its open alarms. Idempotent."""
    async with database.async_session() as db:
        row = (
            await db.execute(
                select(AlarmSuppression).where(
                    AlarmSuppression.printer_id == printer_id,
                    AlarmSuppression.source == source,
                    AlarmSuppression.code == code,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = AlarmSuppression(
                printer_id=printer_id,
                source=source,
                code=code[:40],
                message=(message or None) and message[:2000],
                created_by=(who or None),
                created_at=_now(),
            )
            db.add(row)
        open_ids = (
            (
                await db.execute(
                    select(PrinterAlarm.id).where(
                        PrinterAlarm.printer_id == printer_id,
                        PrinterAlarm.source == source,
                        PrinterAlarm.code == code,
                        PrinterAlarm.cleared_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        await db.commit()
        await db.refresh(row)
    _suppressed.pop(printer_id, None)
    await dismiss(list(open_ids), who)
    logger.info("[ALARM] printer %s: %s %s suppressed by %s", printer_id, source, code, who or "someone")
    return row


async def unsuppress(suppression_id: int) -> AlarmSuppression | None:
    """Alert about a suppressed code again. Returns the removed suppression, or None."""
    async with database.async_session() as db:
        row = await db.get(AlarmSuppression, suppression_id)
        if row is None:
            return None
        printer_id = row.printer_id
        await db.delete(row)
        # Alerts are wanted again: the code's recent alarm reopens unseen, not dismissed.
        recent = _now() - timedelta(seconds=REOPEN_WITHIN_S)
        await db.execute(
            update(PrinterAlarm)
            .where(
                PrinterAlarm.printer_id == printer_id,
                PrinterAlarm.source == row.source,
                PrinterAlarm.code == row.code,
                PrinterAlarm.cleared_at.is_not(None),
                PrinterAlarm.cleared_at >= min(recent, _print_began.get(printer_id) or recent),
            )
            .values(dismissed_at=None, dismissed_by=None, acknowledged_at=None, acknowledged_by=None)
        )
        await db.commit()
    _suppressed.pop(printer_id, None)
    return row


def forget(printer_id: int) -> None:
    """Drop a printer's cached open alarms (printer deleted or reconfigured)."""
    _open.pop(printer_id, None)
    for kept in (_suppressed, _notes, _print_began, _paused_at, _held, _filed):
        kept.pop(printer_id, None)


def reset() -> None:
    """Tests: clear the in-memory cache."""
    global _last_prune
    _open.clear()
    _suppressed.clear()
    _notes.clear()
    _print_began.clear()
    _paused_at.clear()
    _held.clear()
    _filed.clear()
    _locks.clear()
    _last_prune = 0.0
