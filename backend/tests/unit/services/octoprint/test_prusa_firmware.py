"""The firmware check of Prusa printers (OPHQ-109). Prusa's list and the printer are stand-ins."""

from __future__ import annotations

import httpx
import pytest

from backend.app.services import github_releases, prusa_firmware
from backend.app.services.octoprint.octoprint_client import PrusaLinkClient


def _release(tag: str, *names: str, **more) -> dict:
    page = f"https://example.com/{tag}"
    number = tag.lstrip("v").replace("-", "_")
    files = [{"name": f"{n}_firmware_{number}.bbf", "browser_download_url": f"{page}/{n}"} for n in names]
    return {"tag_name": tag, "html_url": page, "assets": files, **more}


LIST = [
    _release("v9.2.1-alpha", "MK4_MK4S_MK3.9_MK3.9S", prerelease=True),
    _release("v8.0.3", "MK4_MK4S_MK3.9_MK3.9S", "MK3.5_MK3.5S"),
    _release("v9.1.0", "COREONE_COREONE+GEN2_INDX"),
    _release(
        "v9.0.0",
        "COREONE_COREONE+GEN2",
        "COREONEL_COREONEL+",
        "MK4_MK4S_MK3.9_MK3.9S",
        "XL_XL+",
        "MINI_english-czech",
        "MINI_english-german",
    ),
]


@pytest.fixture(autouse=True)
def _list(monkeypatch):
    asked: list[str] = []
    real = httpx.AsyncClient

    def handler(req: httpx.Request):
        asked.append(str(req.url))
        return httpx.Response(200, json=LIST)

    monkeypatch.setattr(github_releases, "_kept", {})
    monkeypatch.setattr(
        github_releases.httpx, "AsyncClient", lambda **kw: real(**{"transport": httpx.MockTransport(handler), **kw})
    )
    return asked


@pytest.mark.parametrize(
    ("model", "version", "link"),
    [
        ("Prusa MK4S", "9.0.0", "https://example.com/v9.0.0/MK4_MK4S_MK3.9_MK3.9S"),
        ("Prusa MK4S HF", "9.0.0", "https://example.com/v9.0.0/MK4_MK4S_MK3.9_MK3.9S"),
        ("MK3.5", "8.0.3", "https://example.com/v8.0.3/MK3.5_MK3.5S"),
        ("Prusa CORE One", "9.0.0", "https://example.com/v9.0.0/COREONE_COREONE+GEN2"),
        ("Prusa CORE One INDX", "9.1.0", "https://example.com/v9.1.0/COREONE_COREONE+GEN2_INDX"),
        ("Prusa CORE One L", "9.0.0", "https://example.com/v9.0.0/COREONEL_COREONEL+"),
        ("Prusa XL 5T", "9.0.0", "https://example.com/v9.0.0/XL_XL+"),
        # Two languages: the page, not a file picked by chance.
        ("Prusa MINI IS", "9.0.0", "https://example.com/v9.0.0"),
        ("Prusa MK2.5", None, None),
        (None, None, None),
    ],
)
async def test_the_file_for_the_model(model, version, link):
    found = await prusa_firmware.check(model, "8.0.0+1234")
    assert (found["latest_version"], found["download_url"]) == (version, link)
    assert found["update_available"] is (version is not None)


@pytest.mark.parametrize(
    ("installed", "update"),
    [
        ("9.0.0+1", False),
        ("9.2.1-alpha+7", False),
        ("9.0.0-beta+3", True),
        ("8.0.3", True),
        (None, False),
        ("?", False),
    ],
)
async def test_newer_or_not(installed, update):
    assert (await prusa_firmware.check("MK4S", installed))["update_available"] is update


async def test_asked_once_and_quiet_without_internet(_list, monkeypatch):
    await prusa_firmware.check("MK4S", "9.0.0")
    await prusa_firmware.check("XL", "9.0.0")
    assert len(_list) == 1

    def away(**_):
        raise httpx.ConnectError("no internet")

    monkeypatch.setattr(github_releases, "_kept", {})
    monkeypatch.setattr(github_releases.httpx, "AsyncClient", away)
    assert (await prusa_firmware.check("MK4S", "9.0.0"))["latest_version"] is None


async def test_the_printer_says_its_version():
    def handler(req: httpx.Request):
        if req.url.path == "/api/version":
            return httpx.Response(200, json={"api": "2.0.0", "text": "PrusaLink", "firmware": "9.0.0+14500"})
        return httpx.Response(200, json={"printer": {"state": "IDLE"}})

    printer = PrusaLinkClient("192.0.2.7", api_key="k", serial_number="S")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await printer._poll_once(client)
    assert printer.state.firmware_version == "9.0.0"
