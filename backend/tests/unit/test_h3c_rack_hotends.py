"""H3C rack hotends: each one's heater, the spool feeding it and its bound units.

``NOZZLE`` is trimmed from a live H3C push taken idle on 2026-11-30 (serials
dropped). The H3C packs a hotend's heater as current | target << 16 in
``temp`` and names the spool feeding it in ``snow`` as (ams_id << 8) | slot,
with a slot byte of 0xFF for none (Bambu Studio DevNozzleSystemParser::
ParseV2_0). The engine keeps them so the printer page can show what Bambu
Studio and OrcaSlicer show per hotend.
"""

from backend.app.schemas.printer import NozzleRackSlot
from backend.app.services.bambu_mqtt import BambuMQTTClient, nozzle_slot_now, nozzle_temps


def _entry(addr: int, snow: int, **extra) -> dict:
    entry = {
        "addr_id": addr,
        "base_type": 0,
        "c_t": 100 + addr,
        "color_m": "5C9748FF",
        "diameter": 0.4,
        "fila_id": "GFA50",
        "id": 16 + addr,
        "p_t": 1000,
        "rfid": 6,
        "snow": snow,
        "stat": 160,
        "temp": 18,
        "tm": 350,
        "type": "HS01",
        "wear": 0.0,
    }
    entry.update(extra)
    return entry


NOZZLE = {
    "exist": 33488896,
    "hc": 511,
    "info": [
        _entry(0, 8192, bind_ams=[]),
        _entry(1, 8193),
        _entry(2, 8194),
        _entry(3, 8195, temp=19),
        _entry(4, 8196),
        _entry(5, 64255, stat=1, color_m="00000000", fila_id=""),
        _entry(6, 63999, stat=0),
        _entry(7, 63488, type="HT01", base_type=1),
        _entry(8, 63232),
    ],
    "src_id": 255,
    "tar_id": 255,
}


def _rack(nozzle: dict | None = None) -> dict[int, dict]:
    client = BambuMQTTClient(ip_address="10.0.0.1", serial_number="H3C", access_code="c", model="H3C")
    client._process_message({"print": {"device": {"nozzle": nozzle or NOZZLE}}})
    return {n["addr_id"]: n for n in client.state.nozzle_rack}


class TestHotendTemps:
    def test_idle_reading_has_no_target(self):
        assert nozzle_temps(18) == (18, 0)

    def test_current_and_target_are_unpacked(self):
        assert nozzle_temps(220 << 16 | 215) == (215, 220)

    def test_missing_or_odd_values_report_nothing(self):
        assert nozzle_temps(None) == (None, None)
        assert nozzle_temps(True) == (None, None)
        assert nozzle_temps("18") == (None, None)

    def test_each_hotend_keeps_its_own_reading(self):
        rack = _rack()
        assert rack[0]["current_temp"] == 18 and rack[0]["target_temp"] == 0
        assert rack[3]["current_temp"] == 19


class TestSpoolFeedingEachHotend:
    def test_rack_slots_are_global_trays_28_plus_slot(self):
        rack = _rack()
        assert [rack[a]["slot_now"] for a in range(5)] == [28, 29, 30, 31, 32]

    def test_inputs_keep_their_own_ids(self):
        rack = _rack()
        assert rack[7]["slot_now"] == 248
        assert rack[8]["slot_now"] == 247

    def test_slot_byte_ff_is_no_spool_even_on_an_input_id(self):
        rack = _rack()
        assert rack[5]["slot_now"] is None  # 0xFAFF
        assert rack[6]["slot_now"] is None  # 0xF9FF, not input 249
        assert nozzle_slot_now(0xFFFF) is None

    def test_bound_units_and_swap_count(self):
        rack = _rack()
        assert rack[0]["bind_ams"] == []
        assert rack[1]["bind_ams"] == []
        assert rack[4]["switch_count"] == 104
        assert _rack({"info": [_entry(0, 8192, bind_ams=[32, True, "x"])]})[0]["bind_ams"] == [32]


class TestStatusShape:
    def test_the_status_slot_carries_the_new_fields(self):
        slot = NozzleRackSlot(
            **{k: v for k, v in _rack()[7].items() if k in NozzleRackSlot.model_fields}
            | {
                "nozzle_type": "HT01",
            }
        )
        assert (slot.current_temp, slot.target_temp, slot.slot_now, slot.switch_count) == (18, 0, 248, 107)

    def test_older_models_leave_them_empty(self):
        slot = NozzleRackSlot(id=16, nozzle_type="HS01", nozzle_diameter="0.4")
        assert slot.current_temp is None and slot.slot_now is None and slot.bind_ams == []
