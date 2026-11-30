"""Maintenance hours from the printer's own print time (OPHQ).

Klipper printers report their job history total through Moonraker, and the
H2C and H3C report each hotend's print time. Maintenance counts hours on that
when it exists and on the hub's runtime counter when it doesn't. The first
reading moves every task's last-done mark onto the printer's scale, so no
task changes state at the switch, and later readings only add what the
printer's counters went up by.
"""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
from backend.app.api.routes import maintenance as maint_routes
from backend.app.core.database import Base
from backend.app.models.maintenance import MaintenanceType, PrinterMaintenance
from backend.app.models.printer import Printer
from backend.app.services.printer_print_time import (
    advance,
    bambu_counter_groups,
    hub_hours,
    new_item_start_hours,
    printer_total_hours,
    record_reading,
    set_total_hours,
    total_seconds,
)

HOUR = 3600

# Captured from hub02's H3C on 2026-11-30 (nozzle_rack as the engine keeps it).
H3C_RACK = [
    {"id": 16 + i, "addr_id": i, "print_time_s": t, "serial_number": f"H3C-{i}"}
    for i, t in enumerate([25697, 3720, 10668, 22633, 51127, 7, 11415, 69338, 112890])
]
# hub02's H2C: left hotend (id 0), the mounted right hotend unreadable (id 1),
# and the rack that feeds the right side (16-21).
H2C_RACK = [
    {"id": 0, "print_time_s": 454542, "serial_number": "L-7755"},
    {"id": 1, "print_time_s": 0, "serial_number": "N/A"},
    {"id": 16, "print_time_s": 106555, "serial_number": "R-2065"},
    {"id": 17, "print_time_s": 17614, "serial_number": "R-0624"},
    {"id": 18, "print_time_s": 144377, "serial_number": "R-8436"},
    {"id": 19, "print_time_s": 71573, "serial_number": "R-3538"},
    {"id": 21, "print_time_s": 193040, "serial_number": "R-2051"},
]
# hub02's H2D: both hotends report 0.
H2D_RACK = [
    {"id": 0, "print_time_s": 0, "serial_number": "N/A"},
    {"id": 1, "print_time_s": 0, "serial_number": "N/A"},
]


class TestBambuCounters:
    def test_h3c_rack_is_one_toolhead(self):
        groups = bambu_counter_groups(H3C_RACK)
        assert list(groups) == ["toolhead"]
        assert sum(groups["toolhead"].values()) == 307495

    def test_h2c_counts_each_side(self):
        groups = bambu_counter_groups(H2C_RACK)
        assert groups["left"] == {"sn:L-7755": 454542}
        assert sum(groups["right"].values()) == 533159
        # The unreadable mounted hotend is keyed by its slot, not "N/A".
        assert groups["right"]["id:1"] == 0

    def test_h2c_total_is_the_larger_side(self):
        state = advance(None, "bambu_hotends", bambu_counter_groups(H2C_RACK))
        assert total_seconds(state) == 533159

    @pytest.mark.parametrize("rack", [H2D_RACK, [], None, [{"id": 0, "print_time_s": None}]])
    def test_no_time_reported_is_none(self, rack):
        assert bambu_counter_groups(rack) is None

    def test_bad_values_are_skipped(self):
        rack = [{"id": 0, "print_time_s": True}, {"id": 1, "print_time_s": -5}, {"id": 16, "print_time_s": 60}]
        assert bambu_counter_groups(rack) == {"right": {"id:16": 60}}


class TestAdvance:
    def test_first_read_is_the_whole_count(self):
        state = advance(None, "moonraker", {"moonraker": {"total_print_time": 198950}})
        assert total_seconds(state) == 198950

    def test_later_reads_add_the_increase(self):
        state = advance(None, "moonraker", {"moonraker": {"total_print_time": 1000}})
        state = advance(state, "moonraker", {"moonraker": {"total_print_time": 1600}})
        assert total_seconds(state) == 1600

    def test_a_cleared_history_adds_nothing_then_counts_on(self):
        state = advance(None, "moonraker", {"moonraker": {"total_print_time": 5000}})
        state = advance(state, "moonraker", {"moonraker": {"total_print_time": 0}})
        assert total_seconds(state) == 5000
        state = advance(state, "moonraker", {"moonraker": {"total_print_time": 700}})
        assert total_seconds(state) == 5700

    def test_a_hotend_that_leaves_keeps_the_total(self):
        groups = bambu_counter_groups(H3C_RACK)
        state = advance(None, "bambu_hotends", groups)
        fewer = {"toolhead": {k: v for k, v in groups["toolhead"].items() if k != "sn:H3C-8"}}
        state = advance(state, "bambu_hotends", fewer)
        assert total_seconds(state) == 307495

    def test_a_hotend_that_returns_adds_only_what_it_printed_meanwhile(self):
        groups = {"toolhead": {"sn:a": 100, "sn:b": 50}}
        state = advance(None, "bambu_hotends", groups)
        state = advance(state, "bambu_hotends", {"toolhead": {"sn:a": 100}})
        state = advance(state, "bambu_hotends", {"toolhead": {"sn:a": 100, "sn:b": 80}})
        assert total_seconds(state) == 180

    def test_a_new_hotend_adds_only_what_it_prints_here(self):
        state = advance(None, "bambu_hotends", {"toolhead": {"sn:a": 100}})
        state = advance(state, "bambu_hotends", {"toolhead": {"sn:a": 100, "sn:used": 9000}})
        state = advance(state, "bambu_hotends", {"toolhead": {"sn:a": 100, "sn:used": 9060}})
        assert total_seconds(state) == 160

    def test_both_h2c_sides_printing_the_same_job_count_once(self):
        state = advance(None, "bambu_hotends", {"left": {"sn:l": 1000}, "right": {"sn:r": 1000}})
        state = advance(state, "bambu_hotends", {"left": {"sn:l": 1600}, "right": {"sn:r": 1500}})
        assert total_seconds(state) == 1600

    def test_advance_leaves_the_old_state_alone(self):
        old = advance(None, "moonraker", {"moonraker": {"total_print_time": 10}})
        snapshot = json.dumps(old, sort_keys=True)
        advance(old, "moonraker", {"moonraker": {"total_print_time": 20}})
        assert json.dumps(old, sort_keys=True) == snapshot


def _printer(**kw):
    base = {"runtime_seconds": 0, "print_hours_offset": 0.0, "reported_print_seconds": None}
    base.update(kw)
    return SimpleNamespace(**base)


class TestTotals:
    def test_hub_count_without_a_printer_count(self):
        p = _printer(runtime_seconds=10 * HOUR, print_hours_offset=2.0)
        assert printer_total_hours(p) == pytest.approx(12.0)
        assert new_item_start_hours(p) == 0.0

    def test_printer_count_wins(self):
        p = _printer(runtime_seconds=10 * HOUR, reported_print_seconds=55 * HOUR)
        assert printer_total_hours(p) == pytest.approx(55.0)

    def test_set_total_by_hand_on_a_printer_count(self):
        state = advance(None, "moonraker", {"moonraker": {"total_print_time": 50 * HOUR}})
        p = _printer(reported_print_seconds=50 * HOUR, reported_print_counters=json.dumps(state))
        assert set_total_hours(p, 80.0) is True
        assert p.reported_print_seconds == 80 * HOUR
        # Later readings still add on top of the correction.
        state = advance(
            json.loads(p.reported_print_counters), "moonraker", {"moonraker": {"total_print_time": 51 * HOUR}}
        )
        assert total_seconds(state) == 81 * HOUR

    def test_set_total_by_hand_without_a_printer_count(self):
        assert set_total_hours(_printer(reported_print_counters=None), 80.0) is False


async def _db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


class TestFirstReading:
    @pytest.mark.asyncio
    async def test_switch_keeps_every_task_where_it_was(self):
        engine, sm = await _db()
        try:
            async with sm() as db:
                printer = Printer(
                    id=9,
                    name="U1",
                    serial_number="klipper:u1",
                    ip_address="192.0.2.58",
                    model="Snapmaker U1",
                    runtime_seconds=2 * HOUR,
                )
                t1 = MaintenanceType(name="Lube rails", default_interval_hours=50.0, interval_type="hours")
                t2 = MaintenanceType(name="Clean bed", default_interval_hours=30.0, interval_type="days")
                db.add_all([printer, t1, t2])
                await db.flush()
                # Rails logged done at hub hour 1.5; bed never done.
                db.add_all(
                    [
                        PrinterMaintenance(printer_id=9, maintenance_type_id=t1.id, last_performed_hours=1.5),
                        PrinterMaintenance(printer_id=9, maintenance_type_id=t2.id, last_performed_hours=0.0),
                    ]
                )
                await db.commit()

                before = hub_hours(printer)
                await record_reading(db, printer, "moonraker", {"moonraker": {"total_print_time": 55 * HOUR}})
                await db.commit()

                rows = {
                    r.maintenance_type_id: r.last_performed_hours
                    for r in (await db.execute(select(PrinterMaintenance))).scalars()
                }
                gap = 55.0 - before
                assert rows[t1.id] == pytest.approx(1.5 + gap)
                assert rows[t2.id] == pytest.approx(0.0 + gap)
                assert printer.reported_print_seconds == 55 * HOUR
                assert printer.reported_print_source == "moonraker"
                # Hours since the rails were done: 0.5 before and after.
                assert printer_total_hours(printer) - rows[t1.id] == pytest.approx(before - 1.5)
                # A task added later starts at the same moment the others count from.
                assert new_item_start_hours(printer) == pytest.approx(gap)

                # A second reading only adds the increase; no second shift.
                await record_reading(db, printer, "moonraker", {"moonraker": {"total_print_time": 56 * HOUR}})
                await db.commit()
                rail = await db.scalar(
                    select(PrinterMaintenance).where(PrinterMaintenance.maintenance_type_id == t1.id)
                )
                assert rail.last_performed_hours == pytest.approx(1.5 + gap)
                assert printer.reported_print_seconds == 56 * HOUR
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_overview_uses_and_names_the_printer_count(self):
        engine, sm = await _db()
        try:
            async with sm() as db:
                printer = Printer(
                    id=5, name="voron01", serial_number="klipper:v", ip_address="192.0.2.121", model="Voron 2.4"
                )
                db.add(printer)
                await db.commit()
                ov = await maint_routes._get_printer_maintenance_internal(5, db, commit=True)
                assert ov.print_hours_source == "hub"
                assert ov.print_hours_reported_by is None

                await record_reading(db, printer, "moonraker", {"moonraker": {"total_print_time": 300 * HOUR}})
                await db.commit()
                ov = await maint_routes._get_printer_maintenance_internal(5, db, commit=True)
                assert ov.print_hours_source == "printer"
                assert ov.print_hours_reported_by == "moonraker"
                assert ov.total_print_hours == pytest.approx(300.0)
                # The tasks made before the switch keep their hours since done.
                hour_items = [i for i in ov.maintenance_items if i.interval_type == "hours"]
                assert hour_items
                assert all(i.hours_since_maintenance == pytest.approx(0.0) for i in hour_items)
        finally:
            await engine.dispose()
