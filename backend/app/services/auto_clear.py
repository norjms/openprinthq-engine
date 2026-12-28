"""Alerts a printer may clear by itself (OpenPrintHQ farm feature).

Some alerts stop a print although nothing is wrong with it: an H2C whose toolhead
camera is broken pauses every print about two minutes in ("Toolhead Camera
initialization failed. This print can still continue"), and a build plate from
another maker has no marker to find. Someone picks such an alert for one printer,
and from then on the engine tells the printer to go on, as a person would.

A wrong resume can ruin a print or a printer, so all of this has to hold:

- the alert is one of ``OFFERED``: what the printer's own screen lets you ignore,
  and only about its cameras and the kind of build plate. ``KEPT_OUT`` says what
  is not offered and why;
- the printer is paused, the pause began in the first ``WINDOW_S`` of the print,
  and the alert came with the pause (``SAME_MOMENT_S``), so a pause somebody
  pressed is left alone;
- nothing else can be the reason: another alert that came with the pause, a fatal
  one, one about heat, a door, motion, the nozzle or filament, or a pause stage
  that names such a cause. An alert the printer had been printing through is not
  what paused it: the H2C reports its nozzle camera 40 seconds before each pause;
- nobody has sent the printer a pause or a stop since;
- there were fewer than ``MAX_TRIES`` in this print. After that the alert stays up.

It looks ``FIRST_LOOK_S`` after a pause and then every ``CHECK_EVERY_S``. Every
pause it acted on, or left alone although the alert was picked, is one row in
``alarm_auto_clear_events``.

``STANDING`` are alerts that stop nothing and stay up for the whole print: the
H2C reports its nozzle camera about 80 seconds into every print, and prints on.
A picked one is only taken off the list. The alarm feed files it as dismissed
the moment it comes (``hidden()``), so it never shows and nobody is told; the
printer is sent nothing, since it would report the alert again seconds later. It
shows after all when the print stands still and nothing else says why.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, update

from backend.app.core import database
from backend.app.core.tasks import spawn_background_task
from backend.app.models.printer_alarm import AlarmAutoClear, AlarmAutoClearEvent, PrinterAlarm
from backend.app.services import alarm_feed
from backend.app.services.hms_actions import get_actions_for_error_code
from backend.app.services.hms_errors import describe_fault

logger = logging.getLogger(__name__)

CHECK_EVERY_S = 30.0
FIRST_LOOK_S = 5.0
# The H2C's camera alert came 117 to 207 seconds after the start in all of its 22 prints. Heating a chamber first
# can put minutes before the same check.
WINDOW_S = 20 * 60.0
MAX_TRIES = 3
SAME_MOMENT_S = 10.0
# A code that is away this long is not the same standing alert when it comes back. Clearing alerts on the hub empties
# the list until the printer's next report.
FORGET_AFTER_S = 60.0
RETENTION_DAYS = 90
# Who the alarm feed says dismissed an alert that was cleared this way.
BY = "Cleared by itself"

# A standing alert may be why a print stopped when it came this shortly before the pause.
PAUSED_BY_S = 60.0
# The printer's reason for a pause can come a report later than the pause (1.3 seconds on an H2C).
REASON_WITHIN_S = 10.0

_CAMERA = "The print goes on without the checks that camera makes."
_PLATE = "Check that the plate is on and straight: this alert can also mean that it isn't."

# (source, code) -> what to know before picking it. Bambu codes are print_error codes that Bambu's own error window
# offers "Ignore this and resume" for (tests/unit/test_auto_clear.py checks that against the catalogue).
OFFERED: dict[tuple[str, str], str] = {
    ("bambu", "0500_8092"): _CAMERA,  # toolhead camera didn't start
    ("bambu", "0C00_8034"): _CAMERA,  # live view camera didn't start
    ("bambu", "0500_8072"): _CAMERA,  # live view camera blocked
    ("bambu", "0500_8084"): _CAMERA,  # live view camera dirty
    ("bambu", "0500_8085"): _CAMERA,  # toolhead camera obstructed
    ("bambu", "0500_8086"): _CAMERA,  # toolhead camera dirty
    ("bambu", "0500_808F"): _CAMERA,  # nozzle camera dirty
    ("bambu", "0500_8087"): _CAMERA,  # BirdsEye camera obstructed
    ("bambu", "0500_8088"): _CAMERA,  # BirdsEye camera dirty
    ("bambu", "0500_8051"): "The print goes on with the bed temperature of the plate it was sliced for.",
    ("bambu", "0500_8062"): _PLATE,  # plate marker not found, or an unknown plate
    ("elegoo", "25"): _CAMERA,
    ("anycubic", "11401"): _CAMERA,
    ("anycubic", "11403"): _CAMERA,
}

# The same for alerts that don't stop a print. By the full code: 0C00_0014 is also a missing cutting base.
STANDING: dict[tuple[str, str], str] = {
    ("bambu", "0C00010000020014"): "It doesn't stop the print. OpenPrintHQ takes it off the list each time it comes, "
    "and you see it only if the print stops and nothing else says why.",  # nozzle camera malfunctioning
}
# A model has the nozzle camera when Bambu's list has this for it (nozzle camera dirty).
_NOZZLE_CAMERA = "0500_808F"

KEPT_OUT: list[dict[str, str]] = [
    {"what": "Heat, fans and fire", "why": "going on could overheat the printer"},
    {"what": "Doors and covers", "why": "somebody may have a hand inside"},
    {"what": "Collisions, homing and motors", "why": "going on could damage the printer"},
    {"what": "A missing or crooked build plate", "why": "the nozzle could hit the bed or the plate"},
    {"what": "Nozzle clumps, clogs, spaghetti and a bad first layer", "why": "the print is already going wrong"},
    {"what": "A wrong or missing nozzle or hotend", "why": "the wrong size or a loose hotend can ruin both"},
    {"what": "Filament that ran out or didn't load", "why": "the print would go on without plastic"},
    {"what": "Laser and cutter alerts", "why": "they need somebody there"},
    {"what": "Codes the maker doesn't explain", "why": "nobody can tell what they mean"},
]

# A plain resume is known to work for these: on an H2C five times out of five, and the alert stayed away for the rest
# of the print. For the others a resume makes the printer look again and pause again (#1869), so "ignore" comes first.
_RESUME_FIRST = frozenset({"0500_8092"})

# Pause stages that name a cause of their own (bambu_mqtt.STAGE_NAMES).
_OWN_CAUSE_STAGES = frozenset({6, 17, 20, 21, 23, 26, 27, 28, 32, 33, 34, 35})
# What must not be reported at all, by its text, however long the printer has been printing through it.
_NEVER_WITH = re.compile(
    r"temperature|overheat|heating|heater|\bfire\b|flame|smoke|burn|\bdoor\b|\bcover\b|\blid\b|collision|collide|homing|"
    r"\bhome\b|\bax[ie]s\b|motor|step loss|clump|clog|jam|wrapped|covered with|pile|spaghetti|air print|foreign object|"
    r"first layer|warp|fell off|fallen|detached|came loose|not installed|run out|ran out|runout",
    re.I,
)
# Maintenance reminders ("clean and lubricate the X-axis linear rail"), and the camera codes Bambu lists without text.
_REMINDER, _CAMERA_SILENT = "050104000003", "05000600"
_VERIFY_FAILED = "0500050000010007"  # about commands, not about the print; the engine's own unsigned ones raise it

_ACTIVE = alarm_feed._ACTIVE_STATES


@dataclass(frozen=True)
class Fault:
    source: str
    code: str  # the alarm feed's
    full: str  # what the printer's commands name it by, "" off Bambu
    text: str
    fatal: bool
    # Bambu keeps the one fault it stopped for in print_error; the rest of its list are conditions.
    stopped_for: bool
    job_id: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.code)

    @property
    def id(self) -> str:
        return self.full or self.code


@dataclass
class _Seen:
    """Since when a fault is reported. Away for less than FORGET_AFTER_S keeps ``first``; ``since`` starts again."""

    first: float
    since: float
    gone: float | None = None


@dataclass
class _Print:
    """What is known of the print a printer is on."""

    tries: int = 0
    # monotonic seconds; None when it was already paused the first time it was seen
    paused_at: float | None = None
    paused: bool = False
    tried_at: float | None = None
    tried: Fault | None = None
    # This pause's row in alarm_auto_clear_events, and whether it still waits for how it ended.
    event_id: int | None = None
    trying: bool = False
    # This pause is left to a person, whatever the printer reports later.
    left: bool = False
    # The printer gave a reason for this pause (it can leave the list again while the print still stands).
    explained: bool = False
    # The standing alerts taken off the list in this print, so each is recorded once.
    filed: set[str] = field(default_factory=set)
    seen: dict[str, _Seen] = field(default_factory=dict)


@dataclass(frozen=True)
class Verdict:
    act: Fault | None = None
    # A picked alert is up and is left alone: which, and why (a sentence for a person).
    left: Fault | None = None
    why: str = ""
    gave_up: bool = False


_prints: dict[int, _Print] = {}
_rules: dict[int, frozenset[tuple[str, str]]] = {}
_locks: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
_last_prune = 0.0


def _clock() -> float:
    """Monotonic seconds; tests replace this."""
    return time.monotonic()


def reset() -> None:
    """Tests: forget everything held in memory."""
    global _last_prune
    _last_prune = 0.0
    for kept in (_prints, _rules, _locks):
        kept.clear()


def forget(printer_id: int) -> None:
    for kept in (_prints, _rules, _locks):
        kept.pop(printer_id, None)


def _lock(printer_id: int) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    held = _locks.get(printer_id)
    if held is None or held[0] is not loop:
        held = _locks[printer_id] = (loop, asyncio.Lock())
    return held[1]


# ---------------------------------------------------------------- what the printer reports


def faults(state, source: str | None) -> list[Fault]:
    """Everything the printer reports now, the codes without a text included. Pure."""
    if source is None:
        return []
    if source != "bambu":
        return [
            Fault(a.source, a.code, "", a.message, a.severity == "fatal", True)
            for a in alarm_feed.active_alarms(state, source)
        ]
    out: list[Fault] = []
    for err in getattr(state, "hms_errors", None) or []:
        full = str(getattr(err, "full_code", "") or "").upper()
        severity = int(getattr(err, "severity", 0) or 0)
        try:
            short = alarm_feed.hms_short_code(err)
        except (TypeError, ValueError):
            continue
        if full == _VERIFY_FAILED or severity == 4 or short in alarm_feed.HMS_IGNORE:
            continue
        text = getattr(err, "description", None) or describe_fault(full) or ""
        out.append(Fault("bambu", short, full, text, severity == 1, len(full) == 8, getattr(err, "job_id", None)))
    return out


def _says(f: Fault) -> str:
    return (f.text.split(". ")[0].rstrip(".") if f.text else "") or f"code {f.id}"


def decide(
    p: _Print,
    now: list[Fault],
    picked: frozenset[tuple[str, str]],
    *,
    began_ago: float | None,
    mono: float,
    stage: int = -1,
    held: bool = False,
    person: str | None = None,
) -> Verdict:
    """Whether a paused print may be sent on. Pure; see the module's text for the rules.

    ``began_ago``: seconds since the print began, None when nobody knows. ``person``: the last pause or stop
    somebody sent the printer since it paused.
    """
    target = next((f for f in now if f.key in picked and f.key in OFFERED and f.stopped_for), None)
    if target is None:
        return Verdict()

    def left(why: str) -> Verdict:
        return Verdict(left=target, why=why)

    if p.paused_at is None or began_ago is None:
        return left("OpenPrintHQ didn't see the print stop, so it can't tell what stopped it")
    new = _Seen(mono, mono)
    if abs(p.seen.get(target.id, new).since - p.paused_at) > SAME_MOMENT_S:
        return left("The print was paused already when this alert came, or the alert was there before the pause")
    if began_ago - (mono - p.paused_at) > WINDOW_S:
        return left(f"It came after the first {int(WINDOW_S // 60)} minutes of the print")
    if person:
        return left(f"{person} was pressed in OpenPrintHQ")
    if held:
        return left("The printer is on hold after a failed print")
    if stage in _OWN_CAUSE_STAGES:
        from backend.app.services.bambu_mqtt import get_stage_name

        return left(f"The printer gives another reason too: {get_stage_name(stage)}")
    for f in now:
        if f is target or f.full.startswith(_REMINDER):
            continue
        if f.fatal or (f.text and _NEVER_WITH.search(f.text)):
            return left(f"The printer also reports: {_says(f)}")
        if f.stopped_for and f.source == "bambu":
            return left(f"A second alert stopped it too: {_says(f)}")
        if f.key in picked or f.full.startswith(_CAMERA_SILENT) or "camera" in f.text.lower():
            continue
        if p.seen.get(f.id, new).first > p.paused_at - SAME_MOMENT_S:
            return left(f"Another alert came with it: {_says(f)}")
    if p.tries >= MAX_TRIES:
        return Verdict(left=target, why=f"It came back after {MAX_TRIES} tries", gave_up=True)
    return Verdict(act=target)


# ---------------------------------------------------------------- alerts that stop nothing


def rule_key(source: str, code: str, full_code: str | None) -> tuple[str, str] | None:
    """What an alert of the feed is picked by, or None when it can't be: its code, or the full one of a standing alert."""
    full = (source, (full_code or "").upper())
    return full if full in STANDING else (source, code) if (source, code) in OFFERED else None


def _may_be_why(p: _Print | None, f: Fault, now: list[Fault], mono: float, person: str | None) -> bool:
    """Whether a standing alert could be what the print stopped for: it came with the pause, the printer gives no
    other reason, and nobody pressed Pause or Stop. Pure."""
    if p is None or not p.paused or p.explained or person or any(x.stopped_for for x in now):
        return False
    if p.paused_at is None:
        return True  # paused before the engine was there: nobody knows what came first
    first = p.seen[f.id].first if f.id in p.seen else mono
    return -PAUSED_BY_S < first - p.paused_at <= REASON_WITHIN_S < mono - p.paused_at


async def hidden(printer_id: int, state, client) -> frozenset[str]:
    """The full codes of the picked standing alerts the printer reports now and that nobody has to see."""
    source = alarm_feed.source_of(client)
    mine = {code for s, code in await picks(printer_id) if s == source and (s, code) in STANDING}
    if not mine:
        return frozenset()
    now = faults(state, source)
    up = [f for f in now if f.full in mine and not f.fatal]
    if not up:
        return frozenset()
    p = _prints.get(printer_id)
    if str(getattr(state, "state", "") or "").upper() != "PAUSE":
        p = None
    person = _person(printer_id, client, p)[0] if p is not None else None
    mono = _clock()
    return frozenset(f.full for f in up if not _may_be_why(p, f, now, mono, person))


def hides(printer_id: int, full_code: str | None) -> bool:
    """Whether this alert is off the list by itself, so its notification stays out too. The feed looked just before."""
    return ("bambu", (full_code or "").upper()) in alarm_feed.filed_by_itself(printer_id)


async def filed(printer_id: int, state, alarms: list[alarm_feed.Alarm]) -> None:
    """The feed took these off the list by itself: one row for each in a print."""
    p = _prints.get(printer_id)
    for a in alarms:
        code = a.full_code or a.code
        if p is not None and code in p.filed:
            continue
        if p is not None:
            p.filed.add(code)
        logger.info("[AUTO-CLEAR] printer %s: %s stops nothing, off the list: %s", printer_id, code, a.message)
        f = Fault(a.source, code, code, a.message, False, False)
        await _record(printer_id, state, f, tries=0, result="cleared")


async def shown(printer_id: int, state, alarms: list[alarm_feed.Alarm]) -> None:
    """The feed put these back on the list. Says so, unless somebody turned them off here."""
    mine = await picks(printer_id)
    for a in alarms:
        code = a.full_code or a.code
        if (a.source, code) not in mine:
            continue
        why = "The print stands still, and the printer gives no other reason"
        logger.info("[AUTO-CLEAR] printer %s: %s shows after all. %s", printer_id, code, why)
        f = Fault(a.source, code, code, a.message, False, False)
        await _record(printer_id, state, f, tries=0, result="left_alone", why=why)
        await _notify(printer_id, a.message)


# ---------------------------------------------------------------- following the print


def _track(p: _Print, now: list[Fault], mono: float) -> None:
    here = {f.id for f in now}
    for i in here:
        known = p.seen.get(i)
        if known is None:
            p.seen[i] = _Seen(mono, mono)
        elif known.gone is not None:
            known.since, known.gone = mono, None
    for i in [i for i in p.seen if i not in here]:
        known = p.seen[i]
        if known.gone is None:
            known.gone = mono
        elif mono - known.gone > FORGET_AFTER_S:
            del p.seen[i]


async def observe(printer_id: int, state, client=None) -> None:
    """Runs on every status change, after the alarm feed's. In memory only, unless a try has come out."""
    if client is None:
        from backend.app.services.printer_manager import printer_manager

        client = printer_manager.get_client(printer_id)
    source = alarm_feed.source_of(client)
    if source is None or not getattr(state, "connected", False):
        return
    now = str(getattr(state, "state", "") or "").upper()
    if now in ("", "UNKNOWN"):
        return
    mono = _clock()
    p = _prints.get(printer_id)
    first = p is None
    if p is None:
        p = _prints[printer_id] = _Print()
    reported = faults(state, source)
    _track(p, reported, mono)
    if now == "PAUSE":
        p.explained = any(f.stopped_for for f in reported) or (p.paused and p.explained)
        if p.paused:
            return
        p.paused, p.paused_at = True, None if first else mono
        p.event_id, p.trying, p.left = None, False, False
        if await picks(printer_id):
            _look_in(printer_id, FIRST_LOOK_S)
        return
    went_on = now in _ACTIVE
    tried, event_id, trying = p.tried, p.event_id, p.trying
    p.paused, p.paused_at, p.trying = False, None, False
    if not went_on:
        p.tries, p.tried, p.tried_at = 0, None, None
        p.filed.clear()
    if trying and tried is not None:
        await _save(event_id, result="went_on" if went_on else "ended")
        if went_on:
            logger.info("[AUTO-CLEAR] printer %s: %s cleared, the print went on", printer_id, tried.code)
            await _off_the_list(printer_id, tried)


def _look_in(printer_id: int, seconds: float) -> None:
    async def look() -> None:
        await asyncio.sleep(seconds)
        await check(printer_id)

    spawn_background_task(look(), name=f"auto-clear-{printer_id}")


async def loop() -> None:
    """Every CHECK_EVERY_S, every paused printer."""
    while True:
        await asyncio.sleep(CHECK_EVERY_S)
        for printer_id in [i for i, p in _prints.items() if p.paused]:
            try:
                await check(printer_id)
            except Exception as e:  # noqa: BLE001 - one printer must not stop the others
                logger.warning("[AUTO-CLEAR] printer %s: %s", printer_id, e)
        await _maybe_prune()


def _person(printer_id: int, client, p: _Print) -> tuple[str | None, bool]:
    """The pause or stop somebody sent since the printer paused (a signed one can be under way for most of a minute
    before that), and whether another step of theirs is still on its way."""
    from backend.app.services.print_control import stopped_by_user

    if stopped_by_user(printer_id):
        return "Stop", False
    sent = getattr(client, "control_sent", None)
    if not isinstance(sent, dict) or p.paused_at is None:
        return None, False
    for command, word in (("stop", "Stop"), ("pause", "Pause")):
        if sent.get(command, 0.0) > p.paused_at - 60.0:
            return word, False
    after = max(p.paused_at, p.tried_at or 0.0)
    theirs = [sent[c] for c in ("resume", "ignore", "ams_control") if sent.get(c, 0.0) > after]
    return None, bool(theirs) and _clock() - max(theirs) < CHECK_EVERY_S


async def check(printer_id: int) -> None:
    """Look at one printer, and send it on when everything in decide() holds."""
    mine = await picks(printer_id)
    if not mine:
        return
    async with _lock(printer_id):
        from backend.app.services import bambu_signed_control
        from backend.app.services.failure_detection import is_held
        from backend.app.services.printer_manager import printer_manager

        p = _prints.get(printer_id)
        state, client = printer_manager.get_status(printer_id), printer_manager.get_client(printer_id)
        if p is None or not p.paused or p.left or state is None or client is None:
            return
        if not getattr(state, "connected", False) or str(getattr(state, "state", "")).upper() != "PAUSE":
            return
        mono = _clock()
        if p.tried_at is not None and p.trying and mono - p.tried_at < CHECK_EVERY_S - FIRST_LOOK_S:
            return
        # A command still being signed would reach the printer after what this one does.
        if bambu_signed_control.busy(getattr(client, "serial_number", "") or ""):
            return
        person, on_its_way = _person(printer_id, client, p)
        if on_its_way:
            return
        began = alarm_feed.print_began(printer_id)
        verdict = decide(
            p,
            faults(state, alarm_feed.source_of(client)),
            mine,
            began_ago=None if began is None else (alarm_feed._now() - began).total_seconds(),
            mono=mono,
            stage=getattr(state, "stg_cur", -1),
            held=is_held(printer_id),
            person=person,
        )
        if verdict.left is not None:
            await _leave(printer_id, p, state, verdict)
        elif verdict.act is not None:
            await _try(printer_id, p, state, client, verdict.act)


def _send(client, f: Fault, nth: int) -> tuple[bool, str]:
    """Tell the printer to go on. Returns whether it was sent, and which way."""
    if f.source == "bambu":
        ways = ("resume", "ignore") if f.code in _RESUME_FIRST else ("ignore",)
        if ways[nth % len(ways)] == "ignore":
            return bool(client.execute_hms_action(f.full, "IGNORE_RESUME", f.job_id)), "ignore"
    return bool(client.resume_print()), "resume"


async def _try(printer_id: int, p: _Print, state, client, f: Fault) -> None:
    sent, way = _send(client, f, p.tries)
    if not sent:
        logger.warning("[AUTO-CLEAR] printer %s: could not send %s for %s", printer_id, way, f.code)
        return
    p.tries += 1
    p.tried, p.tried_at, p.trying = f, _clock(), True
    logger.info(
        "[AUTO-CLEAR] printer %s: %s (%s) paused the print, sent %s, try %d of %d; stage %s, also reported: %s",
        printer_id,
        f.code,
        _says(f),
        way,
        p.tries,
        MAX_TRIES,
        getattr(state, "stg_cur", None),
        ", ".join(x.id for x in faults(state, f.source) if x.id != f.id) or "nothing",
    )
    # The loop's own turn can come just too soon after a try, and the next would be most of a minute away.
    _look_in(printer_id, CHECK_EVERY_S)
    if p.event_id is None:
        p.event_id = await _record(printer_id, state, f, tries=1)
    else:
        await _save(p.event_id, tries=AlarmAutoClearEvent.tries + 1)


async def _leave(printer_id: int, p: _Print, state, v: Verdict) -> None:
    f, result = v.left, "gave_up" if v.gave_up else "left_alone"
    assert f is not None
    p.left, p.trying = True, False
    logger.info("[AUTO-CLEAR] printer %s: %s stays up. %s", printer_id, f.code, v.why)
    if p.event_id is None:
        p.event_id = await _record(printer_id, state, f, tries=0, result=result, why=v.why)
    else:
        await _save(p.event_id, result=result, why=v.why)
    if f.source != "bambu" or f.key in await alarm_feed.suppressed(printer_id):
        return
    # Its notification was held back while this looked after it (expects()).
    await _notify(printer_id, f.text or _says(f))


async def _notify(printer_id: int, text: str) -> None:
    from backend.app.models.printer import Printer
    from backend.app.services.notification_service import notification_service

    try:
        async with database.async_session() as db:
            printer = await db.get(Printer, printer_id)
            name = printer.name if printer else f"Printer {printer_id}"
            await notification_service.on_printer_error(printer_id, name, "Printer alarm", db, text)
    except Exception as e:  # noqa: BLE001
        logger.warning("[AUTO-CLEAR] notification failed for printer %s: %s", printer_id, e)


def expects(printer_id: int, source: str, code: str) -> bool:
    """Whether this alert paused the print just now and will be cleared here, so nobody needs to hear of it yet.

    True only once the pause was seen; if the alert then stays up, _leave() sends the notification."""
    p = _prints.get(printer_id)
    return (
        p is not None
        and p.paused
        and not p.left
        and (source, code) in OFFERED
        and (source, code) in _rules.get(printer_id, frozenset())
    )


# ---------------------------------------------------------------- what is kept


async def _record(printer_id: int, state, f: Fault, *, tries: int, result: str = "trying", why: str = "") -> int:
    async with database.async_session() as db:
        row = AlarmAutoClearEvent(
            printer_id=printer_id,
            source=f.source,
            code=f.code,
            message=(f.text or _says(f))[:2000],
            job=(str(getattr(state, "subtask_name", "") or "")[:255] or None),
            at=alarm_feed._now(),
            tries=tries,
            result=result,
            why=why or None,
        )
        db.add(row)
        await db.commit()
        return row.id


async def _save(event_id: int | None, **values) -> None:
    if event_id is None:
        return
    async with database.async_session() as db:
        await db.execute(update(AlarmAutoClearEvent).where(AlarmAutoClearEvent.id == event_id).values(**values))
        await db.commit()


async def _off_the_list(printer_id: int, f: Fault) -> None:
    """The alert is dealt with: it leaves the active list now, not when the feed's grace is over."""
    async with database.async_session() as db:
        ids = (
            (
                await db.execute(
                    select(PrinterAlarm.id).where(
                        PrinterAlarm.printer_id == printer_id,
                        PrinterAlarm.source == f.source,
                        PrinterAlarm.code == f.code,
                        PrinterAlarm.cleared_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
    await alarm_feed.dismiss(list(ids), BY)


async def _maybe_prune() -> None:
    global _last_prune
    mono = _clock()
    if _last_prune and mono - _last_prune < 86400:
        return
    _last_prune = mono
    try:
        async with database.async_session() as db:
            old = alarm_feed._now() - timedelta(days=RETENTION_DAYS)
            await db.execute(delete(AlarmAutoClearEvent).where(AlarmAutoClearEvent.at < old))
            await db.commit()
    except Exception as e:  # noqa: BLE001
        logger.debug("[AUTO-CLEAR] prune failed: %s", e)


# ---------------------------------------------------------------- what somebody picked


async def picks(printer_id: int) -> frozenset[tuple[str, str]]:
    """The (source, code) pairs somebody picked for this printer. Cached."""
    out = _rules.get(printer_id)
    if out is None:
        async with database.async_session() as db:
            rows = (
                await db.execute(
                    select(AlarmAutoClear.source, AlarmAutoClear.code).where(AlarmAutoClear.printer_id == printer_id)
                )
            ).all()
        out = _rules[printer_id] = frozenset((r[0], r[1]) for r in rows)
    return out


async def pick(printer_id: int, source: str, code: str, on: bool, who: str | None = None) -> None:
    """Clear this alert by itself on this printer from now on, or stop doing that. ValueError for one not offered."""
    if on and (source, code) not in OFFERED and (source, code) not in STANDING:
        raise ValueError("This alert always waits for somebody")
    async with database.async_session() as db:
        mine = (
            AlarmAutoClear.printer_id == printer_id,
            AlarmAutoClear.source == source,
            AlarmAutoClear.code == code,
        )
        row = (await db.execute(select(AlarmAutoClear).where(*mine))).scalar_one_or_none()
        if on and row is None:
            db.add(
                AlarmAutoClear(
                    printer_id=printer_id,
                    source=source,
                    code=code,
                    created_at=alarm_feed._now(),
                    created_by=(who or None) and who[:100],
                )
            )
        elif not on and row is not None:
            await db.delete(row)
        await db.commit()
    _rules.pop(printer_id, None)
    await picks(printer_id)
    logger.info(
        "[AUTO-CLEAR] printer %s: %s %s turned %s by %s",
        printer_id,
        source,
        code,
        "on" if on else "off",
        who or "someone",
    )
    if (source, code) in STANDING:
        # One that is up now leaves the list, or comes back to it, at once.
        from backend.app.services.printer_manager import printer_manager

        state, client = printer_manager.get_status(printer_id), printer_manager.get_client(printer_id)
        if state is not None and client is not None:
            await alarm_feed.observe(printer_id, state, client)


def offered_on(source: str, serial: str | None) -> list[str]:
    """The codes that can be picked for a printer: the ones its model can report."""
    codes = [c for s, c in (*OFFERED, *STANDING) if s == source]
    if source != "bambu":
        return codes
    model = (serial or "")[:3].upper()

    def knows(code: str) -> bool:
        return bool(get_actions_for_error_code(model, code.replace("_", "")))

    if not any(knows(c) for c in codes):
        # Bambu's list of buttons leaves out some models (H3C, P3C): then its list of texts says what they report. A
        # model it does list, with none of these (A1), reports none.
        from backend.app.services import hms_actions

        return [] if model in hms_actions._actions else codes
    # The camera alert that stops the H2C is on Bambu's list for every model; it needs a toolhead camera.
    also = {"0500_8092": "0500_8085", **{c: _NOZZLE_CAMERA for _, c in STANDING}}
    return [c for c in codes if knows(c) or (c in also and knows(also[c]))]


async def overview(db, printer_id: int, source: str, serial: str | None) -> dict:
    """What can be picked for a printer, what is, and what was done lately."""
    mine = await picks(printer_id)
    notes = {**OFFERED, **STANDING}
    seen: dict[str, tuple[int, datetime | None]] = {}
    for code, full_code, n, last in (
        await db.execute(
            select(PrinterAlarm.code, PrinterAlarm.full_code, func.count(), func.max(PrinterAlarm.first_seen))
            .where(PrinterAlarm.printer_id == printer_id, PrinterAlarm.source == source)
            .group_by(PrinterAlarm.code, PrinterAlarm.full_code)
        )
    ).all():
        key = rule_key(source, code, full_code)
        if key is not None:
            had = seen.get(key[1], (0, None))
            seen[key[1]] = (had[0] + int(n), max(filter(None, (had[1], last)), default=None))
    codes = offered_on(source, serial)
    codes += [c for s, c in notes if s == source and c not in codes and (c in seen or (s, c) in mine)]
    choices = []
    for code in codes:
        full = code.replace("_", "")
        text = describe_fault(full, (serial or "")[:3]) if source == "bambu" else None
        n, last = seen.get(code, (0, None))
        choices.append(
            {
                "source": source,
                "code": code,
                "message": text or f"Printer error {code}",
                "note": notes[(source, code)],
                "pauses": (source, code) in OFFERED,
                "on": (source, code) in mine,
                "seen": n,
                "last_seen": last,
            }
        )
    order = {c: i for i, (_, c) in enumerate(notes)}
    choices.sort(key=lambda c: (not c["on"], -c["seen"], order[c["code"]]))
    rows = (
        await db.execute(
            select(AlarmAutoClearEvent)
            .where(AlarmAutoClearEvent.printer_id == printer_id)
            .order_by(AlarmAutoClearEvent.id.desc())
            .limit(20)
        )
    ).scalars()
    return {
        "printer_id": printer_id,
        "window_minutes": int(WINDOW_S // 60),
        "every_seconds": int(CHECK_EVERY_S),
        "max_tries": MAX_TRIES,
        "choices": choices,
        "kept_out": KEPT_OUT,
        "recent": list(rows),
    }
