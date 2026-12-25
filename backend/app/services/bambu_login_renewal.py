"""Keeps the hub's Bambu Cloud sign-in from running out.

Bambu gives a sign-in about three months, and says nothing before it ends: the
printers' cloud cameras, the presets and the access codes then stop until
somebody signs in again. This asks Bambu for a fresh sign-in every week, long
before that, and stores it in place of the old one.

Bambu may refuse. The old sign-in then stays and is used until Bambu ends it,
as it was before, and the question is asked again a week later.

The global sign-in only: with the engine's own accounts on, each user holds
their own token, and those are renewed by signing in.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.database import async_session
from backend.app.models.settings import Settings
from backend.app.services.bambu_cloud import BambuCloudService, invalidate_validation_cache
from backend.app.services.bambu_cloud_credentials import (
    CLOUD_REFRESH_KEY,
    CLOUD_RENEW_AT_KEY,
    CLOUD_TOKEN_KEY,
    get_stored_token,
    is_cloud_token_invalid,
)

logger = logging.getLogger(__name__)

EVERY = timedelta(days=7)
LOOK = 6 * 60 * 60.0  # seconds between looks at the date; also how soon a try that reached nobody is repeated
FIRST = 10 * 60.0  # after the engine's start

_task: asyncio.Task | None = None


async def _read(db: AsyncSession, key: str) -> str | None:
    return (await db.execute(select(Settings.value).where(Settings.key == key))).scalar_one_or_none()


async def _write(db: AsyncSession, key: str, value: str) -> None:
    row = (await db.execute(select(Settings).where(Settings.key == key))).scalar_one_or_none()
    if row is None:
        db.add(Settings(key=key, value=value))
    else:
        row.value = value


def _due(at: str | None, now: datetime) -> bool:
    try:
        return at is None or datetime.fromisoformat(at) <= now
    except ValueError:
        return True


async def renew_if_due(now: datetime | None = None) -> bool | None:
    """Renew the sign-in when its week is over. ``True`` when a fresh one is stored, ``False`` when Bambu
    refused, ``None`` when there was nothing to do or nobody to ask."""
    now = now or datetime.now(timezone.utc)
    async with async_session() as db:
        token, _email, region = await get_stored_token(db, None)
        if not token or await is_cloud_token_invalid(db, None) or not _due(await _read(db, CLOUD_RENEW_AT_KEY), now):
            return None
        refresh = await _read(db, CLOUD_REFRESH_KEY)

    cloud = BambuCloudService(region=region)
    cloud.set_token(token)
    try:
        # Bambu gives the same text for both, so a sign-in from before this kept only one still renews.
        renewed = await cloud.renew(refresh or token)
        # A sign-in that works is only replaced by one that Bambu doesn't refuse.
        if renewed and cloud.access_token != token and await cloud.validate_token() is False:
            logger.warning("Bambu Cloud gave a new sign-in and then refused it; the old one stays")
            renewed = False
    finally:
        await cloud.close()
    if renewed is None:
        return None

    async with async_session() as db:
        if renewed:
            # Only over the token this was asked for: somebody may have signed in or out meanwhile.
            changed = await db.execute(
                update(Settings)
                .where(Settings.key == CLOUD_TOKEN_KEY, Settings.value == token)
                .values(value=cloud.access_token)
            )
            if not cast(CursorResult, changed).rowcount:
                return None
            await _write(db, CLOUD_REFRESH_KEY, cloud.refresh_token or cloud.access_token or token)
        elif await _read(db, CLOUD_TOKEN_KEY) != token:
            return None
        await _write(db, CLOUD_RENEW_AT_KEY, (now + EVERY).isoformat())
        await db.commit()
    if renewed:
        invalidate_validation_cache(token)
        logger.info("Bambu Cloud sign-in renewed")
    return renewed


async def _loop() -> None:
    await asyncio.sleep(FIRST)
    while True:
        try:
            await renew_if_due()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Renewing the Bambu Cloud sign-in failed")
        await asyncio.sleep(LOOK)


def start() -> None:
    global _task
    if _task is None:
        _task = asyncio.create_task(_loop(), name="bambu-login-renewal")


def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        _task = None
