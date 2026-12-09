"""An external MJPEG camera faster than the asked rate is passed at that rate."""

from backend.app.services.external_camera import _FramePacer


def _passed(source_fps: float, asked_fps: float, seconds: float = 10.0, jitter: float = 0.0) -> float:
    pacer = _FramePacer(1.0 / asked_fps)
    period = 1.0 / source_fps
    n = int(seconds * source_fps)
    passed = 0
    for i in range(n):
        # Alternate early and late arrivals around the camera's own period.
        t = i * period + (jitter if i % 2 else -jitter)
        passed += pacer.take(t)
    return passed / seconds


def test_an_18_fps_camera_asked_for_10_gives_10():
    assert 9.5 <= _passed(18, 10) <= 10.1
    assert 9.5 <= _passed(18, 10, jitter=0.01) <= 10.1


def test_an_18_fps_camera_asked_for_15_gives_nearly_15():
    assert 13.5 <= _passed(18, 15, jitter=0.01) <= 15.1


def test_a_slower_camera_passes_every_frame():
    assert _passed(5, 10) == 5.0


def test_no_burst_after_a_gap():
    pacer = _FramePacer(0.1)
    assert pacer.take(0.0)
    # The camera stalls for 2 s, then sends 18 fps again: no catch-up burst.
    times = [2.0 + i / 18 for i in range(18)]
    assert sum(pacer.take(t) for t in times) <= 11
