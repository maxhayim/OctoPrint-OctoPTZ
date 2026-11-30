"""Turns target observations into calm, rate-limited physical PTZ commands.

Inputs are image-space observations: target centre as an offset from the
frame centre (-1…+1 on each axis, +x right, +y up), target size as a
fraction of the frame, and a confidence. Output is at most one command per
call, chosen by what the camera can do:

* ``relative``/``absolute`` capable heads get a step that should centre the
  target, scaled by the calibrated image-to-PTZ gain.
* continuous-only heads get a proportional velocity, with hysteresis so the
  head stops cleanly instead of hunting.

Guards against motor wear and oscillation: dead zone, minimum step,
exponential smoothing, maximum command rate, cooldown after each move,
confidence gate, and step damping when consecutive corrections reverse.
"""

import math
import time
from dataclasses import dataclass, field
from typing import Dict, Optional


@dataclass
class TrackingSettings:
    sensitivity: float = 0.6        # 0…1, scales correction gain
    pan_speed: float = 0.5          # 0…1 of camera max
    tilt_speed: float = 0.5
    zoom_speed: float = 0.3
    smoothing: float = 0.5          # 0 = raw, 0.9 = very smooth
    dead_zone: float = 0.12         # fraction of half-frame where we do nothing
    min_move: float = 0.01          # smallest PTZ step worth sending (normalised units)
    max_move_hz: float = 1.0        # max commands per second
    cooldown: float = 1.0           # seconds to wait after a step for the image to settle
    confidence_threshold: float = 0.45
    auto_zoom: bool = False
    target_size: float = 0.45       # desired target height as fraction of frame
    zoom_tolerance: float = 0.15
    pan_gain: float = 0.25          # normalised pan units per half-frame of image shift
    tilt_gain: float = 0.25
    lost_timeout: float = 3.0       # seconds below threshold before "lost"

    @classmethod
    def from_dict(cls, data: Optional[Dict]) -> "TrackingSettings":
        s = cls()
        for k, v in (data or {}).items():
            if hasattr(s, k):
                cur = getattr(s, k)
                try:
                    setattr(s, k, type(cur)(v))
                except (TypeError, ValueError):
                    pass
        return s


@dataclass
class Observation:
    x: float          # -1 … 1 (right positive)
    y: float          # -1 … 1 (up positive)
    size: float       # 0 … 1 target height / frame height
    confidence: float
    timestamp: float = field(default_factory=time.monotonic)


class PTZController:
    def __init__(self, settings: TrackingSettings, capabilities: Dict, clock=time.monotonic):
        self.s = settings
        self.caps = capabilities
        self._clock = clock
        self._fx = self._fy = self._fsize = None
        self._last_cmd_at = -1e9
        self._settle_until = 0.0
        self._last_dir = (0, 0)
        self._damping = 1.0
        self._moving = False
        self._low_conf_since: Optional[float] = None
        self.state = "idle"

    def reset(self):
        self._fx = self._fy = self._fsize = None
        self._damping = 1.0
        self._last_dir = (0, 0)
        self._low_conf_since = None

    @property
    def stepping(self) -> bool:
        return bool(self.caps.get("relative") or
                    (self.caps.get("absolute") and self.caps.get("position_feedback")))

    def _filter(self, prev, value):
        a = max(0.0, min(0.95, self.s.smoothing))
        return value if prev is None else a * prev + (1 - a) * value

    def update(self, obs: Optional[Observation]) -> Optional[Dict]:
        """Return a command dict or None.

        Command shapes: {"op": "relative", "pan", "tilt", "zoom", "speed"},
        {"op": "continuous", "pan", "tilt", "zoom"}, {"op": "stop"}.
        """
        now = self._clock()
        if obs is None or obs.confidence < self.s.confidence_threshold:
            if self._low_conf_since is None:
                self._low_conf_since = now
            stop = self._moving
            self._moving = False
            self.state = "lost" if now - self._low_conf_since >= self.s.lost_timeout else "uncertain"
            return {"op": "stop"} if stop else None
        self._low_conf_since = None

        self._fx = self._filter(self._fx, obs.x)
        self._fy = self._filter(self._fy, obs.y)
        self._fsize = self._filter(self._fsize, obs.size)
        ex, ey = self._fx, self._fy

        zoom_err = 0.0
        if self.s.auto_zoom and self.caps.get("has_zoom") and self._fsize:
            ratio = self._fsize / max(0.05, self.s.target_size)
            if abs(1 - ratio) > self.s.zoom_tolerance:
                zoom_err = max(-1.0, min(1.0, (1 - ratio)))  # +: zoom in

        outside = max(abs(ex), abs(ey)) > self.s.dead_zone or zoom_err
        if self.stepping:
            return self._step(now, ex, ey, zoom_err, outside)
        return self._continuous(ex, ey, zoom_err)

    def _step(self, now, ex, ey, zoom_err, outside):
        if not outside:
            self.state = "framed"
            return None
        if now < self._settle_until or now - self._last_cmd_at < 1.0 / max(0.05, self.s.max_move_hz):
            self.state = "settling"
            return None
        gain = (0.4 + 0.6 * self.s.sensitivity) * self._damping
        dpan = ex * self.s.pan_gain * gain if abs(ex) > self.s.dead_zone else 0.0
        dtilt = ey * self.s.tilt_gain * gain if abs(ey) > self.s.dead_zone else 0.0
        dzoom = zoom_err * 0.15 * self.s.zoom_speed if zoom_err else 0.0
        if max(abs(dpan), abs(dtilt), abs(dzoom)) < self.s.min_move:
            self.state = "framed"
            return None
        direction = (int(math.copysign(1, dpan)) if dpan else 0,
                     int(math.copysign(1, dtilt)) if dtilt else 0)
        reversed_ = any(a and b and a != b for a, b in zip(direction, self._last_dir))
        # Oscillation guard: each reversal halves the step; steady progress restores it.
        self._damping = max(0.25, self._damping * 0.5) if reversed_ else min(1.0, self._damping * 1.25)
        self._last_dir = direction
        self._last_cmd_at = now
        self._settle_until = now + self.s.cooldown
        self.state = "moving"
        # After a physical move the old image offsets are stale.
        self._fx = self._fy = None
        return {"op": "relative", "pan": round(dpan, 4), "tilt": round(dtilt, 4),
                "zoom": round(dzoom, 4), "speed": max(self.s.pan_speed, self.s.tilt_speed)}

    def _continuous(self, ex, ey, zoom_err):
        start = self.s.dead_zone
        hold = self.s.dead_zone * 0.5  # hysteresis
        thresh = hold if self._moving else start
        vx = ex if abs(ex) > thresh else 0.0
        vy = ey if abs(ey) > thresh else 0.0
        vz = zoom_err if self.caps.get("has_zoom") else 0.0
        if not (vx or vy or vz):
            self.state = "framed"
            if self._moving:
                self._moving = False
                return {"op": "stop"}
            return None
        now = self._clock()
        if now - self._last_cmd_at < 1.0 / max(0.05, self.s.max_move_hz * 4):
            return None  # velocity updates may be a bit more frequent than steps
        self._last_cmd_at = now
        gain = 0.3 + 0.7 * self.s.sensitivity
        self._moving = True
        self.state = "moving"
        return {"op": "continuous",
                "pan": round(max(-1, min(1, vx * gain)) * self.s.pan_speed, 3),
                "tilt": round(max(-1, min(1, vy * gain)) * self.s.tilt_speed, 3),
                "zoom": round(max(-1, min(1, vz)) * self.s.zoom_speed, 3),
                "deadman": 2.0}
