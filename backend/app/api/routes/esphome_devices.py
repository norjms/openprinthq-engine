"""API routes for the ESPHome devices sensors are read from (services/esphome.py, docs/sensors.md)."""

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.encryption import mfa_encrypt
from backend.app.core.permissions import Permission
from backend.app.models.esphome_device import ESPHomeDevice
from backend.app.models.location_ha_sensor import LocationHASensor
from backend.app.models.printer_ha_sensor import PrinterHASensor
from backend.app.models.user import User
from backend.app.schemas.not_null import IgnoresNullForRequiredColumns
from backend.app.services.esphome import HOST_PATTERN, PREFIX, esphome_service, valid_key

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/esphome-devices", tags=["ha-sensors"])

# The same permissions as the sensors themselves (ha_sensors.py says why they are the smart plugs').
_READ = RequirePermissionIfAuthEnabled(Permission.SMART_PLUGS_READ)
_CREATE = RequirePermissionIfAuthEnabled(Permission.SMART_PLUGS_CREATE)
_UPDATE = RequirePermissionIfAuthEnabled(Permission.SMART_PLUGS_UPDATE)
_DELETE = RequirePermissionIfAuthEnabled(Permission.SMART_PLUGS_DELETE)


class _WithKey(BaseModel):
    encryption_key: str | None = Field(default=None, max_length=64)

    @field_validator("encryption_key")
    @classmethod
    def _is_a_key(cls, value: str | None) -> str | None:
        if value and not valid_key(value):
            raise ValueError("An encryption key is 44 characters long and ends with =")
        return value


class ESPHomeDeviceCreate(_WithKey):
    name: str = Field(min_length=1, max_length=100)
    host: str = Field(max_length=253, pattern=HOST_PATTERN)
    port: int = Field(default=6053, ge=1, le=65535)


class ESPHomeDeviceUpdate(IgnoresNullForRequiredColumns, _WithKey):
    """What changes. A key that is left out stays; an empty one is taken away."""

    __orm_table__ = "esphome_devices"

    name: str | None = Field(default=None, min_length=1, max_length=100)
    host: str | None = Field(default=None, max_length=253, pattern=HOST_PATTERN)
    port: int | None = Field(default=None, ge=1, le=65535)


class ESPHomeDeviceResponse(BaseModel):
    id: int
    name: str
    host: str
    port: int
    has_key: bool
    connected: bool
    # Why it isn't connected, in words
    problem: str | None = None


class ESPHomeEntity(BaseModel):
    """A sensor on a device, ready to be bound: ``entity_id`` goes into the sensor as it is."""

    entity_id: str
    name: str
    kind: str
    device_class: str | None = None
    unit: str | None = None
    state: str | None = None


def _response(device: ESPHomeDevice) -> ESPHomeDeviceResponse:
    connected, problem = esphome_service.status(device.id)
    return ESPHomeDeviceResponse(
        id=device.id,
        name=device.name,
        host=device.host,
        port=device.port,
        has_key=bool(device.encryption_key),
        connected=connected,
        problem=problem,
    )


async def _load(db: AsyncSession, device_id: int) -> ESPHomeDevice:
    device = await db.get(ESPHomeDevice, device_id)
    if device is None:
        raise HTTPException(404, "Device not found")
    return device


@router.get("/", response_model=list[ESPHomeDeviceResponse])
async def list_devices(db: AsyncSession = Depends(get_db, scope="function"), _: User | None = _READ):
    devices = (await db.execute(select(ESPHomeDevice).order_by(ESPHomeDevice.name, ESPHomeDevice.id))).scalars()
    return [_response(d) for d in devices]


@router.post("/", response_model=ESPHomeDeviceResponse)
async def add_device(
    data: ESPHomeDeviceCreate, db: AsyncSession = Depends(get_db, scope="function"), _: User | None = _CREATE
):
    """Adds a device once it answered. One that doesn't is not kept, and the answer says why."""
    clash = select(ESPHomeDevice.id).where(ESPHomeDevice.host == data.host, ESPHomeDevice.port == data.port)
    if (await db.execute(clash)).first():
        raise HTTPException(400, "This device is already added.")
    key = mfa_encrypt(data.encryption_key) if data.encryption_key else None
    device = ESPHomeDevice(name=data.name, host=data.host, port=data.port, encryption_key=key)
    db.add(device)
    await db.commit()
    await db.refresh(device)
    problem: str | None = "The device could not be asked."
    try:
        await esphome_service.apply(device)
        problem = await esphome_service.wait_for(device.id)
    finally:
        if problem:
            await esphome_service.forget(device.id)
            await db.delete(device)
            await db.commit()
    if problem:
        raise HTTPException(400, problem)
    logger.info("Added ESPHome device %s", device.id)
    return _response(device)


@router.patch("/{device_id}", response_model=ESPHomeDeviceResponse)
async def change_device(
    device_id: int,
    data: ESPHomeDeviceUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _: User | None = _UPDATE,
):
    """Saves the change and connects again. The answer says whether that worked."""
    device = await _load(db, device_id)
    changes = data.model_dump(exclude_unset=True)
    if "encryption_key" in changes:
        key = changes.pop("encryption_key")
        device.encryption_key = mfa_encrypt(key) if key else None
    for name, value in changes.items():
        setattr(device, name, value)
    await db.commit()
    await db.refresh(device)
    await esphome_service.apply(device)
    await esphome_service.wait_for(device.id)
    return _response(device)


@router.delete("/{device_id}")
async def remove_device(device_id: int, db: AsyncSession = Depends(get_db, scope="function"), _: User | None = _DELETE):
    """Removes a device that no sensor reads."""
    device = await _load(db, device_id)
    used = 0
    for table in (PrinterHASensor, LocationHASensor):
        query = select(func.count()).select_from(table).where(table.entity_id.startswith(f"{PREFIX}{device_id}#"))
        used += (await db.execute(query)).scalar_one()
    if used:
        what = "1 sensor still reads" if used == 1 else f"{used} sensors still read"
        raise HTTPException(409, f"{what} this device. Remove what reads it first.")
    await esphome_service.forget(device_id)
    await db.delete(device)
    await db.commit()
    return {"message": f"Device '{device.name}' removed"}


@router.get("/{device_id}/entities", response_model=list[ESPHomeEntity])
async def list_device_entities(
    device_id: int, db: AsyncSession = Depends(get_db, scope="function"), _: User | None = _READ
):
    """The device's sensors, on/off and numbers, with what they read now."""
    await _load(db, device_id)
    connected, problem = esphome_service.status(device_id)
    if not connected:
        raise HTTPException(409, problem)
    return esphome_service.entities(device_id)
