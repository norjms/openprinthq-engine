"""A queued job carries a note, says what it waits for in one word and names its filaments."""

from __future__ import annotations

import json
import zipfile

import pytest
from httpx import AsyncClient

from backend.app.core.config import settings
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.farm_queue import requeue_failed

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

SLICE_INFO = """<config><plate><metadata key="index" value="1"/><metadata key="prediction" value="600"/>
<filament id="1" type="PLA" color="#FF0000" used_g="12.5"/><filament id="3" type="PETG" color="#FFFFFF" used_g="2"/>
<filament id="2" type="ABS" color="#000000" used_g="0"/></plate></config>"""


async def _file(db_session, tmp_path, monkeypatch, presets) -> int:
    monkeypatch.setattr(settings, "base_dir", tmp_path)
    with zipfile.ZipFile(tmp_path / "part.gcode.3mf", "w") as zf:
        zf.writestr("Metadata/slice_info.config", SLICE_INFO)
        zf.writestr("Metadata/plate_1.gcode", "G28")
        if presets is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps({"filament_settings_id": presets}))
    file = LibraryFile(filename="part.gcode.3mf", file_path="part.gcode.3mf", file_type="3mf", file_size=1)
    db_session.add(file)
    await db_session.commit()
    return file.id


async def test_a_note_is_kept_changed_and_cleared(
    async_client: AsyncClient, db_session, printer_factory, tmp_path, monkeypatch
):
    printer_id = (await printer_factory()).id
    file_id = await _file(db_session, tmp_path, monkeypatch, None)
    body = {
        "printer_id": printer_id,
        "library_file_id": file_id,
        "manual_start": True,
        "note": "  use the smooth plate ",
    }
    made = await async_client.post("/api/v1/queue/", json=body)
    assert made.status_code == 200, made.text
    item = made.json()
    assert item["note"] == "use the smooth plate"

    path = f"/api/v1/queue/{item['id']}"
    assert (await async_client.patch(path, json={"priority": 75})).json()["note"] == "use the smooth plate"
    assert (await async_client.patch(path, json={"note": "blue, not red"})).json()["note"] == "blue, not red"
    assert (await async_client.patch(path, json={"note": " "})).json()["note"] is None
    assert (await async_client.patch(path, json={"note": "x" * 1001})).status_code == 422


async def test_a_retry_keeps_the_note(db_session, printer_factory, archive_factory):
    printer = await printer_factory()
    archive = await archive_factory(printer.id)
    item = PrintQueueItem(
        printer_id=printer.id, archive_id=archive.id, status="failed", position=1, max_retries=1, note="for Anna"
    )
    db_session.add(item)
    await db_session.flush()
    assert (await requeue_failed(db_session, item)).note == "for Anna"


async def test_the_filaments_are_named_as_in_the_slicer(
    async_client: AsyncClient, db_session, printer_factory, tmp_path, monkeypatch
):
    printer_id = (await printer_factory()).id
    presets = ["Bambu PLA Basic @BBL X1C", "Generic ABS", "My PETG"]
    file_id = await _file(db_session, tmp_path, monkeypatch, presets)
    body = {"printer_id": printer_id, "library_file_id": file_id, "manual_start": True}
    item = (await async_client.post("/api/v1/queue/", json=body)).json()
    assert [(f["slot_id"], f["name"], f["used_g"]) for f in item["filaments"]] == [
        (1, "Bambu PLA Basic", 12.5),
        (3, "My PETG", 2.0),
    ]


async def test_a_file_without_names_still_lists_its_filaments(
    async_client: AsyncClient, db_session, printer_factory, tmp_path, monkeypatch
):
    printer_id = (await printer_factory()).id
    file_id = await _file(db_session, tmp_path, monkeypatch, None)
    body = {"printer_id": printer_id, "library_file_id": file_id, "manual_start": True}
    item = (await async_client.post("/api/v1/queue/", json=body)).json()
    assert [(f["type"], f["name"]) for f in item["filaments"]] == [("PLA", None), ("PETG", None)]
