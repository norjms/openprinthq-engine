"""Home on a direct-rack printer (H3C, P3C) picks up a hotend first.

Their print end G-code parks the hotend in the rack and Z homes on the hotend,
so a bare ``G28`` on an idle one fails with HMS 0300_0003 ("No Tool detected
on the Toolhead"). Home now sends Bambu Studio's ``nozzle_exchange`` for the
hotend last seen on the toolhead (or the one the caller names) and homes once
the printer reports it mounted; with neither it answers 409 for the caller to
ask which one.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from httpx import AsyncClient

from backend.app.api.routes import printers as printers_routes
from backend.app.services import toolhead_hotend


def _rack_entry(entry_id: int, addr: int, color: str = "FFFFFFFF") -> dict:
    return {
        "id": entry_id,
        "type": "HS01",
        "diameter": "0.4",
        "stat": 160,
        "addr_id": addr,
        "filament_color": color,
        "filament_id": "GFA00",
    }


def _p3c_state(mounted: int | None = None, connected: bool = True) -> SimpleNamespace:
    rack = [_rack_entry(16 + a, a) for a in range(5) if a != mounted]
    if mounted is not None:
        rack.insert(0, _rack_entry(0, mounted))
    return SimpleNamespace(
        nozzle_rack=rack,
        connected=connected,
        hms_errors=[],
        hotend_rack_status=0,
        hotend_rack_job=0,
    )


@pytest.fixture(autouse=True)
def _clean_memory():
    toolhead_hotend._last_seen.clear()
    toolhead_hotend._last_written.clear()
    yield
    toolhead_hotend._last_seen.clear()
    toolhead_hotend._last_written.clear()


class TestToolheadHotend:
    def test_empty_p3c_is_direct_rack_with_nothing_mounted(self):
        state = _p3c_state()
        assert toolhead_hotend.is_direct_rack(state)
        assert toolhead_hotend.mounted_hotend(state) is None
        assert [h["position"] for h in toolhead_hotend.rack_hotends(state)] == [1, 2, 3, 4, 5]

    def test_mounted_hotend_is_the_entry_below_0x10(self):
        # The H3C reported its mounted hotend as id 0 with addr_id 3.
        state = _p3c_state(mounted=3)
        assert toolhead_hotend.mounted_hotend(state) == 3
        assert 3 not in [h["addr_id"] for h in toolhead_hotend.rack_hotends(state)]

    def test_h2c_rack_without_addr_id_is_not_direct(self):
        state = SimpleNamespace(nozzle_rack=[{"id": 0, "type": "HH01"}, {"id": 16, "type": "HS01"}])
        assert not toolhead_hotend.is_direct_rack(state)

    def test_non_list_rack_is_ignored(self):
        assert not toolhead_hotend.is_direct_rack(MagicMock())
        assert toolhead_hotend.mounted_hotend(MagicMock()) is None

    @pytest.mark.asyncio
    async def test_observe_saves_and_reloads_the_mounted_hotend(self, db_session):
        with patch("backend.app.core.database.async_session") as mk:
            mk.return_value.__aenter__.return_value = db_session
            assert await toolhead_hotend.observe(7, _p3c_state(mounted=2)) is True
            # Same hotend again: no second write.
            assert await toolhead_hotend.observe(7, _p3c_state(mounted=2)) is False
            # Parked again: nothing recorded, the last one stays.
            assert await toolhead_hotend.observe(7, _p3c_state()) is False
        assert toolhead_hotend.remembered(7) == 2
        toolhead_hotend._last_seen.clear()
        toolhead_hotend._last_written.clear()
        assert await toolhead_hotend.last_hotend(db_session, 7) == 2


def _client_for(state) -> MagicMock:
    client = MagicMock()
    client.state = state
    client.send_gcode.return_value = True
    client.exchange_hotend.return_value = True
    return client


class TestHomeWithHotendPickup:
    @pytest.mark.asyncio
    async def test_unknown_last_hotend_answers_409_with_the_rack(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory(name="P3C")
        client = _client_for(_p3c_state())
        with patch("backend.app.api.routes.printers.printer_manager") as mock_pm:
            mock_pm.get_client.return_value = client
            response = await async_client.post(f"/api/v1/printers/{printer.id}/home-axes?axes=all")
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["code"] == "hotend_needed"
        assert [h["position"] for h in detail["hotends"]] == [1, 2, 3, 4, 5]
        client.exchange_hotend.assert_not_called()
        client.send_gcode.assert_not_called()

    @pytest.mark.asyncio
    async def test_named_hotend_is_picked_up_before_homing(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory(name="P3C")
        client = _client_for(_p3c_state())
        with (
            patch("backend.app.api.routes.printers.printer_manager") as mock_pm,
            patch("backend.app.api.routes.printers.spawn_background_task") as spawn,
        ):
            mock_pm.get_client.return_value = client
            response = await async_client.post(f"/api/v1/printers/{printer.id}/home-axes?axes=all&hotend=1")
            spawn.call_args.args[0].close()
        assert response.status_code == 200
        assert response.json()["hotend"] == 1
        # Studio's take_hotend: from the rack position 0x10 + addr_id to the toolhead (0).
        client.exchange_hotend.assert_called_once_with(0x11, 0)
        client.send_gcode.assert_not_called()
        spawn.assert_called_once()

    @pytest.mark.asyncio
    async def test_remembered_hotend_is_used_without_asking(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory(name="P3C")
        toolhead_hotend._last_seen[printer.id] = 4
        client = _client_for(_p3c_state())
        with (
            patch("backend.app.api.routes.printers.printer_manager") as mock_pm,
            patch("backend.app.api.routes.printers.spawn_background_task") as spawn,
        ):
            mock_pm.get_client.return_value = client
            response = await async_client.post(f"/api/v1/printers/{printer.id}/home-axes?axes=all")
            spawn.call_args.args[0].close()
        assert response.status_code == 200
        client.exchange_hotend.assert_called_once_with(0x14, 0)

    @pytest.mark.asyncio
    async def test_hotend_not_in_rack_is_refused(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory(name="P3C")
        client = _client_for(_p3c_state())
        with patch("backend.app.api.routes.printers.printer_manager") as mock_pm:
            mock_pm.get_client.return_value = client
            response = await async_client.post(f"/api/v1/printers/{printer.id}/home-axes?axes=all&hotend=7")
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "hotend_not_in_rack"
        client.exchange_hotend.assert_not_called()

    @pytest.mark.asyncio
    async def test_mounted_hotend_homes_straight_away(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory(name="H3C")
        client = _client_for(_p3c_state(mounted=3))
        with patch("backend.app.api.routes.printers.printer_manager") as mock_pm:
            mock_pm.get_client.return_value = client
            response = await async_client.post(f"/api/v1/printers/{printer.id}/home-axes?axes=all&hotend=1")
        assert response.status_code == 200
        client.exchange_hotend.assert_not_called()
        client.send_gcode.assert_called_once_with("G28")


class TestHomeAfterPickup:
    @pytest.mark.asyncio
    async def test_homes_once_the_hotend_is_mounted_and_the_rack_idle(self):
        state = _p3c_state()
        state.hotend_rack_status = 9  # picking
        client = _client_for(state)

        async def mount_later():
            await asyncio.sleep(0.05)
            state.nozzle_rack = _p3c_state(mounted=2).nozzle_rack
            await asyncio.sleep(0.05)
            state.hotend_rack_status = 0

        with (
            patch.object(printers_routes, "printer_manager") as mock_pm,
            patch.object(printers_routes, "HOTEND_PICKUP_POLL_S", 0.01),
        ):
            mock_pm.get_client.return_value = client
            task = asyncio.create_task(mount_later())
            assert await printers_routes._home_after_hotend_pickup(1, 2, set()) is True
            await task
        client.send_gcode.assert_called_once_with("G28")

    @pytest.mark.asyncio
    async def test_new_hms_stops_without_homing(self):
        state = _p3c_state()
        state.hms_errors = [SimpleNamespace(code="0x10003", attr=50393090)]
        client = _client_for(state)
        with (
            patch.object(printers_routes, "printer_manager") as mock_pm,
            patch.object(printers_routes, "HOTEND_PICKUP_POLL_S", 0.01),
        ):
            mock_pm.get_client.return_value = client
            assert await printers_routes._home_after_hotend_pickup(1, 2, set()) is False
        client.send_gcode.assert_not_called()

    @pytest.mark.asyncio
    async def test_existing_hms_is_not_mistaken_for_a_new_one(self):
        state = _p3c_state(mounted=2)
        state.hms_errors = [SimpleNamespace(code="0x10003", attr=50393090)]
        client = _client_for(state)
        with (
            patch.object(printers_routes, "printer_manager") as mock_pm,
            patch.object(printers_routes, "HOTEND_PICKUP_POLL_S", 0.01),
        ):
            mock_pm.get_client.return_value = client
            assert await printers_routes._home_after_hotend_pickup(1, 2, {("0x10003", 50393090)}) is True

    @pytest.mark.asyncio
    async def test_timeout_stops_without_homing(self):
        client = _client_for(_p3c_state())
        with (
            patch.object(printers_routes, "printer_manager") as mock_pm,
            patch.object(printers_routes, "HOTEND_PICKUP_POLL_S", 0.01),
            patch.object(printers_routes, "HOTEND_PICKUP_TIMEOUT_S", 0.05),
        ):
            mock_pm.get_client.return_value = client
            assert await printers_routes._home_after_hotend_pickup(1, 2, set()) is False
        client.send_gcode.assert_not_called()
