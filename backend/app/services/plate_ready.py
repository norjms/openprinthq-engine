"""Someone cleared the plate: the queue may start the next job. By a button in the app, an API key, MQTT,
or on a Prusa printer's screen."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.printer import Printer
from backend.app.services.printer_manager import printer_manager

logger = logging.getLogger(__name__)

# What a button, a switch or an automation sends for "yes". Anything else, such as the "OFF" of a switch, is no.
YES = {"on", "1", "true", "clear", "cleared", "ready", "press"}


async def acknowledge(db: AsyncSession, printer: Printer) -> None:
    """Take a printer's plate as cleared by a person."""
    printer_manager.set_awaiting_plate_clear(printer.id, False)
    # A person looked at the bed: the automatic-eject run starts counting again.
    if getattr(printer, "consecutive_ejects", 0):
        printer.consecutive_ejects = 0
        await db.commit()

    # #1898: releasing the plate without answering the outcome prompt can
    # count as "good" (opt-in setting) — this is the moment the operator
    # moves on, so an unanswered prompt would otherwise linger unconfirmed.
    from backend.app.api.routes.settings import get_setting, setting_is_true

    # setting_is_true rather than a comparison of our own: one reader deciding
    # for itself what "on" spells is how two parts of the app end up
    # disagreeing about the same row.
    if setting_is_true(await get_setting(db, "confirm_default_good_on_plate_clear")):
        from backend.app.services.print_confirmation import resolve_pending_confirmation_as_good

        resolved = await resolve_pending_confirmation_as_good(db, printer.id)
        if resolved is not None:
            await db.commit()


async def from_mqtt(serial: str, payload: str) -> bool:
    """``{prefix}/printers/{serial}/plate_clear/set``. True when it cleared a plate that was waiting for it."""
    if payload.strip().strip('"').lower() not in YES:
        return False
    from backend.app.core.database import async_session
    from backend.app.services.bed_ejection import is_ejecting

    async with async_session() as db:
        printer = (await db.execute(select(Printer).where(Printer.serial_number == serial))).scalar_one_or_none()
        # Only a plate that waits: a press while it prints must not clear the plate of the print that comes.
        if printer is None or not printer_manager.is_awaiting_plate_clear(printer.id) or is_ejecting(printer.id):
            logger.info("[MQTT] Plate of %s not cleared: no such printer, or it isn't waiting for that", serial)
            return False
        await acknowledge(db, printer)
        logger.info("[MQTT] Plate of printer %s cleared by an MQTT message", printer.id)
        return True


async def from_screen(printer_id: int) -> bool:
    """Someone closed the finished print on the printer's screen. Counts only when the owner chose so
    (``prusa_screen_clears_plate``) and the plate waits for it."""
    from backend.app.api.routes.settings import get_setting, setting_is_true
    from backend.app.core.database import async_session
    from backend.app.services.bed_ejection import is_ejecting

    if not printer_manager.is_awaiting_plate_clear(printer_id) or is_ejecting(printer_id):
        return False
    async with async_session() as db:
        if not setting_is_true(await get_setting(db, "prusa_screen_clears_plate")):
            return False
        printer = await db.get(Printer, printer_id)
        if printer is None:
            return False
        await acknowledge(db, printer)
        logger.info("Plate of printer %s cleared on its screen", printer_id)
        return True
