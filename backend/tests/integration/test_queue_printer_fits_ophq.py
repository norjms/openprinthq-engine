"""A job only goes to a printer its file was sliced for, and never waits without a reason (OPHQ-347, OPHQ-348)."""

import pytest
from sqlalchemy import select

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer_group import PrinterGroup

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@pytest.fixture
def file_for(db_session):
    async def make(model, name="part.gcode.3mf"):
        f = LibraryFile(
            filename=name,
            file_path=f"/library/{name}",
            file_size=10,
            file_type="gcode.3mf",
            file_metadata={"sliced_for_model": model} if model else None,
        )
        db_session.add(f)
        await db_session.commit()
        return f

    return make


async def _add(client, **body):
    return await client.post("/api/v1/queue/", json=body)


async def test_another_machines_file_is_refused(async_client, printer_factory, file_for):
    h2d = await printer_factory(name="H2D", model="H2D")
    u1 = await printer_factory(name="U1", model="Snapmaker U1", connection_type="klipper")
    mk4s = await printer_factory(name="MK4S", model=None, connection_type="prusalink")
    f = await file_for("H2D")

    for printer in (u1, mk4s):
        answer = await _add(async_client, library_file_id=f.id, printer_id=printer.id)
        assert answer.status_code == 400
        assert "sliced for H2D" in answer.json()["detail"] and printer.name in answer.json()["detail"]
    assert (await _add(async_client, library_file_id=f.id, printer_id=h2d.id)).status_code == 200


async def test_moving_a_job_checks_the_file(async_client, printer_factory, file_for):
    h2d = await printer_factory(name="H2D", model="H2D")
    u1 = await printer_factory(name="U1", model="Snapmaker U1", connection_type="klipper")
    job = (await _add(async_client, library_file_id=(await file_for("H2D")).id, printer_id=h2d.id)).json()

    moved = await async_client.patch(f"/api/v1/queue/{job['id']}", json={"printer_id": u1.id})
    assert moved.status_code == 400 and "sliced for H2D" in moved.json()["detail"]
    several = await async_client.patch("/api/v1/queue/bulk", json={"item_ids": [job["id"]], "printer_id": u1.id})
    assert several.json()["updated_count"] == 0 and "sliced for H2D" in several.json()["message"]
    # With the file made for the other printer it goes.
    other = await file_for("Snapmaker U1", "part-u1.gcode.3mf")
    both = await async_client.patch(
        f"/api/v1/queue/{job['id']}", json={"printer_id": u1.id, "library_file_id": other.id}
    )
    assert both.status_code == 200, both.text


async def test_a_job_for_any_printer_of_a_model_moves_to_one(async_client, printer_factory, file_for):
    h2d = await printer_factory(name="H2D", model="H2D")
    job = (await _add(async_client, library_file_id=(await file_for("H2D")).id, target_model="H2D")).json()

    moved = await async_client.patch(f"/api/v1/queue/{job['id']}", json={"printer_id": h2d.id})

    assert moved.status_code == 200, moved.text
    assert (moved.json()["printer_id"], moved.json()["target_model"]) == (h2d.id, None)


async def test_a_job_for_a_group_moves_to_one(async_client, db_session, printer_factory, file_for):
    h2d = await printer_factory(name="H2D", model="H2D")
    group = PrinterGroup(name="Big ones", name_key="big ones", printers=[h2d])
    db_session.add(group)
    await db_session.commit()
    job = (await _add(async_client, library_file_id=(await file_for("H2D")).id, target_group_id=group.id)).json()

    moved = await async_client.patch(f"/api/v1/queue/{job['id']}", json={"printer_id": h2d.id})

    assert moved.status_code == 200, moved.text
    row = await db_session.scalar(select(PrintQueueItem).where(PrintQueueItem.id == job["id"]))
    await db_session.refresh(row)
    assert (row.printer_id, row.target_group_id) == (h2d.id, None)


async def test_taking_the_printer_off_leaves_it_to_every_printer_that_fits(async_client, printer_factory, file_for):
    mk4s = await printer_factory(name="MK4S", model="MK4S", connection_type="prusalink")
    f = await file_for("Prusa MK4S HF")
    job = (await _add(async_client, library_file_id=f.id, printer_id=mk4s.id)).json()

    one = await async_client.patch(f"/api/v1/queue/{job['id']}", json={"printer_id": None})
    assert (one.json()["printer_id"], one.json()["target_model"]) == (None, "MK4S")

    await async_client.patch(f"/api/v1/queue/{job['id']}", json={"printer_id": mk4s.id})
    await async_client.patch("/api/v1/queue/bulk", json={"item_ids": [job["id"]], "printer_id": None})
    again = (await async_client.get(f"/api/v1/queue/{job['id']}")).json()
    assert (again["printer_id"], again["target_model"]) == (None, "MK4S")


async def test_a_job_with_no_printer_named_goes_to_the_model_of_its_file(async_client, printer_factory, file_for):
    await printer_factory(name="H2D", model="H2D")
    assert (await _add(async_client, library_file_id=(await file_for("H2D")).id)).json()["target_model"] == "H2D"
    unknown = (await _add(async_client, library_file_id=(await file_for(None, "raw.gcode")).id)).json()
    assert (unknown["printer_id"], unknown["target_model"]) == (None, None)
