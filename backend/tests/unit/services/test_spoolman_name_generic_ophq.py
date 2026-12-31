"""A spool added without its maker gets the filament its tag names (OpenPrintHQ)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.spoolman import SpoolmanClient


def _spool(**over):
    filament = {
        "id": 47,
        "name": "PLA",
        "material": "PLA",
        "color_hex": "000000",
        "vendor": {"id": 3, "name": "Generic"},
    }
    filament.update(over.pop("filament", {}))
    return {
        "id": 57,
        "comment": "Created by Bambuddy",
        "remaining_weight": 812.0,
        "filament": filament,
        "extra": {"tag": '"3CB5D6E4"'},
        "tags": [{"uid": "3CB5D6E4"}],
        **over,
    }


def _client():
    client = SpoolmanClient("http://spoolman.test")
    client.add_native_tags = AsyncMock()
    client.update_spool = AsyncMock(return_value={"id": 57})
    client.update_spool_full = AsyncMock(return_value={"filament": {"id": 60, "name": "Matte Charcoal"}})
    client.merge_spool_extra = AsyncMock(return_value={"extra": {}})
    client._find_or_create_filament = AsyncMock(return_value={"id": 60})
    client.find_or_create_filament = AsyncMock(return_value=61)
    client.create_spool = AsyncMock()
    return client


def _tray(client, vendor="Bambu", subtype="Matte", material="PLA", **over):
    return client.parse_ams_tray(
        255,
        {
            "id": 1,
            "tray_type": material,
            "tray_color": "000000FF",
            "tray_sub_brands": f"{material} {subtype}",
            "tray_vendor": vendor,
            "tray_subtype": subtype,
            "tag_uid": "3CB5D6E4",
            "tray_weight": 0,
            "remain": -1,
            **over,
        },
    )


async def _sync(client, tray, spool):
    with patch("backend.app.services.spoolman.resolve_bambu_color", AsyncMock(return_value=None)):
        await client.sync_ams_tray(tray, "U1", MagicMock(), disable_weight_sync=True, cached_spools=[spool])


@pytest.mark.asyncio
async def test_a_generic_spool_moves_to_the_filament_its_tag_names():
    client, spool = _client(), _spool()
    await _sync(client, _tray(client), spool)
    client.update_spool_full.assert_awaited_once_with(spool_id=57, filament_id=60)  # no weight: the grams stay
    client.create_spool.assert_not_awaited()
    assert spool["filament"]["id"] == 60


@pytest.mark.asyncio
async def test_another_makers_tag_uses_its_own_brand():
    client = _client()
    await _sync(client, _tray(client, "Polymaker Fiberon", "CF08", "ASA-CF"), _spool())
    assert client.find_or_create_filament.await_args.kwargs["brand"] == "Polymaker Fiberon"
    client.update_spool_full.assert_awaited_once_with(spool_id=57, filament_id=61)


@pytest.mark.asyncio
async def test_the_same_spool_read_by_a_bambu_ams_is_named_too():
    client = _client()
    tray = _tray(
        client,
        "",
        "",
        tray_sub_brands="PLA Matte",
        tag_uid="3CB5D6E400000100",
        tray_uuid="3409D80020BE4277A031992AE560E5AD",
    )
    await _sync(client, tray, _spool())
    client.update_spool_full.assert_awaited_once_with(spool_id=57, filament_id=60)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spool", "vendor"),
    [
        (_spool(), "Generic"),
        (_spool(), ""),
        (_spool(comment="mine"), "Bambu"),
        (_spool(filament={"vendor": {"id": 9, "name": "Overture"}}), "Bambu"),
        (_spool(filament={"name": "PLA Silk"}), "Bambu"),
    ],
)
async def test_what_someone_named_or_the_tag_does_not_say_stays(spool, vendor):
    client = _client()
    await _sync(client, _tray(client, vendor), spool)
    client.update_spool_full.assert_not_awaited()
