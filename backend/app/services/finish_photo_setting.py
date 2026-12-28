"""When the finish photo is taken: the two settings behind it, read together.

Added by OpenPrintHQ (2026-12-28), AGPL-3.0.
"""

from sqlalchemy.ext.asyncio import AsyncSession

MOMENTS = ("best", "last_layer", "after")


async def finish_photo_moment(db: AsyncSession) -> tuple[str, int]:
    """(moment, seconds to wait). The wait is 0 unless the moment is ``after``; an unknown value reads as ``best``."""
    from backend.app.api.routes.settings import get_setting

    moment = await get_setting(db, "finish_photo_moment")
    if moment not in MOMENTS:
        moment = "best"
    if moment != "after":
        return moment, 0
    try:
        delay = int(await get_setting(db, "finish_photo_delay_seconds") or 10)
    except ValueError:
        delay = 10
    return moment, min(60, max(0, delay))
