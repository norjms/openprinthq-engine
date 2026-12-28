"""A camera address with a plain password in it works like an encoded one. All logins here are made up."""

from urllib.parse import unquote, urlsplit

import pytest

from backend.app.schemas.printer import PrinterUpdate
from backend.app.services.external_camera import _sanitize_camera_url
from backend.app.utils.camera_url import proper_camera_url

HARD = [
    "p@ss",
    "a#b",
    "a/b",
    "a?b",
    "a:b",
    "100%",
    "wow!",
    "two words",
    "a@b/c#d?e:f%g h!",
    "12/34",
    "a\\b",
    "x/@y",
    "@/",
    "pässwörd",
]


@pytest.mark.parametrize("password", HARD)
def test_a_plain_password_is_read_whole(password):
    url = proper_camera_url(f"rtsps://cam:{password}@192.0.2.13:322/stream0")
    parts = urlsplit(url)
    assert (parts.username, unquote(parts.password), parts.hostname, parts.port, parts.path) == (
        "cam",
        password,
        "192.0.2.13",
        322,
        "/stream0",
    )
    assert proper_camera_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "rtsp://user:pw@192.0.2.50:554/stream1",
        "rtsps://cam:p%40ss%23%2F%25@192.0.2.13:322/stream0",
        "http://cam:p%E9ss@192.0.2.51/mjpeg",
        "http://192.0.2.51/mjpeg",
        "http://192.0.2.9:8080/stream?to=me@example.com",
        "http://streamer:1984/api/stream.mjpeg?src=rtsp://u:p@192.0.2.5/s",
        "http://viewer:[REDACTED]@192.0.2.51/mjpeg",
        "/dev/video0",
        "",
        None,
        # Two ways to read it: left alone rather than guessed at.
        "rtsp://cam:se@cret/x@mycam/s",
        "rtsp://cam:12/cret@mycam/s",
    ],
)
def test_everything_else_stays_as_it_is(url):
    assert proper_camera_url(url) == url


def test_it_is_stored_encoded():
    saved = PrinterUpdate(
        external_camera_url="rtsp://cam:a@b/c#d@192.0.2.13/s",
        external_camera_snapshot_url="http://cam:a#b@192.0.2.13/snap",
    )
    assert saved.external_camera_url == "rtsp://cam:a%40b%2Fc%23d@192.0.2.13/s"
    assert saved.external_camera_snapshot_url == "http://cam:a%23b@192.0.2.13/snap"


def test_one_stored_before_or_only_tested_works_too():
    assert _sanitize_camera_url("rtsp://cam:a/b@192.0.2.13/s", ("rtsp", "rtsps")) == "rtsp://cam:a%2Fb@192.0.2.13/s"
