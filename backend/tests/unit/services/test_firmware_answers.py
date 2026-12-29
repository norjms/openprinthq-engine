"""What the firmware check says when it could, and could not, compare (OPHQ-326). Every list and printer is a stand-in."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from backend.app.services import brand_firmware, github_releases, klipper_firmware, octoprint_updates, prusa_firmware
from backend.app.services.firmware_check import API_KEY_TO_WIKI_PATH, FirmwareCheckService, FirmwareVersion
from backend.app.services.octoprint.octoprint_client import OctoPrintClient
from backend.app.utils.printer_models import PRINTER_MODEL_ID_MAP

PRINTER = SimpleNamespace(
    id=1, name="P", model="Voron", ip_address="192.0.2.5", moonraker_port=None, moonraker_api_key=None
)


@pytest.fixture
def web(monkeypatch):
    """Answers by path. What isn't in it is a 404; an exception is raised."""
    pages: dict[str, object] = {}
    real = httpx.AsyncClient

    def handler(req: httpx.Request):
        page = pages.get(req.url.path, httpx.Response(404))
        if isinstance(page, Exception):
            raise page
        return page if isinstance(page, httpx.Response) else httpx.Response(200, json=page)

    monkeypatch.setattr(github_releases, "_kept", {})
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**{**kw, "transport": httpx.MockTransport(handler)}))
    return pages


# ---------------------------------------------------------------- Bambu Lab


@pytest.mark.parametrize("model", sorted({*PRINTER_MODEL_ID_MAP, *PRINTER_MODEL_ID_MAP.values()}))
def test_every_bambu_model_has_a_release_history(model):
    assert FirmwareCheckService()._resolve_api_key(model) in API_KEY_TO_WIKI_PATH


async def _bambu(history, downloads, installed="01.01.00.00", model="N11"):
    service = FirmwareCheckService()
    with (
        patch.object(service, "_fetch_all_versions_from_wiki", AsyncMock(return_value=history)),
        patch.object(service, "_fetch_all_versions_from_download_page", AsyncMock(return_value=downloads)),
    ):
        return await service.check_for_update(model, installed)


async def test_a_p3c_hears_of_its_update():
    page = '<h2 id="h-0101010120261228">01.01.01.01（20261228）</h2><h2 id="h-01010000-20261124">01.01.00.00</h2>'
    service = FirmwareCheckService()
    asked = AsyncMock(return_value=SimpleNamespace(status_code=200, text=page))
    with (
        patch.object(service._client, "get", asked),
        patch.object(service, "_fetch_all_versions_from_download_page", AsyncMock(return_value=[])),
    ):
        found = await service.check_for_update("N11", "01.01.00.00")
        same = await service.check_for_update("P3C", "01.01.01.01")
    assert asked.await_args.args[0].endswith("/en/p3c/manual/firmware-release-history")
    assert (found["status"], found["latest_version"]) == ("update_available", "01.01.01.01")
    assert (same["status"], same["reason"]) == ("up_to_date", None)


@pytest.mark.parametrize(
    ("history", "downloads", "installed", "model", "status"),
    [
        ([("01.01.00.00", None)], [], "01.01.00.00", "N11", "up_to_date"),
        ([("01.01.00.00", None)], [], "01.02.00.00", "N11", "up_to_date"),
        ([], [], "01.01.00.00", "N11", "failed"),
        # The download page can be behind, so it can tell of an update and not of there being none.
        ([], [FirmwareVersion("01.01.00.00", "u")], "01.01.00.00", "N11", "failed"),
        ([], [FirmwareVersion("01.02.00.00", "u")], "01.01.00.00", "N11", "update_available"),
        ([("01.01.00.00", None)], [], "", "N11", "failed"),
        ([("01.01.00.00", None)], [], "a test build", "N11", "failed"),
        ([("01.01.00.00", None)], [], "01.01.00.00", "Some new printer", "no_source"),
    ],
)
async def test_bambu(history, downloads, installed, model, status):
    found = await _bambu(history, downloads, installed, model)
    assert found["status"] == status
    assert found["update_available"] is (status == "update_available")
    assert bool(found["reason"]) is (status in ("failed", "no_source"))


# ---------------------------------------------------------------- Klipper

STATUS = "/machine/update/status"


def _parts(**parts):
    return {"result": {"version_info": parts}}


@pytest.mark.parametrize(
    ("page", "status"),
    [
        (_parts(klipper={"version": "v1-2", "remote_version": "v1-2"}, system={"package_count": 0}), "up_to_date"),
        (_parts(klipper={"version": "v1-2", "remote_version": "v1-9"}), "update_available"),
        (_parts(klipper={"version": "v1", "remote_version": "v1"}, system={"package_count": 3}), "update_available"),
        (_parts(klipper={"version": "?", "remote_version": "?"}), "failed"),
        (_parts(), "failed"),
        ({"result": None}, "failed"),
        ([], "failed"),
        (httpx.Response(200, text="<html>"), "failed"),
        (httpx.Response(500), "failed"),
        (httpx.Response(401), "failed"),
        (httpx.Response(404), "no_source"),
        (httpx.ConnectError("off"), "failed"),
        (httpx.ReadTimeout("slow"), "failed"),
    ],
)
async def test_moonrakers_update_manager(web, page, status):
    web[STATUS] = page
    found = await klipper_firmware.check(PRINTER, "v0.12.0-1")
    assert found["status"] == status
    assert found["update_available"] is (status == "update_available")
    assert bool(found["reason"]) is (status in ("failed", "no_source"))


async def test_a_u1_on_snapmakers_own_firmware_has_no_source(web):
    printer = SimpleNamespace(**{**vars(PRINTER), "model": "Snapmaker U1"})
    found = await klipper_firmware.check(printer, "1.3.0")
    assert found["status"] == "no_source" and "Snapmaker" in found["reason"]


RELEASES = f"/repos/{klipper_firmware.PAXX}/releases"
PAXX = [
    {"tag_name": "rolling", "name": "Rolling: v2.2.0-paxx12-develop-cf0fc0d", "prerelease": True, "html_url": "r"},
    {"tag_name": "v2.0.0-paxx12-24", "prerelease": False, "html_url": "24"},
    {"tag_name": "v2.1.2-paxx12-25", "prerelease": False, "html_url": "25"},
    {"tag_name": "v3.0.0-paxx12-26", "prerelease": True, "html_url": "26"},
]


@pytest.mark.parametrize(
    ("installed", "way", "status", "latest"),
    [
        ("2.2.0-paxx12-develop-7a94b56", "ahead", "newer_develop_build", "2.2.0-paxx12-develop-cf0fc0d"),
        ("2.2.0-paxx12-develop-cf0fc0d", None, "up_to_date", "2.2.0-paxx12-develop-cf0fc0d"),
        ("2.2.0-paxx12-develop-1234567", "behind", "up_to_date", "2.2.0-paxx12-develop-cf0fc0d"),
        ("2.2.0-paxx12-develop-1234567", "diverged", "failed", "2.2.0-paxx12-develop-cf0fc0d"),
        ("2.2.0-paxx12-develop-1234567", None, "failed", "2.2.0-paxx12-develop-cf0fc0d"),
        ("2.0.0-paxx12-24", None, "update_available", "2.1.2-paxx12-25"),
        ("v2.1.2-paxx12-25", None, "up_to_date", "2.1.2-paxx12-25"),
        ("2.2.0-paxx12-mine", None, "failed", None),
    ],
)
async def test_paxx12s_firmware(web, installed, way, status, latest):
    web[RELEASES] = PAXX
    if way:
        have = installed.rsplit("-", 1)[1]
        web[f"/repos/{klipper_firmware.PAXX}/compare/{have}...cf0fc0d"] = {"status": way}
    found = await klipper_firmware.check(PRINTER, installed)
    assert (found["status"], found["latest_version"]) == (status, latest)
    # A build of every change isn't counted as an update.
    assert found["update_available"] is (status == "update_available")


@pytest.mark.parametrize(
    "page", [httpx.Response(403), httpx.Response(404), {"message": "no"}, [], httpx.ConnectError("x")]
)
@pytest.mark.parametrize("installed", ["2.1.2-paxx12-25", "2.2.0-paxx12-develop-cf0fc0d"])
async def test_paxx12s_list_unread(web, page, installed):
    web[RELEASES] = page
    assert (await klipper_firmware.check(PRINTER, installed))["status"] == "failed"


# ---------------------------------------------------------------- Prusa's older boards


@pytest.mark.parametrize(
    ("model", "installed", "status", "file"),
    [
        ("Prusa MK3S", "3.14.0", "update_available", "MK3S_MK3S+_FW_3.14.1_MULTILANG.hex"),
        ("MK3S+", "3.14.1-8237", "up_to_date", "MK3S_MK3S+_FW_3.14.1_MULTILANG.hex"),
        ("Prusa MK3", "3.14.1-RC1", "update_available", "MK3_FW_3.14.1_MULTILANG.hex"),
        ("Prusa MK3S", None, "failed", "MK3S_MK3S+_FW_3.14.1_MULTILANG.hex"),
        ("Prusa MK2.5", "3.14.0", "no_source", None),
    ],
)
async def test_an_mk3(web, model, installed, status, file):
    names = [
        "E3D_REVO_FW_MK3_MK3S_MK3S+_FW_3.14.1.zip",
        "MK3S_MK3S+_FW_3.14.1_MULTILANG.hex",
        "MK3_FW_3.14.1_MULTILANG.hex",
        "MMU2S_MMU3_FW3.0.3+896.hex",
    ]
    web[f"/repos/{prusa_firmware.MK3}/releases"] = [
        {"tag_name": "v3.14.1", "assets": [{"name": n, "browser_download_url": n} for n in names]}
    ]
    web[f"/repos/{prusa_firmware.BUDDY}/releases"] = []
    found = await prusa_firmware.check(model, installed)
    assert (found["status"], found["download_url"]) == (status, file)


async def test_prusas_list_unread(web):
    web[f"/repos/{prusa_firmware.BUDDY}/releases"] = httpx.Response(403)
    assert (await prusa_firmware.check("MK4S", "9.0.0"))["status"] == "failed"


# ---------------------------------------------------------------- OctoPrint


@pytest.mark.parametrize(
    ("page", "status", "latest"),
    [
        ({"information": {"octoprint": {"displayName": "OctoPrint", "updateAvailable": False}}}, "up_to_date", None),
        (
            {
                "information": {
                    "octoprint": {
                        "displayName": "OctoPrint",
                        "updateAvailable": True,
                        "information": {"remote": {"value": "1.12.0"}},
                    }
                }
            },
            "update_available",
            "OctoPrint → 1.12.0",
        ),
        ({"information": {"octoprint": {"updateAvailable": False, "error": "network"}}}, "failed", None),
        ({"information": {}}, "failed", None),
        (httpx.Response(403), "failed", None),
        (httpx.Response(404), "failed", None),
        (httpx.ConnectError("off"), "failed", None),
    ],
)
async def test_octoprints_own_updater(web, page, status, latest):
    web["/plugin/softwareupdate/check"] = page
    client = OctoPrintClient("192.0.2.7", api_key="k", serial_number="S")
    found = await octoprint_updates.check(client)
    assert (found["status"], found["latest_version"]) == (status, latest)
    assert found["reason"]


async def test_octoprint_that_is_not_connected():
    assert (await octoprint_updates.check(None))["status"] == "failed"


# ---------------------------------------------------------------- Duet

RRF = "/repos/Duet3D/RepRapFirmware/releases"


def _rrf(tag, *files, test=False):
    return {"tag_name": tag, "prerelease": test, "html_url": f"https://x/{tag}", "assets": [{"name": f} for f in files]}


DUET_LIST = [
    _rrf("3.7.1", "Duet3Firmware_MB6HC.bin"),
    _rrf("3.8.0-beta.1", "Duet3Firmware_MB6HC.bin", "Duet2CombinedFirmware.bin", test=True),
    _rrf("3.6.4", "Duet3Firmware_MB6HC.bin", "Duet2CombinedFirmware.bin"),
    _rrf("3.6.3", "Duet3Firmware_MB6HC.bin", "Duet2CombinedFirmware.bin"),
]


def _client(version, **more):
    return SimpleNamespace(state=SimpleNamespace(firmware_version=version), **more)


@pytest.mark.parametrize(
    ("installed", "file", "status", "latest"),
    [
        ("3.7.0", "Duet3Firmware_MB6HC.bin", "update_available", "3.7.1"),
        ("3.7.1", "Duet3Firmware_MB6HC.bin", "up_to_date", "3.7.1"),
        ("3.7.1-rc.1", "Duet3Firmware_MB6HC.bin", "update_available", "3.7.1"),
        ("3.8.0-beta.1+1", "Duet3Firmware_MB6HC.bin", "up_to_date", "3.7.1"),
        ("3.6.3", "Duet2CombinedFirmware.bin", "update_available", "3.6.4"),  # 3.7 has no file for a Duet 2
        ("3.6.4", "Duet2CombinedFirmware.bin", "up_to_date", "3.6.4"),
        ("3.6.4", "Someone_Elses_Board.bin", "no_source", None),
        (None, None, "failed", None),
    ],
)
async def test_a_duet_board_gets_the_newest_release_that_has_its_file(web, installed, file, status, latest):
    web[RRF] = DUET_LIST
    told = await brand_firmware.duet(_client(installed, firmware_file=file))
    assert (told["status"], told["latest_version"]) == (status, latest)


async def test_a_duet_without_the_list_is_not_up_to_date(web):
    told = await brand_firmware.duet(_client("3.7.1", firmware_file="Duet3Firmware_MB6HC.bin"))
    assert told["status"] == "failed"


# ---------------------------------------------------------------- Elegoo


@pytest.mark.parametrize(
    ("installed", "newest", "status"),
    [("V1.4.5", "01.05.02", "update_available"), ("01.05.02", "01.05.02", "up_to_date"), ("V1.5.3", None, "no_source")],
)
async def test_elegoo(web, installed, newest, status):
    web["/mainboardVersionUpdate/getInfo.do7"] = {"success": True, "data": {"update": bool(newest), "version": newest}}
    told = await brand_firmware.elegoo(_client(installed, machine_name="ELEGOO Saturn 4 Ultra"))
    assert (told["status"], told["latest_version"]) == (status, newest)


async def test_elegoos_list_that_does_not_answer(web):
    told = await brand_firmware.elegoo(_client("V1.4.5", machine_name="ELEGOO Saturn 4 Ultra"))
    assert told["status"] == "failed"
    assert (await brand_firmware.elegoo(None))["status"] == "failed"


# ---------------------------------------------------------------- FlashForge

M5 = """<h1 id="a"><a href="#a">\u00b6</a> Adventurer5M Series-5.2.1-2.2.3-20261216</h1><p>Needs version 9.9.9 of the app</p>
<h1><strong>Adventurer 5M&nbsp;</strong>Series<strong> -&nbsp;2.7.9-2.2.3-20241228</strong></h1>"""
C5 = """<p><strong>Creator5-2.0.2-1.3.3-20261207</strong></p><h1>Creator5Pro Update log</h1>
<p><strong>Creator5Pro-2.0.3-1.3.3-20261207</strong> only when upgrading from version 2.0.4</p>"""


@pytest.mark.parametrize(
    ("machine", "installed", "status", "latest"),
    [
        ("Flashforge Adventurer 5M Pro", "2.7.9", "update_available", "5.2.1"),
        ("Flashforge Adventurer 5M", "5.2.1", "up_to_date", "5.2.1"),
        ("Creator 5", "2.0.2", "up_to_date", "2.0.2"),
        ("FlashForge Creator 5 Pro", "2.0.2", "update_available", "2.0.3"),
        ("FlashForge Adventurer III", "1.3.7", "no_source", None),
        ("FlashForge AD5X", "3.1.0", "failed", None),  # its page can't be read
        ("Flashforge Adventurer 5M", None, "failed", "5.2.1"),
    ],
)
async def test_flashforge(web, machine, installed, status, latest):
    web["/en/adventurer-series/manual/firmware-release-history"] = httpx.Response(200, text=M5)
    web["/en/creator-series/creator-5-series/manual/firmware-release-history"] = httpx.Response(200, text=C5)
    told = await brand_firmware.flashforge(_client(installed, machine_type=machine), None)
    assert (told["status"], told["latest_version"]) == (status, latest)
