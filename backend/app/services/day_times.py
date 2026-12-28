"""Times of day a person sets: when electricity costs something else, and when no job may start.

Both are kept as a JSON setting that names its time zone, because the container's own clock is UTC in most installs
and "10 PM" on a settings page is the clock on the wall. A window that ends before it starts runs past midnight.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, time, timedelta, tzinfo
from zoneinfo import ZoneInfo

from backend.app.utils.local_time import local_zone

CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MAX_SLOTS = 12


def _zone(name: object) -> tzinfo:
    try:
        return ZoneInfo(str(name)) if name else local_zone()
    except (KeyError, ValueError, OSError):
        return local_zone()


def _read(raw: str | None) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _good_window(row: object) -> bool:
    return (
        isinstance(row, dict)
        and all(isinstance(row.get(k), str) and CLOCK.match(row[k]) for k in ("from", "to"))
        and row["from"] != row["to"]
    )


def check_zone(name: object) -> None:
    if name:
        try:
            ZoneInfo(str(name))
        except (KeyError, ValueError, OSError) as exc:
            raise ValueError("unknown time zone") from exc


def clean_price_times(raw: str) -> str:
    """A saved ``energy_price_times``, or ValueError with what is wrong with it."""
    data = _read(raw)
    slots = data.get("slots") or []
    check_zone(data.get("tz"))
    if not isinstance(slots, list) or len(slots) > MAX_SLOTS:
        raise ValueError(f"up to {MAX_SLOTS} times of day")
    out = []
    for row in slots:
        if not _good_window(row):
            raise ValueError("each time of day needs a start and an end that differ, like 23:00 and 07:00")
        price = row.get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)) or not 0 <= price < 1000:
            raise ValueError("each time of day needs a price of 0 or more")
        out.append({"from": row["from"], "to": row["to"], "price": price})
    return json.dumps({"tz": data.get("tz") or "", "slots": out})


def clean_no_new_jobs(raw: str) -> str:
    """A saved ``queue_no_new_jobs``, or ValueError with what is wrong with it."""
    data = _read(raw)
    check_zone(data.get("tz"))
    if data.get("on") and not _good_window(data):
        raise ValueError("the hours without new jobs need a start and an end that differ, like 22:00 and 07:00")
    good = _good_window(data)
    return json.dumps(
        {
            "on": bool(data.get("on")),
            "from": data["from"] if good else "22:00",
            "to": data["to"] if good else "07:00",
            "tz": data.get("tz") or "",
        }
    )


def _within(at: time, start: str, end: str) -> bool:
    a, b = time.fromisoformat(start), time.fromisoformat(end)
    return a <= at < b if a < b else at >= a or at < b


def price_at(raw: str | None, moment: datetime) -> float | None:
    """The price of the first time of day that has ``moment`` (aware) in it, or None outside all of them."""
    data = _read(raw)
    slots = data.get("slots")
    if not isinstance(slots, list) or not slots:
        return None
    at = moment.astimezone(_zone(data.get("tz"))).time()
    for row in slots:
        if _good_window(row) and _within(at, row["from"], row["to"]):
            try:
                return max(0.0, float(row["price"]))
            except (KeyError, TypeError, ValueError):
                continue
    return None


def no_start_until(raw: str | None, moment: datetime, print_seconds: int | None = None) -> datetime | None:
    """When a job may start again, or None when it may start now.

    Not inside the hours, and not when its print would still run as they begin. A print longer than the time between
    two of these windows could never fit, so it only waits for the hours themselves.
    """
    data = _read(raw)
    if not data.get("on") or not _good_window(data):
        return None
    local = moment.astimezone(_zone(data.get("tz")))
    start, end = time.fromisoformat(data["from"]), time.fromisoformat(data["to"])

    def next_at(clock: time, after: datetime) -> datetime:
        then = datetime.combine(after.date(), clock, tzinfo=after.tzinfo)
        return then if then > after else datetime.combine(after.date() + timedelta(days=1), clock, tzinfo=after.tzinfo)

    if _within(local.time(), data["from"], data["to"]):
        return next_at(end, local)
    if not print_seconds:
        return None
    begins = next_at(start, local)
    ends = next_at(end, begins)
    free = next_at(start, ends) - ends
    # Real time, not wall-clock time: the two differ on the days the clocks change.
    if timedelta(seconds=print_seconds) > free or moment + timedelta(seconds=print_seconds) <= begins:
        return None
    return ends


def clock_text(moment: datetime) -> str:
    """``7:00 AM`` for a person."""
    return moment.strftime("%I:%M %p").lstrip("0")
