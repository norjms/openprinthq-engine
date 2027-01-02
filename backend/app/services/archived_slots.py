"""Slots whose roll was archived while it was still in them. Added by OpenPrintHQ.

Archiving a spool frees its slot. The roll itself often stays in the printer
for a while, and the next AMS report shows it there. A roll with a tag is known
by it (``SpoolmanClient.sync_ams_tray``). One without a tag looked like a roll
that had just been loaded, so the sync added it as a new, full spool or linked
another spool of the same filament to the slot.

A note per slot says which spool was archived there. While the slot goes on
showing the same filament it stays free. The note goes as soon as the slot
reports empty, shows another filament or a tag, or is given a spool by hand.
It is a row in the settings table, because the roll outlasts a restart.
"""

import json
import logging
from collections.abc import Iterable

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.db_dialect import upsert_setting
from backend.app.models.settings import Settings
from backend.app.services.spoolman import AMSTray
from backend.app.utils.color_utils import color_match_key

logger = logging.getLogger(__name__)

_PREFIX = "archived_slot"


def _key(printer_id: int, ams_id: int, tray_id: int) -> str:
    return f"{_PREFIX}:{printer_id}:{ams_id}:{tray_id}"


def _filament(tray: AMSTray) -> str:
    return f"{(tray.tray_type or '').strip().upper()}|{color_match_key(tray.tray_color) or ''}|{tray.diameter}"


async def note(db: AsyncSession, spool_id: int, slots: Iterable[tuple[int, int, int]]) -> None:
    """Note that ``spool_id`` was archived while it was in these slots. The caller commits."""
    for printer_id, ams_id, tray_id in slots:
        await upsert_setting(db, Settings, _key(printer_id, ams_id, tray_id), json.dumps({"spool": spool_id}))


class ArchivedSlots:
    """One printer's notes for one sync pass: ``load`` them, ask, and ``save`` what changed."""

    def __init__(self, printer_id: int, notes: dict[tuple[int, int], dict] | None = None):
        self.printer_id = printer_id
        self._notes = notes or {}
        self._seen: set[tuple[int, int]] = set()
        self._gone: set[tuple[int, int]] = set()

    @classmethod
    async def load(cls, db: AsyncSession, printer_id: int) -> "ArchivedSlots":
        prefix = f"{_PREFIX}:{printer_id}:"
        rows = (
            await db.execute(
                select(Settings.key, Settings.value).where(Settings.key.startswith(prefix, autoescape=True))
            )
        ).all()
        notes: dict[tuple[int, int], dict] = {}
        for key, value in rows:
            try:
                ams_id, tray_id = (int(x) for x in key[len(prefix) :].split(":"))
                found = json.loads(value)
                notes[(ams_id, tray_id)] = {"spool": int(found["spool"]), "filament": found.get("filament")}
            except (ValueError, TypeError, KeyError, AttributeError):
                logger.warning("Ignoring an unreadable archived-slot note: %s", key)
        return cls(printer_id, notes)

    def forget(self, ams_id: int, tray_id: int) -> None:
        """The archived roll is no longer what this slot holds."""
        if self._notes.pop((ams_id, tray_id), None) is not None:
            self._gone.add((ams_id, tray_id))

    def restored(self, ams_id: int, tray_id: int, spools: list[dict], taken: set[int]) -> dict | None:
        """The roll that was archived here, when somebody has put it back in stock since."""
        found = self._notes.get((ams_id, tray_id))
        if found is None or found["spool"] in taken:
            return None
        return next((s for s in spools if s.get("id") == found["spool"] and not s.get("archived")), None)

    def keeps_free(self, ams_id: int, tray: AMSTray) -> bool:
        """Is the roll in this slot still the one that was archived there?"""
        slot = (ams_id, tray.tray_id)
        found = self._notes.get(slot)
        if found is None:
            return False
        now = _filament(tray)
        if found["filament"] is None:
            found["filament"] = now
            self._seen.add(slot)
        elif found["filament"] != now:
            self.forget(*slot)
            return False
        return True

    async def save(self, db: AsyncSession) -> None:
        """Write what this pass learned, and commit."""
        seen = [s for s in self._seen if s in self._notes]
        if not seen and not self._gone:
            return
        for slot in seen:
            await upsert_setting(db, Settings, _key(self.printer_id, *slot), json.dumps(self._notes[slot]))
        if self._gone:
            await db.execute(delete(Settings).where(Settings.key.in_([_key(self.printer_id, *s) for s in self._gone])))
        await db.commit()
