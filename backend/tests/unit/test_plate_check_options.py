"""Plate check: not-ready pictures, zones that don't count, both cameras, and what an eject makes of it."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.app.services import bed_ejection, plate_detection
from backend.app.services.plate_detection import SECOND, PlateDetectionResult, PlateDetector, check_settings

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")


def _jpeg(*boxes, base=60):
    """A gray plate with white boxes (x, y, w, h as fractions)."""
    img = np.full((400, 600, 3), base, np.uint8)
    for x, y, w, h in boxes:
        img[int(400 * y) : int(400 * (y + h)), int(600 * x) : int(600 * (x + w))] = 255
    return cv2.imencode(".jpg", img)[1].tobytes()


@pytest.fixture(autouse=True)
def _folder(tmp_path, monkeypatch):
    monkeypatch.setattr(plate_detection, "_get_calibration_dir", lambda: tmp_path)


WHOLE = (0.0, 0.0, 1.0, 1.0)
PART = (0.4, 0.4, 0.3, 0.3)
LINE = (0.1, 0.9, 0.12, 0.02)


def _printer(**kw):
    base = {
        "id": 1,
        "name": "P",
        "ip_address": "192.0.2.1",
        "access_code": "x",
        "model": "X1C",
        "external_camera_enabled": True,
        "external_camera_url": "http://192.0.2.2/a",
        "external_camera_type": "mjpeg",
        "external_camera_snapshot_url": None,
        "plate_detection_roi_x": 0.0,
        "plate_detection_roi_y": 0.0,
        "plate_detection_roi_w": 1.0,
        "plate_detection_roi_h": 1.0,
        "plate_check_ignore": None,
        "plate_check_both_cameras": False,
    }
    return SimpleNamespace(**{**base, **kw})


def test_a_not_ready_picture_decides_what_the_difference_is_too_small_for():
    d = PlateDetector(roi=WHOLE)
    d.calibrate(_jpeg(), 1)
    assert d.analyze_frame(_jpeg(LINE), 1).is_empty
    d.calibrate(_jpeg(LINE), 1, not_ready=True)
    seen = d.analyze_frame(_jpeg(LINE), 1)
    assert not seen.is_empty and "not ready" in seen.message
    assert d.analyze_frame(_jpeg(), 1).is_empty


def test_a_not_ready_picture_alone_is_no_calibration():
    d = PlateDetector(roi=WHOLE)
    d.calibrate(_jpeg(PART), 1, not_ready=True)
    assert not d.has_calibration(1)
    assert d.analyze_frame(_jpeg(), 1).needs_calibration


def test_a_zone_that_does_not_count():
    PlateDetector(roi=WHOLE).calibrate(_jpeg(), 1)
    zone = dict(zip("xywh", PART, strict=True))
    assert not PlateDetector(roi=WHOLE).analyze_frame(_jpeg(PART), 1).is_empty
    assert PlateDetector(roi=WHOLE, zones=[zone]).analyze_frame(_jpeg(PART), 1).is_empty
    # A zone of the other camera is not one of this camera
    other = PlateDetector(roi=WHOLE, zones=[{**zone, "camera": SECOND}])
    assert not other.analyze_frame(_jpeg(PART), 1).is_empty


def test_each_kind_and_camera_keeps_its_own_five():
    main, inside = PlateDetector(roi=WHOLE), PlateDetector(roi=WHOLE, camera=SECOND)
    for i in range(7):
        assert main.calibrate(_jpeg(base=50 + i), 1, label=f"e{i}")[0]
        assert main.calibrate(_jpeg(PART), 1, label=f"n{i}", not_ready=True)[0]
        assert inside.calibrate(_jpeg(base=90), 1, label=f"b{i}")[0]
    refs = main.get_references(1)
    assert [r["label"] for r in refs if not r["camera"] and not r["not_ready"]] == [f"e{i}" for i in range(2, 7)]
    assert [r["label"] for r in refs if r["not_ready"]] == [f"n{i}" for i in range(2, 7)]
    assert [r["label"] for r in refs if r["camera"] == SECOND] == [f"b{i}" for i in range(2, 7)]
    assert [r["index"] for r in refs] == list(range(15))
    assert main.get_calibration_count(1) == 5


async def _both(monkeypatch, inside):
    monkeypatch.setattr(plate_detection, "capture_camera_frame", AsyncMock(), raising=False)
    monkeypatch.setattr(plate_detection, "_capture_built_in", AsyncMock(return_value=inside))
    monkeypatch.setattr(
        "backend.app.services.external_camera.capture_frame", AsyncMock(return_value=_jpeg()), raising=True
    )
    return await plate_detection.check_plate_empty(**check_settings(_printer(plate_check_both_cameras=True)))


async def test_both_cameras_must_see_an_empty_plate(monkeypatch):
    PlateDetector(roi=WHOLE).calibrate(_jpeg(), 1)
    first = await _both(monkeypatch, _jpeg(base=90))
    assert first.needs_calibration  # the camera inside has no picture of its own yet
    PlateDetector(camera=SECOND).calibrate(_jpeg(base=90), 1)
    assert (await _both(monkeypatch, _jpeg(base=90))).is_empty
    assert not (await _both(monkeypatch, _jpeg(PART, base=90))).is_empty
    assert (await _both(monkeypatch, None)).failure_reason == "no_camera_frame"


def test_the_second_camera_needs_an_external_first_one():
    assert not check_settings(_printer(external_camera_enabled=False, plate_check_both_cameras=True))["second_camera"]


@pytest.fixture
def _light(monkeypatch):
    held = []

    @asynccontextmanager
    async def light(printer, **kw):
        held.append(kw)
        yield

    monkeypatch.setattr("backend.app.services.camera_light.camera_light", light)
    return held


@pytest.mark.parametrize(
    ("result", "ok"),
    [
        ({"is_empty": True}, True),
        ({"is_empty": False}, False),
        ({"is_empty": True, "needs_calibration": True}, False),
        # No picture: "empty" there means "hold no print up", never "the bed was seen empty"
        ({"is_empty": True, "failure_reason": "no_camera_frame"}, False),
    ],
)
async def test_an_eject_needs_a_bed_that_was_seen_empty(monkeypatch, _light, result, ok):
    res = PlateDetectionResult(confidence=0.0, difference_percent=2.0, message="m", **result)
    monkeypatch.setattr(plate_detection, "check_plate_empty", AsyncMock(return_value=res))
    assert (await bed_ejection._verify_empty(_printer()))[0] is ok
    assert _light and _light[0]["any_mode"] is True
