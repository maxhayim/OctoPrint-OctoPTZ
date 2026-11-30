import json
import subprocess
import sys

import pytest

from octoprint_octoptz.tracking.calibration import (ARCH_BEDSLINGER, PrinterCameraModel,
                                                    gain_from_shift)
from octoprint_octoptz.tracking.engine import box_to_observation
from octoprint_octoptz.tracking.smoothing import Observation, PTZController, TrackingSettings
from octoprint_octoptz.tracking.telemetry import PrinterTelemetry
from octoprint_octoptz.workers.vision import FRAME_HEADER, MessageReader, encode_message

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from octoprint_octoptz.tracking import detection as D  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


# -- synthetic print footage ----------------------------------------------------------

W, H = 320, 240


def bed(seed=1):
    rng = np.random.default_rng(seed)
    img = np.full((H, W), 90, np.uint8)
    img[150:, :] = 60  # bed surface
    img = cv2.add(img, rng.integers(0, 6, (H, W), dtype=np.uint8))
    return img


def scene(step, print_box=(140, 120, 40, 30), head_path=True, shift=(0, 0)):
    img = bed()
    x, y, w, h = print_box
    grow = min(h, 4 + step // 2)  # print grows upwards over time
    cv2.rectangle(img, (x, y + h - grow), (x + w, y + h), 200, -1)
    if head_path:
        hx = 60 + (step * 23) % 200  # head zig-zags fast across the bed
        hy = y + h - grow - 22
        cv2.rectangle(img, (hx, hy), (hx + 18, hy + 20), 20, -1)
    if shift != (0, 0):
        m = np.float32([[1, 0, shift[0]], [0, 1, shift[1]]])
        img = cv2.warpAffine(img, m, (W, H), borderMode=cv2.BORDER_REPLICATE)
    return img


def center(box):
    x, y, w, h = box
    return x + w / 2, y + h / 2


def test_printhead_detector_finds_moving_head():
    det = D.PrintheadDetector()
    res = None
    for step in range(10):
        res = det.update(scene(step), camera_moved=False)
    assert res and res["confidence"] > 0.4
    cx, _ = center(res["box"])
    expected = (60 + (9 * 23) % 200 + 9) / W
    assert abs(cx - expected) < 0.12


def test_print_detector_finds_print_not_head():
    det = D.PrintObjectDetector(persistence=4)
    det.update(bed(), camera_moved=False)  # reference: empty bed
    res = None
    for step in range(2, 40):
        res = det.update(scene(step), camera_moved=False)
    assert res and res["confidence"] > 0.45
    cx, cy = center(res["box"])
    assert abs(cx - 160 / W) < 0.05
    assert abs(cy - 135 / H) < 0.08
    assert res["box"][2] < 0.3  # the head's sweep is not part of the print


def test_print_detector_survives_small_camera_move():
    det = D.PrintObjectDetector(persistence=4)
    det.update(bed(), camera_moved=False)
    for step in range(2, 30):
        det.update(scene(step), camera_moved=False)
    # camera pans: the picture shifts 20 px left
    for step in range(30, 45):
        res = det.update(scene(step, shift=(-20, 0)), camera_moved=(step < 32))
    cx, _ = center(res["box"])
    assert abs(cx - 140 / W) < 0.06


def test_global_shift_direction():
    a = scene(5, head_path=False)
    b = scene(5, head_path=False, shift=(12, -7))
    dx, dy, resp = D.global_shift(a, b)
    assert dx == pytest.approx(12, abs=1.0) and dy == pytest.approx(-7, abs=1.0)


def test_template_tracker_follows_and_reacquires():
    rng = np.random.default_rng(3)
    patch = rng.integers(0, 255, (30, 30), dtype=np.uint8)
    patch = cv2.GaussianBlur(patch, (3, 3), 0)

    def frame(px, py, show=True):
        img = bed()
        if show:
            img[py:py + 30, px:px + 30] = patch
        return img

    t = D.TemplateTracker((100 / W, 100 / H, 30 / W, 30 / H))
    t.update(frame(100, 100), False)
    for i in range(1, 8):
        res = t.update(frame(100 + i * 4, 100 + i * 2), False)
    assert res["confidence"] > 0.8
    assert center(res["box"])[0] == pytest.approx((128 + 15) / W, abs=0.02)
    # occluded → lost
    for _ in range(3):
        res = t.update(frame(0, 0, show=False), False)
    assert res["lost_frames"] >= 1
    # reappears far away → reacquired by full-frame search
    res = t.update(frame(250, 30), False)
    assert res["lost_frames"] == 0
    assert center(res["box"])[0] == pytest.approx(265 / W, abs=0.02)


# -- controller ------------------------------------------------------------------------

STEP_CAPS = {"relative": True, "absolute": True, "position_feedback": True, "has_zoom": False}
CONT_CAPS = {"continuous": True, "has_zoom": False}


def test_dead_zone_and_confidence_gate():
    clock = Clock()
    c = PTZController(TrackingSettings(smoothing=0), STEP_CAPS, clock)
    assert c.update(Observation(0.05, 0.0, 0.3, 0.9)) is None
    assert c.state == "framed"
    assert c.update(Observation(0.8, 0.0, 0.3, 0.1)) is None  # low confidence: no move
    clock.t = 10
    assert c.update(None) is None and c.state == "lost"


def test_closed_loop_converges_without_oscillation():
    """Camera with lag: target at a fixed world angle, image offset depends
    on where the head points. The controller must centre it in a few calm
    steps and never reverse direction more than once."""
    clock = Clock()
    s = TrackingSettings(smoothing=0.3, cooldown=0.5, max_move_hz=2, dead_zone=0.08)
    c = PTZController(s, STEP_CAPS, clock)
    target_world = 0.4      # normalised pan where the target is
    pan = -0.2
    gain = s.pan_gain       # true image gain equals the calibrated one
    commands = []
    for i in range(200):
        clock.t = i * 0.1
        image_x = (target_world - pan) / gain
        cmd = c.update(Observation(max(-1, min(1, image_x)), 0.0, 0.3, 0.9))
        if cmd and cmd["op"] == "relative":
            commands.append(cmd["pan"])
            pan += cmd["pan"]
    assert abs(target_world - pan) / gain < s.dead_zone * 1.5
    reversals = sum(1 for a, b in zip(commands, commands[1:]) if a * b < 0)
    assert reversals <= 1
    assert len(commands) <= 12  # no motor chatter


def test_continuous_controller_hysteresis_and_stop():
    clock = Clock()
    c = PTZController(TrackingSettings(smoothing=0, dead_zone=0.2), CONT_CAPS, clock)
    cmd = c.update(Observation(0.6, 0.0, 0.3, 0.9))
    assert cmd["op"] == "continuous" and cmd["pan"] > 0
    clock.t = 1
    # inside start threshold but outside hold threshold: keep moving
    assert c.update(Observation(0.15, 0.0, 0.3, 0.9))["op"] == "continuous"
    clock.t = 2
    assert c.update(Observation(0.05, 0.0, 0.3, 0.9)) == {"op": "stop"}


def test_box_to_observation():
    obs = box_to_observation({"box": (0.5, 0.0, 0.5, 0.5), "confidence": 0.7})
    assert obs.x == pytest.approx(0.5) and obs.y == pytest.approx(0.5)


# -- calibration & telemetry -------------------------------------------------------------

def test_printer_camera_model_fit():
    m = PrinterCameraModel()
    for x, y, z in [(0, 0, 0), (200, 0, 0), (0, 200, 0), (0, 0, 100), (100, 100, 50)]:
        m.add_point(x, y, z, pan=-0.5 + x / 400 + y / 1000, tilt=-0.3 + z / 200)
    assert m.fit() < 1e-6
    pan, tilt = m.predict(100, 50, 20)
    assert pan == pytest.approx(-0.5 + 0.25 + 0.05) and tilt == pytest.approx(-0.2)
    again = PrinterCameraModel.from_dict(m.to_dict())
    assert again.predict(100, 50, 20) == pytest.approx((pan, tilt))


def test_bedslinger_model_ignores_y():
    m = PrinterCameraModel(ARCH_BEDSLINGER)
    for x, z in [(0, 0), (200, 0), (0, 100)]:
        m.add_point(x, 123.0, z, pan=x / 400, tilt=z / 200)
    m.fit()
    assert m.predict(100, 0, 50) == pytest.approx(m.predict(100, 220, 50))


def test_degenerate_points_rejected():
    m = PrinterCameraModel()
    for _ in range(5):
        m.add_point(10, 10, 10, 0.1, 0.1)
    with pytest.raises(ValueError):
        m.fit()


def test_gain_from_shift():
    gain, inverted = gain_from_shift(0.05, -0.2)
    assert gain == pytest.approx(0.25) and not inverted
    assert gain_from_shift(0.05, 0.2)[1] is True


def test_telemetry_tracks_extrusion_box_and_layers():
    t = PrinterTelemetry()
    for line in ["G28", "G90", "M83", "G1 Z0.2 F3000", "G1 X10 Y10", "G1 X50 Y10 E2.0",
                 "G1 X50 Y40 E1.5 ; perimeter", "G1 Z0.4", "G1 X10 Y40 E1", "G1 X100 Y100",
                 "G91", "G1 Z5", "G90"]:
        t.on_gcode_sent(line)
    snap = t.snapshot()
    assert snap["print_box"] == {"min": [10, 10, 0.2], "max": [50, 40, 0.4]}
    assert snap["layers"] == 2 and snap["layer_z"] == pytest.approx(0.4)
    assert snap["sent_position"]["z"] == pytest.approx(5.4)  # travel moves don't count


def test_telemetry_g92_and_absolute_e():
    t = PrinterTelemetry()
    t.on_gcode_sent("M82")
    t.on_gcode_sent("G1 X0 Y0 Z1 E5")
    t.on_gcode_sent("G1 X10 E4")  # retraction: not extruding
    assert t.snapshot()["print_box"] is None
    t.on_gcode_sent("G92 E0")
    t.on_gcode_sent("G1 X20 E1")
    assert t.snapshot()["print_box"]["max"][0] == 20


# -- vision worker process ---------------------------------------------------------------

def test_vision_worker_process_roundtrip():
    proc = subprocess.Popen([sys.executable, "-m", "octoprint_octoptz.workers.vision"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    got = []
    reader = MessageReader(lambda k, p: got.append((k, p)))
    try:
        proc.stdin.write(encode_message(b"C", json.dumps({"mode": "follow_printhead",
                                                          "reduce": 1}).encode()))
        for step in range(6):
            ok, jpg = cv2.imencode(".jpg", scene(step))
            proc.stdin.write(encode_message(b"F", FRAME_HEADER.pack(float(step), 0) + jpg.tobytes()))
        proc.stdin.write(encode_message(b"Q", b""))
        proc.stdin.close()
        reader.feed(proc.stdout.read())
        proc.wait(20)
    finally:
        proc.kill()
    msgs = [json.loads(p) for k, p in got if k == b"R"]
    assert msgs[0] == {"configured": "follow_printhead"}
    frames = msgs[1:]
    assert len(frames) == 6 and frames[-1]["size"] == [W, H]
    assert frames[-1]["detection"]["kind"] == "printhead"
