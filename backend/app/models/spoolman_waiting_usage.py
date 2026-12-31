"""Filament usage that could not be written to Spoolman yet (OpenPrintHQ)."""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base


class SpoolmanWaitingUsage(Base):
    """One print, or one spool's part of it, that waits until Spoolman answers again (services.spoolman_waiting)."""

    __tablename__ = "spoolman_waiting_usage"

    id: Mapped[int] = mapped_column(primary_key=True)
    printer_id: Mapped[int] = mapped_column(ForeignKey("printers.id", ondelete="CASCADE"))
    archive_id: Mapped[int | None] = mapped_column(ForeignKey("print_archives.id", ondelete="SET NULL"), nullable=True)
    # finished: a whole print. partial: one that stopped early. charge: grams, or a length, for one known spool.
    kind: Mapped[str] = mapped_column(String(16))
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
