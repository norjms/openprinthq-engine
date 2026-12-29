"""Which printers fail more of their prints in a material (OPHQ-323).

Used by the scheduler when a job fits several printers and the setting
``queue_fewest_failures`` is on. It only changes the order in which printers
that may take the job are looked at; it never adds one.

The numbers come from the Print Log, which has every print, also those not
started from the queue. A print somebody stopped says nothing about the printer
and isn't counted.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.print_log import PrintLogEntry

P = TypeVar("P")

DAYS = 180
# A printer with few prints is judged as if it had this many more, that failed as
# often as the printers it is compared with. One bad print of two isn't "half fail".
WEIGHT_OF_THE_OTHERS = 25
# Printers whose share of failures is within this much of the best one count as
# equal, so the usual order (print hours, for example) still spreads the work.
AS_GOOD = 0.05


@dataclass(frozen=True)
class Record:
    prints: int = 0
    failed: int = 0


def _materials(value: str | None) -> set[str]:
    return {part.strip().upper() for part in (value or "").split(",") if part.strip()}


async def read(db: AsyncSession, printer_ids: Iterable[int], materials: Iterable[str] | None) -> dict[int, Record]:
    """Finished and failed prints by printer, of prints that used one of ``materials`` (all prints when empty)."""
    since = (datetime.now(timezone.utc) - timedelta(days=DAYS)).replace(tzinfo=None)
    rows = await db.execute(
        select(PrintLogEntry.printer_id, PrintLogEntry.filament_type, PrintLogEntry.status, func.count())
        .where(
            PrintLogEntry.printer_id.in_(list(printer_ids)),
            PrintLogEntry.status.in_(("completed", "failed")),
            PrintLogEntry.created_at >= since,
        )
        .group_by(PrintLogEntry.printer_id, PrintLogEntry.filament_type, PrintLogEntry.status)
    )
    wanted = {m.strip().upper() for m in materials or () if m and m.strip()}
    out: dict[int, Record] = {}
    for printer_id, used, status, count in rows.all():
        if wanted and not wanted & _materials(used):
            continue
        r = out.get(printer_id, Record())
        out[printer_id] = Record(r.prints + count, r.failed + (count if status == "failed" else 0))
    return out


def order(
    printers: list[P], records: dict[int, Record], id_of: Callable[[P], int], rank: Callable[[P], Any] | None = None
) -> list[P]:
    """``printers`` with those that fail clearly more behind the others.

    Printers about as good as the best keep the order they came in. ``rank``
    names what goes before failures, such as a priority somebody gave a printer:
    then only printers of the same rank are compared.
    """
    if rank is not None:
        out: list[P] = []
        group: list[P] = []
        for p in printers:
            if group and rank(p) != rank(group[0]):
                out += order(group, records, id_of)
                group = []
            group.append(p)
        return out + (order(group, records, id_of) if group else [])

    known = [records.get(id_of(p), Record()) for p in printers]
    prints = sum(r.prints for r in known)
    if len(printers) < 2 or not prints:
        return list(printers)
    usual = sum(r.failed for r in known) / prints
    share = [(r.failed + usual * WEIGHT_OF_THE_OTHERS) / (r.prints + WEIGHT_OF_THE_OTHERS) for r in known]
    best = min(share)
    keyed = [(s if s - best > AS_GOOD else 0.0, p) for s, p in zip(share, printers, strict=True)]
    return [p for _, p in sorted(keyed, key=lambda k: k[0])]


def because(record: Record, other: Record, other_name: str, materials: Iterable[str] | None) -> str:
    """Why a printer was taken before the one the usual order would have given."""
    kind = " and ".join(sorted({m.strip() for m in materials or () if m and m.strip()}))
    what = f"{kind} prints" if kind else "prints"
    return (
        f"Fewer failed {what}: {record.failed} of {record.prints} here, "
        f"{other.failed} of {other.prints} on {other_name}."
    )
