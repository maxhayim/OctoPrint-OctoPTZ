"""USB UVC/V4L2 PTZ driver (Logitech PTZ Pro / Rally, OBSBOT Tiny/Meet,
Insta360 Link and any webcam whose uvcvideo driver exposes PTZ controls).

Uses ``v4l2-ctl`` from v4l-utils with argument lists (never a shell), so
no device path or value can inject commands. The uvcvideo driver exposes:

* pan_absolute / tilt_absolute (arc-seconds), zoom_absolute
* pan_relative / tilt_relative (one-shot steps)
* pan_speed / tilt_speed / zoom_continuous (continuous motion)

What a given camera exposes is read from ``--list-ctrls``; only those
capabilities are reported.
"""

import re
import shutil
import subprocess
from typing import Callable, Dict, List, Optional

from ..capabilities import ZOOM_NONE, ZOOM_UNSPECIFIED, Capabilities, Range
from .base import DriverError, Position, PTZDriver

CTRL_RE = re.compile(
    r"^\s*(?P<name>[a-z0-9_]+)\s+0x[0-9a-f]+\s+\((?P<type>\w+)\)\s*:\s*(?P<rest>.*)$")
KV_RE = re.compile(r"(\w+)=(-?\d+)")
DEVICE_PATH_RE = re.compile(r"^/dev/(video\d+|v4l/by-(id|path)/[A-Za-z0-9._:\-]+)$")


def parse_ctrls(output: str) -> Dict[str, Dict]:
    controls = {}
    for line in output.splitlines():
        m = CTRL_RE.match(line)
        if not m:
            continue
        values = {k: int(v) for k, v in KV_RE.findall(m.group("rest"))}
        values["type"] = m.group("type")
        flags = re.search(r"flags=([\w,\-]+)", m.group("rest"))
        values["flags"] = flags.group(1).split(",") if flags else []
        controls[m.group("name")] = values
    return controls


def list_devices(runner: Optional[Callable] = None) -> List[Dict]:
    """Enumerate V4L2 capture devices via ``v4l2-ctl --list-devices``."""
    run = runner or _run
    try:
        out = run(["v4l2-ctl", "--list-devices"])
    except DriverError:
        return []
    devices, name = [], None
    for line in out.splitlines():
        if line and not line.startswith(("\t", " ")):
            name = line.strip().rstrip(":")
        elif line.strip().startswith("/dev/video"):
            devices.append({"name": name, "device": line.strip(), "driver": "uvc"})
    return devices


def _run(args: List[str], timeout: float = 3.0) -> str:
    if shutil.which(args[0]) is None:
        raise DriverError(f"{args[0]} not found; install v4l-utils")
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DriverError(f"{args[0]} timed out") from exc
    if res.returncode != 0:
        raise DriverError(f"{args[0]} failed: {res.stderr.strip()[:200]}")
    return res.stdout


class UvcDriver(PTZDriver):
    key = "uvc"
    name = "USB UVC / V4L2"
    config_schema = {
        "device": {"type": "string", "label": "Video device", "default": "/dev/video0"},
    }

    def __init__(self, camera_id, config, logger=None, runner: Optional[Callable] = None):
        super().__init__(camera_id, config, logger)
        self._run = runner or _run
        self._ctrls: Dict[str, Dict] = {}

    @property
    def device(self) -> str:
        dev = self.config.get("device", "/dev/video0")
        if not DEVICE_PATH_RE.match(dev):
            raise DriverError("Invalid video device path")
        return dev

    def _set(self, **values):
        pairs = ",".join(f"{k}={int(v)}" for k, v in values.items())
        self._run(["v4l2-ctl", "-d", self.device, f"--set-ctrl={pairs}"])

    def _has(self, name: str) -> bool:
        ctrl = self._ctrls.get(name)
        return bool(ctrl) and "inactive" not in ctrl.get("flags", []) and \
            "disabled" not in ctrl.get("flags", [])

    def _range(self, name: str) -> Optional[Range]:
        c = self._ctrls.get(name)
        return Range(c["min"], c["max"]) if c and "min" in c else None

    def _do_connect(self) -> Capabilities:
        self._ctrls = parse_ctrls(self._run(["v4l2-ctl", "-d", self.device, "--list-ctrls"]))
        has_pan_abs, has_tilt_abs = self._has("pan_absolute"), self._has("tilt_absolute")
        caps = Capabilities(
            pan=any(self._has(n) for n in ("pan_absolute", "pan_relative", "pan_speed")),
            tilt=any(self._has(n) for n in ("tilt_absolute", "tilt_relative", "tilt_speed")),
            absolute=has_pan_abs or has_tilt_abs,
            relative=self._has("pan_relative") or self._has("tilt_relative")
            or has_pan_abs or has_tilt_abs,  # emulated from absolute + readback
            continuous=self._has("pan_speed") or self._has("tilt_speed"),
            speed_control=self._has("pan_speed") or self._has("tilt_speed"),
            position_feedback=has_pan_abs or has_tilt_abs,
            presets=False,
            pan_range=self._range("pan_absolute"),
            tilt_range=self._range("tilt_absolute"),
            zoom_range=self._range("zoom_absolute"),
        )
        # UVC does not distinguish optical from digital zoom.
        caps.zoom = ZOOM_UNSPECIFIED if (self._has("zoom_absolute")
                                         or self._has("zoom_continuous")) else ZOOM_NONE
        return caps

    def _scale(self, value: float, name: str, zero_to_one: bool = False) -> int:
        c = self._ctrls[name]
        lo, hi, step = c["min"], c["max"], max(1, c.get("step", 1))
        frac = value if zero_to_one else (value + 1.0) / 2.0
        raw = lo + frac * (hi - lo)
        return int(round(raw / step) * step)

    def _unscale(self, raw: int, name: str, zero_to_one: bool = False) -> float:
        c = self._ctrls[name]
        lo, hi = c["min"], c["max"]
        if hi == lo:
            return 0.0
        frac = (raw - lo) / (hi - lo)
        return frac if zero_to_one else frac * 2.0 - 1.0

    def _do_move_absolute(self, pan, tilt, zoom, speed):
        values = {}
        if pan is not None and self._has("pan_absolute"):
            values["pan_absolute"] = self._scale(pan, "pan_absolute")
        if tilt is not None and self._has("tilt_absolute"):
            values["tilt_absolute"] = self._scale(tilt, "tilt_absolute")
        if zoom is not None and self._has("zoom_absolute"):
            values["zoom_absolute"] = self._scale(zoom, "zoom_absolute", True)
        if values:
            self._set(**values)

    def _do_move_relative(self, pan, tilt, zoom, speed):
        if (pan or tilt) and (self._has("pan_absolute") or self._has("tilt_absolute")):
            current = self._do_get_position()
            self._do_move_absolute(
                None if current.pan is None else max(-1, min(1, current.pan + pan)),
                None if current.tilt is None else max(-1, min(1, current.tilt + tilt)),
                None, speed)
        elif pan or tilt:
            values = {}
            if pan and self._has("pan_relative"):
                c = self._ctrls["pan_relative"]
                values["pan_relative"] = int(pan / 2.0 * (c["max"] - c["min"]))
            if tilt and self._has("tilt_relative"):
                c = self._ctrls["tilt_relative"]
                values["tilt_relative"] = int(tilt / 2.0 * (c["max"] - c["min"]))
            if values:
                self._set(**values)
        if zoom and self._has("zoom_absolute"):
            cur = self._do_get_position().zoom or 0.0
            self._do_move_absolute(None, None, max(0.0, min(1.0, cur + zoom)), speed)

    def _speed_value(self, name: str, v: float) -> int:
        c = self._ctrls[name]
        limit = max(abs(c.get("min", -1)), abs(c.get("max", 1)))
        return int(round(v * limit))

    def _do_move_continuous(self, pan, tilt, zoom):
        values = {}
        if self._has("pan_speed"):
            values["pan_speed"] = self._speed_value("pan_speed", pan)
        if self._has("tilt_speed"):
            values["tilt_speed"] = self._speed_value("tilt_speed", tilt)
        if self._has("zoom_continuous"):
            values["zoom_continuous"] = self._speed_value("zoom_continuous", zoom)
        if values:
            self._set(**values)

    def _do_stop(self):
        values = {n: 0 for n in ("pan_speed", "tilt_speed", "zoom_continuous") if self._has(n)}
        if values:
            self._set(**values)

    def _do_get_position(self) -> Position:
        names = [n for n in ("pan_absolute", "tilt_absolute", "zoom_absolute") if self._has(n)]
        if not names:
            raise DriverError("Camera has no absolute position controls")
        out = self._run(["v4l2-ctl", "-d", self.device, "--get-ctrl=" + ",".join(names)])
        raw = {}
        for line in out.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                try:
                    raw[k.strip()] = int(v.strip())
                except ValueError:
                    pass
        return Position(
            self._unscale(raw["pan_absolute"], "pan_absolute") if "pan_absolute" in raw else None,
            self._unscale(raw["tilt_absolute"], "tilt_absolute") if "tilt_absolute" in raw else None,
            self._unscale(raw["zoom_absolute"], "zoom_absolute", True)
            if "zoom_absolute" in raw else None)
