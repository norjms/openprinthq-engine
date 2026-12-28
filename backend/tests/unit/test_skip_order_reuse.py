"""Objects a queued job leaves out, the order with fewer swaps, and a file that isn't sent twice."""

import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.core.config import settings
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services import plate_objects, print_scheduler as sched, upload_reuse
from backend.app.services.job_order import fewer_swaps, signature
from backend.app.services.print_scheduler import PrintScheduler

GCODE = """; header
EXCLUDE_OBJECT_DEFINE NAME=Cube_id_0_copy_0 CENTER=50,60 POLYGON=[[1,1]]
EXCLUDE_OBJECT_DEFINE NAME=Cube_id_0_copy_1 CENTER=90,60
EXCLUDE_OBJECT_DEFINE NAME=Lid_id_1_copy_0
PRINT_START
EXCLUDE_OBJECT_START NAME=Cube_id_0_copy_0
G1 X1
EXCLUDE_OBJECT_END NAME=Cube_id_0_copy_0
EXCLUDE_OBJECT_START NAME=Lid_id_1_copy_0
"""
INFO = """<config><plate><metadata key="index" value="1"/><metadata key="prediction" value="600"/>
<object identify_id="11" name="A.stl" skipped="false"/><object identify_id="22" name="B.stl" skipped="false"/>
<filament id="1" type="PLA" color="#FF0000" used_g="12.5"/></plate></config>"""


@pytest.fixture
async def files(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "base_dir", tmp_path)
    (tmp_path / "k.gcode").write_text(GCODE)
    with zipfile.ZipFile(tmp_path / "b.gcode.3mf", "w") as z:
        z.writestr("Metadata/slice_info.config", INFO)
        z.writestr("Metadata/plate_1.gcode", "G28\nG1 X1\n")
    rows = [
        LibraryFile(filename=n, file_path=n, file_type=n.rsplit(".", 1)[1], file_size=1)
        for n in ("k.gcode", "b.gcode.3mf")
    ]
    db_session.add_all(rows)
    await db_session.commit()
    return SimpleNamespace(klipper=rows[0].id, bambu=rows[1].id, dir=tmp_path)


# --- objects --------------------------------------------------------------------------------------------------------
def test_a_klipper_file_leaves_out_before_the_first_object(tmp_path):
    f = tmp_path / "k.gcode"
    f.write_text(GCODE)
    objects, how = plate_objects.objects_of(f, "k.gcode")
    assert how == "klipper" and [o["name"] for o in objects.values()] == ["Cube (1)", "Cube (2)", "Lid (1)"]
    assert objects[1]["x"] == 50
    out = plate_objects.without(f, [2, 3])
    lines = out.read_text().splitlines()
    out.unlink()
    at = lines.index("EXCLUDE_OBJECT NAME=Cube_id_0_copy_1")
    assert lines[at + 1] == "EXCLUDE_OBJECT NAME=Lid_id_1_copy_0"
    assert lines[at - 1] == "PRINT_START" and lines[at + 2].startswith("EXCLUDE_OBJECT_START")
    assert [line for line in lines if not line.startswith("EXCLUDE_OBJECT NAME=")] == GCODE.splitlines()


@pytest.mark.parametrize(("ids", "says"), [([1, 2, 3], "At least one"), ([9], "no object 9")])
def test_what_can_not_be_left_out(tmp_path, ids, says):
    f = tmp_path / "k.gcode"
    f.write_text(GCODE)
    with pytest.raises(ValueError, match=says):
        plate_objects.check(ids, plate_objects.objects_of(f, "k.gcode")[0])


async def test_a_job_leaves_objects_out(async_client, printer_factory, files):
    printer = await printer_factory()
    body = {"printer_id": printer.id, "library_file_id": files.bambu, "manual_start": True, "skip_objects": [22]}
    made = await async_client.post("/api/v1/queue/", json=body)
    assert made.status_code == 200, made.text
    assert made.json()["skip_objects"] == [22]
    path = f"/api/v1/queue/{made.json()['id']}"
    got = (await async_client.get(f"{path}/objects")).json()
    assert got["can_skip"] and [(o["name"], o["skipped"]) for o in got["objects"]] == [
        ("A.stl", False),
        ("B.stl", True),
    ]
    assert (await async_client.patch(path, json={"skip_objects": [11, 22]})).status_code == 400
    assert (await async_client.patch(path, json={"priority": 75})).json()["skip_objects"] == [22]
    # The numbers are one file's: another file prints whole
    moved = await async_client.patch(path, json={"library_file_id": files.klipper})
    if moved.status_code == 200:
        assert moved.json()["skip_objects"] is None
    assert (await async_client.patch(path, json={"skip_objects": []})).json()["skip_objects"] is None


async def test_a_file_for_another_kind_of_printer_is_refused(async_client, printer_factory, files):
    printer = await printer_factory()
    body = {"printer_id": printer.id, "library_file_id": files.klipper, "manual_start": True, "skip_objects": [2]}
    got = await async_client.post("/api/v1/queue/", json=body)
    assert got.status_code == 400


async def test_a_finished_print_says_what_was_given_up(
    async_client, printer_factory, archive_factory, files, db_session
):
    printer = await printer_factory()
    a = await archive_factory(printer.id, filename="b.gcode.3mf", file_path="b.gcode.3mf")
    a.extra_data = {"skipped_objects": [11]}
    await db_session.commit()
    got = (await async_client.get(f"/api/v1/archives/{a.id}/objects")).json()
    assert {o["id"]: o["skipped"] for o in got["objects"]} == {11: True, 22: False}


async def test_a_bambu_printer_is_told_until_it_did_it(db_session, test_engine, printer_factory, monkeypatch):
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("backend.app.core.database.async_session", maker)
    plate_objects._TRIES.clear()
    printer = await printer_factory()
    db_session.add(PrintQueueItem(printer_id=printer.id, status="printing", skip_objects=[11, 22]))
    await db_session.commit()
    client = SimpleNamespace(state=SimpleNamespace(skipped_objects=[11]), skip_objects=MagicMock(return_value=True))
    assert await plate_objects.tell_printer(printer.id, client)
    client.skip_objects.assert_called_once_with([22])
    client.state.skipped_objects = [11, 22]
    assert not await plate_objects.tell_printer(printer.id, client)
    client.state.skipped_objects = []  # refused each time: it stops asking
    assert [await plate_objects.tell_printer(printer.id, client) for _ in range(4)] == [True, True, False, False]


# --- order ----------------------------------------------------------------------------------------------------------
def test_the_filament_in_use_goes_on():
    red, blue, both = ({"type": "PLA", "color": c} for c in ("#FF0000", "0000ff", "x"))
    sig = {1: [red], 2: [blue], 3: [red], 4: [red, blue], 5: [], 6: [blue]}
    jobs = list(sig)
    run = lambda first, group=lambda i: 0: fewer_swaps(  # noqa: E731
        jobs, lambda i: signature(sig[i]), lambda i: signature(first), group
    )
    assert run([blue]) == [2, 6, 4, 1, 3, 5]
    assert run([]) == [1, 3, 4, 2, 6, 5]
    # Priorities (groups) don't mix
    assert run([blue], lambda i: i > 3) == [2, 1, 3, 6, 4, 5]
    assert both["color"] == "x"


async def test_the_scheduler_orders_by_the_last_print(db_session, printer_factory):
    from datetime import datetime, timedelta

    a, b = await printer_factory(), await printer_factory()
    now = datetime(2026, 12, 28, 8)
    db_session.add_all(
        [
            PrintQueueItem(printer_id=a.id, status="completed", plate_id=1, started_at=now),
            PrintQueueItem(printer_id=a.id, status="completed", plate_id=2, started_at=now - timedelta(hours=3)),
        ]
    )
    jobs = [
        PrintQueueItem(printer_id=p.id, status="pending", plate_id=c, position=i, priority=50)
        for i, (p, c) in enumerate([(a, 2), (b, 2), (a, 1), (b, 1)])
    ]
    db_session.add_all(jobs)
    await db_session.commit()
    s = PrintScheduler()

    async def needs(_db, item):
        return [{"type": "PLA", "color": str(item.plate_id)}]

    s._cached_requirements = needs
    got = await s._order_for_fewer_swaps(db_session, jobs)
    assert got == [jobs[2], jobs[1], jobs[0], jobs[3]]


# --- not twice ------------------------------------------------------------------------------------------------------
async def test_klipper_gets_a_file_once(files, db_session, printer_factory):
    upload_reuse._ON_KLIPPER.clear()
    printer = await printer_factory(connection_type="klipper", moonraker_port=7125)
    store, upload = {}, AsyncMock()

    async def put(ip, port, local_path, remote_name, api_key):
        store[remote_name] = {"size": Path(local_path).stat().st_size, "modified": 100.0 + upload.await_count}
        await upload(Path(local_path).read_text())

    async def info(ip, name, **_):
        return store.get(name)

    s = PrintScheduler()
    s._propagate_owner_to_printer_manager = AsyncMock()

    async def run(**kw):
        item = PrintQueueItem(printer_id=printer.id, library_file_id=files.klipper, status="pending", **kw)
        db_session.add(item)
        await db_session.commit()
        with (
            patch("backend.app.services.klipper.moonraker_files.upload_gcode", put),
            patch("backend.app.services.klipper.moonraker_files.file_info", info),
            patch.object(sched.printer_manager, "start_print", MagicMock(return_value=True)),
            patch.object(s, "_external_slot_mapping", AsyncMock(return_value=None)),
        ):
            await s._start_print_klipper(db_session, item, printer)
        assert item.status == "printing", item.error_message

    await run()
    await run()
    assert upload.await_count == 1
    await run(skip_objects=[2])  # not the same file
    assert upload.await_count == 2 and "EXCLUDE_OBJECT NAME=Cube_id_0_copy_1" in upload.await_args.args[0]
    await run()
    assert upload.await_count == 3
    store["k.gcode"]["modified"] = 1.0  # somebody replaced it
    await run()
    assert upload.await_count == 4


async def test_a_bambu_file_stays_only_for_another_copy(db_session, printer_factory, files):
    from datetime import datetime

    from backend.app.api.routes.settings import set_setting

    p = await printer_factory()
    done = PrintQueueItem(
        printer_id=p.id, library_file_id=files.bambu, status="completed", started_at=datetime(2026, 1, 1)
    )
    nxt = PrintQueueItem(printer_id=p.id, library_file_id=files.bambu, status="pending")
    db_session.add_all([done, nxt])
    await db_session.commit()
    sent = {"path": "/b.gcode.3mf", "sha": "s", "size": 5}
    upload_reuse.SENT[p.id] = sent
    keep = lambda: upload_reuse.keep_after_print(db_session, p.id, [sent["path"]])  # noqa: E731
    assert not await keep()  # off by default
    await set_setting(db_session, upload_reuse.SETTING, "true")
    for change in ({"manual_start": True}, {"library_file_id": files.klipper}, {"plate_id": 2}):
        before = {k: getattr(nxt, k) for k in change}
        for k, v in change.items():
            setattr(nxt, k, v)
        await db_session.commit()
        assert not await keep(), change
        for k, v in before.items():
            setattr(nxt, k, v)
    done.auto_off_after = True
    assert not await keep()
    done.auto_off_after = False
    await db_session.commit()
    assert await keep()
    assert await upload_reuse.no_longer_wanted(db_session, set()) == []
    nxt.status = "cancelled"
    await db_session.commit()
    assert await upload_reuse.no_longer_wanted(db_session, {p.id}) == []
    assert await upload_reuse.no_longer_wanted(db_session, set()) == [(p.id, sent["path"])]
    # Taken once, and only when it is the same file
    assert await upload_reuse.take(db_session, p.id, sent["path"], "s", 5) == (True, None)
    assert await upload_reuse.take(db_session, p.id, sent["path"], "s", 5) == (False, None)
    nxt.status = "pending"
    await db_session.commit()
    assert await keep()
    assert await upload_reuse.take(db_session, p.id, "/other.3mf", "t", 9) == (False, sent["path"])


# --- the ordered color ----------------------------------------------------------------------------------------------
async def test_an_ordered_color_is_matched_like_the_files_own():
    import json

    s = PrintScheduler()
    file = [{"slot_id": 1, "type": "PLA", "color": "#FF0000", "tray_info_idx": "GFA00"}, {"slot_id": 2, "type": "PETG"}]
    s._cached_requirements = AsyncMock(return_value=file)
    base = {"filament_confirmed": False, "skip_filament_check": False, "use_ams": True, "match_level": None}
    ordered = [{"slot_id": 1, "type": "PLA", "color": "#0000FF", "by_level": True}]
    ctx = await s._item_filament_ctx(
        None, SimpleNamespace(**base, filament_overrides=json.dumps(ordered)), {"level": "close"}
    )
    assert ctx["requirements"][0] == {"slot_id": 1, "type": "PLA", "color": "#0000FF", "tray_info_idx": ""}
    assert ctx["requirements"][1] == file[1] and file[0]["color"] == "#FF0000"
    # Any other override keeps its own rules
    ordered[0].pop("by_level")
    assert (
        await s._item_filament_ctx(
            None, SimpleNamespace(**base, filament_overrides=json.dumps(ordered)), {"level": "close"}
        )
        is None
    )
