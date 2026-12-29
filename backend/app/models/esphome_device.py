"""ESPHome devices the farm reads sensors from, over their own API (services/esphome.py)."""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from backend.app.core.database import Base


class ESPHomeDevice(Base):
    """One device on the network. Its sensors are bound to printers and places as ``esphome:ID#sensor.name``."""

    __tablename__ = "esphome_devices"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    host: Mapped[str] = mapped_column(String(253))
    port: Mapped[int] = mapped_column(Integer, default=6053)
    # The device's API encryption key, encrypted at rest (core/encryption.py). Never sent back to anyone.
    encryption_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
