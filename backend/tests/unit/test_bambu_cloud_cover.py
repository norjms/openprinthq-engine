"""The model picture of a print sent through Bambu's cloud, whose file the engine never had."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import backend.app.api.routes.printers as printers_mod
from backend.app.core import database
from backend.app.core.config import settings
from backend.app.models.archive import PrintArchive
from backend.app.models.print_log import INCLUDE_OPEN_RUNS, RUN_OPEN, PrintLogEntry
from backend.app.models.printer import Printer
from backend.app.services import bambu_cloud, bambu_cloud_cover as cover_mod
from backend.app.services.bambu_cloud_cover import Outcome

pytestmark = pytest.mark.asyncio

SERIAL = "09400A000000153"
PNG = b"\x89PNG\r\n\x1a\nthe-model"
SECRET = "X-Amz-Signature=do-not-log-me"


class FakeCloud:
    """Bambu's API and the picture store behind it, with every request counted."""

    def __init__(self):
        self.tasks: dict[str, dict] = {}
        self.pictures: dict[str, bytes] = {}
        self.asked: list[str] = []
        self.down = False

    def add(self, task_id: str, picture: bytes | None = PNG, serial: str = SERIAL) -> None:
        url = f"https://store.example/{task_id}.png?{SECRET}" if picture is not None else ""
        self.tasks[task_id] = {"id": int(task_id), "deviceId": serial, "cover": url}
        if picture is not None:
            self.pictures[f"/{task_id}.png"] = picture

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "store.example":
            assert "authorization" not in request.headers, "the account's token went to the picture store"
            return httpx.Response(200, content=self.pictures[request.url.path])
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer tok"
        task_id = request.url.path.rsplit("/", 1)[-1]
        self.asked.append(task_id)
        if self.down:
            raise httpx.ConnectError(f"no route to https://x/?{SECRET}", request=request)
        if task_id not in self.tasks:
            return httpx.Response(404, json={"code": 404, "error": "not found"})
        return httpx.Response(200, json=self.tasks[task_id])


@pytest.fixture
async def cloud(test_engine, tmp_path):
    fake = FakeCloud()
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    cover_mod._answers.clear()
    cover_mod._retry_after.clear()
    cover_mod._inflight.clear()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    with (
        patch.object(database, "async_session", maker),
        patch.object(settings, "base_dir", tmp_path),
        patch.object(settings, "archive_dir", tmp_path / "archive"),
        patch.object(bambu_cloud, "_shared_http_client", client),
        patch.object(cover_mod, "FILL_PAUSE_S", 0),
        patch("backend.app.services.camera_cloud._cloud_credentials", AsyncMock(return_value=("tok", "global"))),
        patch("backend.app.core.websocket.ws_manager.send_archive_updated", AsyncMock()),
    ):
        fake.maker = maker
        yield fake
    await client.aclose()


async def _printer(maker, **over) -> int:
    values = {"name": "H3C", "serial_number": SERIAL, "ip_address": "192.0.2.8", "access_code": "x", "model": "H3C"}
    async with maker() as db:
        printer = Printer(**{**values, **over})
        db.add(printer)
        await db.commit()
        return printer.id


async def _archive(maker, printer_id: int, subtask_id: str | None, **over) -> int:
    values = {
        "printer_id": printer_id,
        "filename": "Gift Box.3mf",
        "file_path": "",
        "file_size": 0,
        "print_name": "Gift Box",
        "status": "completed",
        "subtask_id": subtask_id,
        "extra_data": {"no_3mf_available": True},
    }
    async with maker() as db:
        archive = PrintArchive(**{**values, **over})
        db.add(archive)
        await db.commit()
        db.add(PrintLogEntry(status=RUN_OPEN, archive_id=archive.id, print_name="Gift Box", printer_id=printer_id))
        await db.commit()
        return archive.id


async def _picture_paths(maker, archive_id: int) -> tuple[str | None, str | None]:
    async with maker() as db:
        archive = await db.get(PrintArchive, archive_id)
        run = await db.scalar(
            select(PrintLogEntry)
            .where(PrintLogEntry.archive_id == archive_id)
            .execution_options(**{INCLUDE_OPEN_RUNS: True})
        )
        return archive.thumbnail_path, run.thumbnail_path


class TestOnePrint:
    async def test_the_archive_and_its_run_get_the_picture_and_keep_it(self, cloud, tmp_path):
        printer_id = await _printer(cloud.maker)
        archive_id = await _archive(cloud.maker, printer_id, "1602679856")
        cloud.add("1602679856")

        assert (await cover_mod.ensure_archive_cover(archive_id)).cover.data == PNG
        archive_path, run_path = await _picture_paths(cloud.maker, archive_id)
        assert archive_path == run_path == f"archive/{archive_id}/cloud_thumbnail.png"
        assert (tmp_path / archive_path).read_bytes() == PNG

    async def test_a_print_of_another_printer_never_lends_its_picture(self, cloud):
        """The engine mints its own ids for the prints it sends; one can be another print's in the cloud."""
        printer_id = await _printer(cloud.maker)
        archive_id = await _archive(cloud.maker, printer_id, "192997055")
        cloud.add("192997055", serial="09400A000000377")

        assert (await cover_mod.ensure_archive_cover(archive_id)).outcome is Outcome.NONE
        assert await _picture_paths(cloud.maker, archive_id) == (None, None)

    async def test_a_picture_that_is_there_is_left_alone(self, cloud):
        printer_id = await _printer(cloud.maker)
        archive_id = await _archive(cloud.maker, printer_id, "5", thumbnail_path="archive/8/x/thumbnail.png")
        cloud.add("5")

        await cover_mod.ensure_archive_cover(archive_id)
        assert cloud.asked == []
        assert (await _picture_paths(cloud.maker, archive_id))[0] == "archive/8/x/thumbnail.png"

    @pytest.mark.parametrize(
        ("printer", "subtask_id"), [({}, "0"), ({}, None), ({}, "abc"), ({"connection_type": "klipper"}, "5")]
    )
    async def test_the_cloud_is_not_asked_about_prints_it_cannot_know(self, cloud, printer, subtask_id):
        archive_id = await _archive(cloud.maker, await _printer(cloud.maker, **printer), subtask_id)
        assert (await cover_mod.ensure_archive_cover(archive_id)).outcome is Outcome.NONE
        assert cloud.asked == []

    @pytest.mark.parametrize("picture", [b"<html>no</html>", b""])
    async def test_what_is_not_a_picture_is_not_kept(self, cloud, picture):
        archive_id = await _archive(cloud.maker, await _printer(cloud.maker), "5")
        cloud.add("5", picture)
        assert (await cover_mod.ensure_archive_cover(archive_id)).cover is None
        assert await _picture_paths(cloud.maker, archive_id) == (None, None)


class TestAskedOnce:
    async def test_a_known_answer_is_not_asked_for_again(self, cloud):
        cloud.add("5")
        for _ in range(3):
            assert (await cover_mod.cloud_cover(SERIAL, "5")).cover.data == PNG
            assert (await cover_mod.cloud_cover(SERIAL, "6")).outcome is Outcome.NONE
        assert cloud.asked == ["5", "6"]

    async def test_after_a_failure_the_next_try_waits(self, cloud, caplog):
        cloud.down = True
        with caplog.at_level(logging.DEBUG):
            for _ in range(3):
                assert (await cover_mod.cloud_cover(SERIAL, "5")).outcome is Outcome.LATER
        assert cloud.asked == ["5"]
        assert SECRET not in caplog.text

        cloud.down = False
        cloud.add("5")
        cover_mod._retry_after.clear()  # the wait is over
        assert (await cover_mod.cloud_cover(SERIAL, "5")).cover.data == PNG

    async def test_signed_out_asks_nothing(self, cloud):
        with patch("backend.app.services.camera_cloud._cloud_credentials", AsyncMock(return_value=None)):
            assert (await cover_mod.cloud_cover(SERIAL, "5")).outcome is Outcome.SIGNED_OUT
        assert cloud.asked == []

    async def test_a_block_page_says_nothing_about_the_print(self):
        blocked = httpx.MockTransport(lambda r: httpx.Response(403, html="<html>blocked</html>"))
        async with httpx.AsyncClient(transport=blocked) as client:
            service = bambu_cloud.BambuCloudService(client=client)
            service.set_token("tok")
            with pytest.raises(bambu_cloud.BambuCloudError):
                await service.get_print_task("5")


class TestTheHistory:
    async def test_only_prints_without_a_picture_are_filled_in(self, cloud):
        printer_id = await _printer(cloud.maker)
        old = await _archive(cloud.maker, printer_id, "1")
        gone = await _archive(cloud.maker, printer_id, "2")
        has = await _archive(cloud.maker, printer_id, "3", thumbnail_path="archive/8/x/thumbnail.png")
        cloud.add("1")
        cloud.add("3")

        assert await cover_mod.fill_missing_covers() == 1
        assert (await _picture_paths(cloud.maker, old))[0] == f"archive/{old}/cloud_thumbnail.png"
        assert (await _picture_paths(cloud.maker, gone))[0] is None
        assert (await _picture_paths(cloud.maker, has))[0] == "archive/8/x/thumbnail.png"
        assert sorted(cloud.asked) == ["1", "2"]

        # The next start leaves the one the account does not have alone; a new sign-in looks again.
        cover_mod._answers.clear()
        assert await cover_mod.fill_missing_covers() == 0
        assert len(cloud.asked) == 2
        cloud.add("2")
        assert await cover_mod.fill_missing_covers(recheck=True) == 1

    async def test_it_stops_while_the_cloud_does_not_answer(self, cloud):
        printer_id = await _printer(cloud.maker)
        for task_id in "123456":
            await _archive(cloud.maker, printer_id, task_id)
        cloud.down = True
        assert await cover_mod.fill_missing_covers() == 0
        assert len(cloud.asked) == 3

    async def test_the_file_s_own_picture_replaces_the_cloud_s(self, cloud, tmp_path):
        archive_id = await _archive(cloud.maker, await _printer(cloud.maker), "1")
        cloud.add("1")
        await cover_mod.ensure_archive_cover(archive_id)
        old, _ = await _picture_paths(cloud.maker, archive_id)
        async with cloud.maker() as db:
            (await db.get(PrintArchive, archive_id)).thumbnail_path = "archive/8/x/thumbnail.png"
            await db.commit()

        await cover_mod.replace_cloud_cover(archive_id, old)
        assert await _picture_paths(cloud.maker, archive_id) == ("archive/8/x/thumbnail.png",) * 2
        assert not (tmp_path / old).exists()


class TestThePrinterPage:
    """GET /printers/{id}/cover when the print's file cannot be read."""

    async def _get(self, printer_id: int, subtask_id: str, view: str | None = None):
        state = SimpleNamespace(state="RUNNING", subtask_name="Gift Box", subtask_id=subtask_id, gcode_file="x.gcode")
        no_file = AsyncMock(side_effect=HTTPException(404, "not on storage"))
        with (
            patch.object(printers_mod.printer_manager, "get_status", return_value=state),
            patch.object(printers_mod, "_cover_from_print_file", no_file),
        ):
            return await printers_mod.get_printer_cover(printer_id, view=view, _=None)

    @pytest.mark.parametrize("archived", [True, False])
    async def test_the_cloud_s_picture_is_served_and_asked_for_once(self, cloud, archived):
        printer_id = await _printer(cloud.maker)
        if archived:
            await _archive(cloud.maker, printer_id, "7", status="printing")
        cloud.add("7")
        for _ in range(3):
            response = await self._get(printer_id, "7")
            assert (response.body, response.media_type) == (PNG, "image/png")
        assert cloud.asked == ["7"]

    async def test_no_picture_anywhere_is_a_404_and_is_not_asked_for_again(self, cloud):
        printer_id = await _printer(cloud.maker)
        for _ in range(3):
            with pytest.raises(HTTPException) as e:
                await self._get(printer_id, "7")
            assert e.value.status_code == 404
        assert cloud.asked == ["7"]

    async def test_the_skip_objects_mask_is_never_a_picture(self, cloud):
        printer_id = await _printer(cloud.maker)
        cloud.add("7")
        with pytest.raises(HTTPException):
            await self._get(printer_id, "7", view="pick")
        assert cloud.asked == []
