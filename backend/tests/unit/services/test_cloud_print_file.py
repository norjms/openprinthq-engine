"""The file of a print sent through Bambu's cloud, read from the address the printer was given."""

import io
import logging
import zipfile

import httpx
import pytest

from backend.app.services import cloud_print_file
from backend.app.services.cloud_print_file import cloud_print_filename, fetch_cloud_print_file, is_cloud_print_url

URL = "https://or-cloud-upload-prod.s3.us-west-2.amazonaws.com/users/1/filaments/abc?X-Amz-Signature=secret"


def _3mf() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Metadata/plate_1.gcode", "G1 X1")
    return out.getvalue()


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        (URL, True),
        ("https://public-cdn.bblmw.com/a.3mf", True),
        ("https://api.bambulab.com/x", True),
        (URL.replace("https", "http", 1), False),
        ("https://my-bucket.s3.us-west-2.amazonaws.com/a.3mf", False),
        ("https://or-cloud-upload-prod.s3.us-west-2.amazonaws.com.evil.example/a", False),
        ("https://bambulab.com.evil.example/a", False),
        ("https://user@api.bambulab.com/a", False),
        ("https://api.bambulab.com:8443/a", False),
        ("https://192.168.1.1/a", False),
        ("file:///userdata/model/history/a.gcode.3mf", False),
        ("https://[bad", False),
        (None, False),
    ],
)
def test_only_bambus_storage_is_asked(url, ok):
    assert is_cloud_print_url(url) is ok


def test_the_archive_is_named_after_the_print():
    assert cloud_print_filename("Coin jig", 8) == "Coin jig.gcode.3mf"
    assert cloud_print_filename("Coin jig.gcode.3mf", 8) == "Coin jig.gcode.3mf"
    assert cloud_print_filename("../../etc/pass\nwd", 8) == "_.._etc_pass_wd.gcode.3mf"
    assert cloud_print_filename(None, 8) == "cloud_print_8.gcode.3mf"


async def _fetch(target, handler, url=URL):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await fetch_cloud_print_file(url, target, client=client)


async def test_the_file_is_kept(tmp_path):
    target = tmp_path / "temp" / "a.gcode.3mf"
    assert await _fetch(target, lambda _: httpx.Response(200, content=_3mf()))
    assert zipfile.is_zipfile(target)
    assert [p.name for p in target.parent.iterdir()] == ["a.gcode.3mf"]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(403),
        httpx.Response(302, headers={"location": "https://192.168.1.1/"}),
        httpx.Response(200, content=b"<html>no</html>"),
        httpx.Response(200, content=b""),
    ],
)
async def test_anything_else_leaves_nothing_behind(tmp_path, answer):
    assert not await _fetch(tmp_path / "a.gcode.3mf", lambda _: answer)
    assert list(tmp_path.iterdir()) == []


async def test_too_large(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_print_file, "MAX_FILE_BYTES", 20)
    assert not await _fetch(tmp_path / "a.gcode.3mf", lambda _: httpx.Response(200, content=_3mf()))
    assert list(tmp_path.iterdir()) == []


async def test_the_signed_address_is_never_logged(tmp_path, caplog):
    def broken(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    # httpx's own request line is off in the engine (core.logging); what is looked at here is this module's.
    with caplog.at_level(logging.INFO, logger=cloud_print_file.logger.name):
        assert not await _fetch(tmp_path / "a", broken)
        assert not await _fetch(tmp_path / "a", lambda _: httpx.Response(403))
    said = "\n".join(r.getMessage() for r in caplog.records if r.name == cloud_print_file.logger.name)
    assert "ConnectError" in said and "secret" not in said


async def test_another_address_is_not_asked(tmp_path):
    def never(_):
        raise AssertionError("asked")

    assert not await _fetch(tmp_path / "a", never, url="https://192.168.1.1/a")
