"""Look up a Bambu printer's LAN access code from the signed-in Bambu account.

The account's bound-device list (``/v1/iot-service/api/user/bind``, the same
call Bambu Studio and Open Bamboo Networking make) carries each printer's LAN
access code as ``dev_access_code``. Add printer uses it when the access code is
left empty, so a printer already bound to the account is added by its serial.

The code is a secret: it only goes onto the printer row. It is never logged
or returned.
"""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.user import User
from backend.app.services.bambu_cloud import BambuCloudAuthError, BambuCloudError, BambuCloudService
from backend.app.services.bambu_cloud_credentials import get_stored_token, mark_cloud_token_invalid

logger = logging.getLogger(__name__)

NOT_SIGNED_IN = "cloud_not_signed_in"
SESSION_EXPIRED = "cloud_session_expired"
NOT_ON_ACCOUNT = "cloud_printer_not_on_account"
CLOUD_UNAVAILABLE = "cloud_unavailable"

_MESSAGES = {
    NOT_SIGNED_IN: (
        "No access code was given and no Bambu account is signed in. Sign in to your Bambu "
        "account in settings, or enter the printer's access code."
    ),
    SESSION_EXPIRED: (
        "No access code was given and the Bambu account sign-in has expired. Sign in to your "
        "Bambu account again in settings, or enter the printer's access code."
    ),
    NOT_ON_ACCOUNT: (
        "No access code was given and this printer is not on the signed-in Bambu account. "
        "Bind it to the account in Bambu Handy, or enter the printer's access code."
    ),
    CLOUD_UNAVAILABLE: (
        "No access code was given and the Bambu account could not be reached to look it up. "
        "Try again, or enter the printer's access code."
    ),
}


class CloudAccessCodeError(Exception):
    """The access code could not be read from the Bambu account."""

    def __init__(self, code: str):
        super().__init__(_MESSAGES[code])
        self.code = code
        self.message = _MESSAGES[code]


def _find_access_code(devices: list, serial_number: str) -> str | None:
    wanted = serial_number.strip().upper()
    for device in devices or []:
        if not isinstance(device, dict):
            continue
        if str(device.get("dev_id") or "").strip().upper() != wanted:
            continue
        code = str(device.get("dev_access_code") or "").strip()
        return code or None
    return None


async def access_code_from_cloud(db: AsyncSession, user: User | None, serial_number: str) -> str:
    """Return the LAN access code of ``serial_number`` from the Bambu account.

    ``user`` is the signed-in engine user, or None when engine auth is off (the
    account then comes from the global settings, as everywhere else).
    Raises ``CloudAccessCodeError`` with a stable ``code`` when it can't.
    """
    token, _email, region = await get_stored_token(db, user)
    if not token:
        raise CloudAccessCodeError(NOT_SIGNED_IN)

    user_id = user.id if user is not None else None
    cloud = BambuCloudService(region=region, on_auth_failure=lambda: mark_cloud_token_invalid(user_id))
    cloud.set_token(token)
    try:
        data = await cloud.get_devices()
    except BambuCloudAuthError:
        raise CloudAccessCodeError(SESSION_EXPIRED) from None
    except BambuCloudError as exc:
        logger.warning("Bambu account device list failed while adding a printer: %s", exc)
        raise CloudAccessCodeError(CLOUD_UNAVAILABLE) from None
    finally:
        await cloud.close()

    devices = data.get("devices", []) if isinstance(data, dict) else []
    code = _find_access_code(devices, serial_number)
    if not code:
        raise CloudAccessCodeError(NOT_ON_ACCOUNT)
    return code
