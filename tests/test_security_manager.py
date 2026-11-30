import time

import pytest

from octoprint_octoptz import security as S
from octoprint_octoptz.camera.capabilities import CapabilityError
from octoprint_octoptz.camera.drivers.simulated import SimulatedDriver
from octoprint_octoptz.camera.manager import AUTO, Camera, CameraManager


def test_mask_and_restore_by_id():
    stored = [{"id": "a", "control": {"password": "pa"}}, {"id": "b", "control": {"password": "pb"}}]
    masked = S.mask_secrets(stored)
    assert masked[0]["control"]["password"] == S.MASK
    # user reorders cameras and adds a new one with a masked field
    incoming = [masked[1], masked[0], {"id": "c", "control": {"password": S.MASK}}]
    restored = S.restore_secrets(incoming, stored)
    assert restored[0]["control"]["password"] == "pb"
    assert restored[1]["control"]["password"] == "pa"
    assert "password" not in restored[2]["control"]


def test_strip_and_redact():
    data = {"video": {"url": "rtsp://u:p@h/x", "password": "zzz"}, "api_key": "k"}
    assert S.strip_secrets(data) == {"video": {"url": "rtsp://u:p@h/x"}}
    assert S.redact("rtsp://user:secret@10.0.0.5/live") == "rtsp://***@10.0.0.5/live"
    assert S.redact("GET /api.cgi?cmd=x&token=abc123") == "GET /api.cgi?cmd=x&token=***"
    assert S.redact("pw hunter2 here", ["hunter2"]) == "pw *** here"


@pytest.mark.parametrize("url,kind", [
    ("rtsp://192.168.1.20:554/stream1", "rtsp"),
    ("http://localhost:8080/?action=stream", "mjpeg"),
    ("srt://10.0.0.2:8890?streamid=read:cam", "srt"),
])
def test_valid_urls(url, kind):
    assert S.validate_media_url(url, kind) == url


@pytest.mark.parametrize("url,kind", [
    ("http://169.254.169.254/latest/meta-data", "jpeg"),
    ("file:///etc/passwd", "rtsp"),
    ("-i /etc/passwd", "rtsp"),
    ("rtsp://224.0.0.1/x", "rtsp"),
    ("http://cam/\nx", "mjpeg"),
    ("rtsp://cam/x", "mjpeg"),
])
def test_invalid_urls(url, kind):
    with pytest.raises(S.ValidationError):
        S.validate_media_url(url, kind)


def test_rate_limiter():
    t = [0.0]
    rl = S.RateLimiter(rate=2, burst=2, clock=lambda: t[0])
    assert rl.allow("u") and rl.allow("u") and not rl.allow("u")
    t[0] = 0.5
    assert rl.allow("u")


def _camera(policy="delay", seconds=10):
    events = []
    cfg = {"id": "sim", "tracking": {"resume_policy": policy, "override_seconds": seconds},
           "calibration": {"pan_min": -0.5, "pan_max": 0.5, "invert_tilt": True}}
    cam = Camera(cfg, SimulatedDriver("sim", {"max_speed": 100}), lambda k, d: events.append((k, d)),
                 __import__("logging").getLogger("t"))
    cam.start()
    cam.call("connect", source="event")
    return cam, events


def test_manual_command_starts_override_and_blocks_auto():
    cam, events = _camera()
    try:
        assert cam.automatic_allowed()
        cam.call("absolute", {"pan": 0.1, "tilt": 0.0})
        assert not cam.automatic_allowed()
        with pytest.raises(RuntimeError, match="manual override"):
            cam.call("absolute", {"pan": 0.2}, source="auto")
        cam.resume_automatic()
        cam.call("absolute", {"pan": 0.2, "tilt": 0.0}, source="auto")
    finally:
        cam.stop()


def test_soft_limits_and_inversion():
    cam, _ = _camera()
    try:
        cam.call("absolute", {"pan": 0.9, "tilt": 0.4})
        time.sleep(0.05)
        pos = cam.call("position")
        assert pos["pan"] == pytest.approx(0.5)  # clamped to pan_max
        assert pos["tilt"] == pytest.approx(0.4)  # inversion round-trips
        assert cam.driver.get_position().tilt == pytest.approx(-0.4)
    finally:
        cam.stop()


def test_software_presets_roundtrip():
    cam, _ = _camera()
    try:
        cam.call("absolute", {"pan": 0.3, "tilt": 0.2})
        time.sleep(0.05)
        preset = cam.call("save_preset", {"name": "Bed"})
        assert preset["pan"] == pytest.approx(0.3)
        cam.call("absolute", {"pan": -0.3, "tilt": 0.0})
        cam.call("goto_preset", {"preset": {"pan": 0.3, "tilt": 0.2, "zoom": 0.0}})
        time.sleep(0.05)
        assert cam.call("position")["pan"] == pytest.approx(0.3)
    finally:
        cam.stop()


def test_deadman_stops_continuous_move():
    cam, _ = _camera()
    try:
        cam.call("continuous", {"pan": 0.01, "deadman": 0.2})
        assert cam._moving_continuous
        time.sleep(0.6)
        assert not cam._moving_continuous
        assert cam.driver.command_log[-1] == ("stop",)
    finally:
        cam.stop()


def test_auto_commands_coalesce():
    cam, _ = _camera()
    try:
        cmds = [cam.submit("absolute", {"pan": i / 100}, "auto") for i in range(20)]
        for c in cmds:
            c.done.wait(2)
        superseded = [c for c in cmds if c.error and "superseded" in str(c.error)]
        assert superseded, "older automatic commands should be dropped"
        assert cmds[-1].error is None
    finally:
        cam.stop()


def test_unsupported_operation_returns_capability_error():
    mgr = CameraManager(lambda *a: None)
    mgr.load([{"id": "v", "control": {"driver": "none"}}])
    try:
        cam = mgr.get("v")
        cam.call("connect", source="event")
        with pytest.raises(CapabilityError):
            cam.call("continuous", {"pan": 1})
    finally:
        mgr.shutdown()
