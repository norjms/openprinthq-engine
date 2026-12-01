"""Add printer without an access code: the code comes from the Bambu account.

The account's bound-device list carries each printer's LAN access code
(``dev_access_code``). POST /printers/ with an empty code reads it from there
by serial; without a usable sign-in it refuses with ``access_code_required``
and a reason, and never persists the printer.
"""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.services.bambu_cloud import BambuCloudAuthError, BambuCloudError

SERIAL = "32X89B03A692100153"
CLOUD_CODE = "a1b2c3d4"


def _printer(**extra):
    data = {
        "name": "H3C",
        "serial_number": SERIAL,
        "ip_address": "192.168.1.205",
        "is_active": False,
        "model": "H3C",
    }
    data.update(extra)
    return data


@pytest.fixture
def probe():
    with patch(
        "backend.app.services.printer_manager.printer_manager.test_connection",
        new=AsyncMock(return_value={"success": True, "state": "IDLE", "model": "H3C"}),
    ) as m:
        yield m


@pytest.fixture
async def signed_in(db_session):
    from backend.app.models.settings import Settings

    db_session.add(Settings(key="bambu_cloud_token", value="token-for-tests"))
    db_session.add(Settings(key="bambu_cloud_region", value="global"))
    await db_session.commit()


def _devices(*devices):
    return patch(
        "backend.app.services.bambu_cloud.BambuCloudService.get_devices",
        new=AsyncMock(return_value={"devices": list(devices)}),
    )


async def _persisted(db_session):
    from backend.app.models.printer import Printer

    result = await db_session.execute(select(Printer).where(Printer.serial_number == SERIAL))
    return result.scalar_one_or_none()


@pytest.mark.asyncio
@pytest.mark.integration
async def test_empty_code_is_read_from_the_account(async_client: AsyncClient, db_session, probe, signed_in):
    other = {"dev_id": "0948AB000000001", "dev_access_code": "zzzzzzzz"}
    mine = {"dev_id": SERIAL.lower(), "name": "H3C", "dev_access_code": CLOUD_CODE}
    with _devices(other, mine):
        response = await async_client.post("/api/v1/printers/", json=_printer(access_code=""))

    assert response.status_code == 200, response.text
    assert CLOUD_CODE not in response.text
    assert probe.await_args.kwargs["access_code"] == CLOUD_CODE
    printer = await _persisted(db_session)
    assert printer is not None and printer.access_code == CLOUD_CODE


@pytest.mark.asyncio
@pytest.mark.integration
async def test_missing_code_field_is_read_from_the_account(async_client: AsyncClient, db_session, probe, signed_in):
    with _devices({"dev_id": SERIAL, "dev_access_code": CLOUD_CODE}):
        response = await async_client.post("/api/v1/printers/", json=_printer())

    assert response.status_code == 200, response.text
    assert (await _persisted(db_session)).access_code == CLOUD_CODE


@pytest.mark.asyncio
@pytest.mark.integration
async def test_given_code_does_not_touch_the_account(async_client: AsyncClient, db_session, probe, signed_in):
    with _devices({"dev_id": SERIAL, "dev_access_code": CLOUD_CODE}) as devices:
        response = await async_client.post("/api/v1/printers/", json=_printer(access_code="12345678"))

    assert response.status_code == 200, response.text
    devices.assert_not_awaited()
    assert probe.await_args.kwargs["access_code"] == "12345678"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_no_sign_in_refuses_with_a_reason(async_client: AsyncClient, db_session, probe):
    response = await async_client.post("/api/v1/printers/", json=_printer(access_code=""))

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["code"] == "access_code_required"
    assert detail["reason"] == "cloud_not_signed_in"
    probe.assert_not_awaited()
    assert await _persisted(db_session) is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_printer_not_on_account_refuses(async_client: AsyncClient, db_session, probe, signed_in):
    with _devices({"dev_id": "0948AB000000001", "dev_access_code": "zzzzzzzz"}):
        response = await async_client.post("/api/v1/printers/", json=_printer())

    assert response.status_code == 400
    assert response.json()["detail"]["reason"] == "cloud_printer_not_on_account"
    assert await _persisted(db_session) is None


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (BambuCloudAuthError("expired"), "cloud_session_expired"),
        (BambuCloudError("down"), "cloud_unavailable"),
    ],
)
async def test_cloud_failures_refuse_with_a_reason(
    async_client: AsyncClient, db_session, probe, signed_in, error, reason
):
    with patch(
        "backend.app.services.bambu_cloud.BambuCloudService.get_devices",
        new=AsyncMock(side_effect=error),
    ):
        response = await async_client.post("/api/v1/printers/", json=_printer())

    assert response.status_code == 400
    assert response.json()["detail"]["reason"] == reason
    assert await _persisted(db_session) is None
