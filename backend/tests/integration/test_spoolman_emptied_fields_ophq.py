"""Emptying a spool's maker or price takes it off in Spoolman (OpenPrintHQ)."""

from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient

from backend.tests.integration.test_spoolman_initial_weight_3194 import client, spoolman_settings  # noqa: F401

URL = "/api/v1/spoolman/inventory/spools/42"


@pytest.mark.asyncio
@pytest.mark.integration
class TestEmptied:
    async def test_the_maker_goes_off_a_filament_of_its_own(self, async_client: AsyncClient, spoolman_settings, client):  # noqa: F811
        client.is_filament_shared = AsyncMock(return_value=False)
        assert (await async_client.patch(URL, json={"brand": ""})).status_code == 200
        assert client.patch_filament.await_args.args == (
            7,
            {"name": "PLA Basic", "material": "PLA", "color_hex": "FF0000", "vendor_id": None},
        )
        client.find_or_create_vendor.assert_not_called()

    async def test_a_shared_filament_is_swapped_for_one_without_a_maker(
        self,
        async_client: AsyncClient,
        spoolman_settings,  # noqa: F811
        client,  # noqa: F811
    ):
        client.find_or_create_filament = AsyncMock(return_value=8)
        assert (await async_client.patch(URL, json={"brand": ""})).status_code == 200
        assert client.find_or_create_filament.await_args.kwargs["no_brand"] is True
        assert client.update_spool_full.await_args.kwargs["filament_id"] == 8
        client.patch_filament.assert_not_called()

    async def test_a_maker_left_out_stays(self, async_client: AsyncClient, spoolman_settings, client):  # noqa: F811
        client.is_filament_shared = AsyncMock(return_value=False)
        assert (await async_client.patch(URL, json={"subtype": "Silk"})).status_code == 200
        assert client.patch_filament.await_args.args[1]["vendor_id"] == 3

    async def test_the_price_goes_off_and_one_left_out_stays(
        self, async_client: AsyncClient, spoolman_settings, client
    ):  # noqa: F811
        assert (await async_client.patch(URL, json={"cost_per_kg": None})).status_code == 200
        sent = client.update_spool_full.await_args.kwargs
        assert (sent["clear_price"], sent["price"]) == (True, None)
        assert (await async_client.patch(URL, json={"note": "x"})).status_code == 200
        sent = client.update_spool_full.await_args.kwargs
        assert (sent["clear_price"], sent["price"]) == (False, None)
        # A larger spool, and no price any more: nothing to work a new price out from.
        assert (await async_client.patch(URL, json={"cost_per_kg": None, "label_weight": 500})).status_code == 200
        sent = client.update_spool_full.await_args.kwargs
        assert (sent["clear_price"], sent["price"]) == (True, None)


@pytest.mark.asyncio
async def test_what_the_client_sends():
    from backend.app.services.spoolman import SpoolmanClient

    c = SpoolmanClient("http://localhost:7912")

    class Answer:
        def json(self):
            return {}

    c._request_spool = AsyncMock(return_value=Answer())
    await c.update_spool_full(42, clear_price=True)
    assert c._request_spool.await_args.kwargs["json_body"] == {"price": None}

    acme = {
        "id": 7,
        "name": "PLA",
        "material": "PLA",
        "color_hex": "FF0000",
        "vendor": {"name": "Acme"},
        "diameter": 1.75,
    }
    c.get_filaments = AsyncMock(return_value=[acme])
    c.create_filament = AsyncMock(return_value={"id": 9})
    asked = {"material": "PLA", "subtype": "", "brand": "", "color_hex": "FF0000", "label_weight": 1000}
    assert await c.find_or_create_filament(**asked) == 7  # nobody said there is no maker
    assert await c.find_or_create_filament(**asked, no_brand=True) == 9
    c.get_filaments = AsyncMock(return_value=[acme, {**acme, "id": 8, "vendor": None}])
    assert await c.find_or_create_filament(**asked, no_brand=True) == 8
