"""How a Bambu Lab printer's model is written, and where it comes from when nobody says it (OPHQ-339)."""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend.app.core.database import _short_bambu_model_names
from backend.app.utils.printer_models import bambu_model_name, model_from_serial


@pytest.mark.parametrize(
    ("typed", "kept"),
    [
        ("Bambu Lab X1 Carbon", "X1C"),
        ("bambu lab  x1 carbon ", "X1C"),
        ("X1 Carbon", "X1C"),
        ("x1c", "X1C"),
        ("Bambu Lab A1 mini", "A1 Mini"),
        ("a1 MINI", "A1 Mini"),
        ("Bambu Lab H2D Pro", "H2D Pro"),
        ("Bambu Lab P3C", "P3C"),
        # The printer's own code is known everywhere and stays.
        ("N10", "N10"),
        ("o1d", "O1D"),
        # A model newer than this program.
        ("Bambu Lab Z9", "Z9"),
        ("Z9", "Z9"),
        ("  ", None),
        (None, None),
    ],
)
def test_a_model_is_written_the_way_the_checks_know_it(typed, kept):
    assert bambu_model_name(typed) == kept


def test_a_serial_number_says_the_model_only_where_it_is_sure():
    assert model_from_serial("00M09A000000001") == "X1C"
    assert model_from_serial(" 32x0000000000") == "H3C"
    assert model_from_serial("09400A000000001") is None  # shared by the H2 series
    assert model_from_serial("") is None and model_from_serial(None) is None


async def test_printers_already_there_are_put_right_once():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE printers (id INTEGER PRIMARY KEY, connection_type TEXT, model TEXT)"))
        for i, (kind, model) in enumerate(
            [("bambu", "Bambu Lab X1 Carbon"), ("bambu", "N10"), ("bambu", None), ("klipper", "Bambu Lab X1 Carbon")]
        ):
            await conn.execute(text("INSERT INTO printers VALUES (:i, :k, :m)"), {"i": i, "k": kind, "m": model})
        for _ in range(2):
            await _short_bambu_model_names(conn)
            rows = await conn.execute(text("SELECT model FROM printers ORDER BY id"))
            assert [r[0] for r in rows] == ["X1C", "N10", None, "Bambu Lab X1 Carbon"]
    await engine.dispose()
