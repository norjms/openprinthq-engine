"""Groups scoped the old OPHQ way (#57) keep their limits after the move to
upstream's restrict_printers scope (#1727). Idempotent."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.core.database import run_migrations


@pytest.fixture(autouse=True)
def force_sqlite_dialect(monkeypatch):
    from backend.app.core import database as database_module, db_dialect

    monkeypatch.setattr(db_dialect, "is_sqlite", lambda: True)
    monkeypatch.setattr(db_dialect, "is_postgres", lambda: False)
    monkeypatch.setattr(database_module, "is_sqlite", lambda: True)


@pytest.mark.asyncio
async def test_fork_scopes_move_to_restrict_printers():
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.app.core.database import Base, load_all_models
    from backend.app.models.group import Group
    from backend.app.models.printer import Printer

    load_all_models()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSession(engine) as db:
        p1 = Printer(name="P1", serial_number="S1", ip_address="1.2.3.4", access_code="x", location="Shop A")
        p2 = Printer(name="P2", serial_number="S2", ip_address="1.2.3.5", access_code="x", location="shop a")
        p3 = Printer(name="P3", serial_number="S3", ip_address="1.2.3.6", access_code="x", location="Lab")
        db.add_all([p1, p2, p3])
        await db.flush()
        by_id = Group(name="By id", permissions=[], scope_printer_ids=[p3.id, 999])
        by_loc = Group(name="By location", permissions=[], scope_locations=["SHOP A", "Basement"])
        empty = Group(name="Empty", permissions=[], scope_printer_ids=[])
        open_group = Group(name="Open", permissions=[])
        db.add_all([by_id, by_loc, empty, open_group])
        await db.flush()
        ids = {g.name: g.id for g in (by_id, by_loc, empty, open_group)}
        p3_id = p3.id
        await db.commit()

    for _ in range(2):
        async with engine.begin() as conn:
            await run_migrations(conn)

    async with engine.connect() as conn:
        groups = {
            row[0]: (bool(row[1]), row[2], row[3])
            for row in await conn.execute(
                text("SELECT id, restrict_printers, scope_printer_ids, scope_locations FROM groups")
            )
        }
        printers = (await conn.execute(text("SELECT group_id, printer_id FROM group_printers"))).fetchall()
        locations = (await conn.execute(text("SELECT group_id, location FROM group_locations"))).fetchall()
    await engine.dispose()

    assert groups[ids["By id"]] == (True, None, None)
    assert groups[ids["By location"]] == (True, None, None)
    # An empty fork scope granted nothing, so it stays restricted to nothing.
    assert groups[ids["Empty"]] == (True, None, None)
    assert groups[ids["Open"]] == (False, None, None)
    # The deleted printer 999 is dropped; no duplicates on the second run.
    assert sorted(printers) == [(ids["By id"], p3_id)]
    # Case variants all match, as they did in the fork; an
    # unused location is kept as given.
    assert sorted(locations) == sorted(
        [(ids["By location"], "Shop A"), (ids["By location"], "shop a"), (ids["By location"], "Basement")]
    )
