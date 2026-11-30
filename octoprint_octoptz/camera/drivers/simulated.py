"""Simulated PTZ camera for development and automated tests.

It models a motorised head with finite speed so the tracking controller can
be exercised against realistic lag. It is always labelled "Simulated" in the
UI and the compatibility matrix and is never evidence of hardware support.
"""

import time
from typing import Dict, List, Optional

from ..capabilities import ZOOM_OPTICAL, Capabilities, Range
from .base import Position, PTZDriver, clamp


class SimulatedDriver(PTZDriver):
    key = "simulated"
    name = "Simulated PTZ (testing only)"
    config_schema = {
        "max_speed": {"type": "number", "label": "Max speed (range units / s)", "default": 1.0},
    }

    def __init__(self, camera_id, config, logger=None, clock=time.monotonic):
        super().__init__(camera_id, config, logger)
        self._clock = clock
        self._pos = [0.0, 0.0, 0.0]
        self._vel = [0.0, 0.0, 0.0]
        self._target: Optional[List[Optional[float]]] = None
        self._target_speed = 1.0
        self._last = clock()
        self._presets: Dict[str, Dict] = {}
        self.command_log: List[tuple] = []

    @property
    def max_speed(self) -> float:
        return float(self.config.get("max_speed", 1.0))

    def _advance(self):
        now = self._clock()
        dt = max(0.0, now - self._last)
        self._last = now
        if self._target is not None:
            done = True
            for i in range(3):
                goal = self._target[i]
                if goal is None:
                    continue
                step = self.max_speed * self._target_speed * dt
                delta = goal - self._pos[i]
                if abs(delta) <= step:
                    self._pos[i] = goal
                else:
                    self._pos[i] += step if delta > 0 else -step
                    done = False
            if done:
                self._target = None
        else:
            for i in range(3):
                low = 0.0 if i == 2 else -1.0
                self._pos[i] = clamp(self._pos[i] + self._vel[i] * self.max_speed * dt, low, 1.0)

    def _do_connect(self) -> Capabilities:
        self._last = self._clock()
        return Capabilities(
            pan=True, tilt=True, zoom=ZOOM_OPTICAL, absolute=True, relative=True,
            continuous=True, speed_control=True, position_feedback=True, presets=True,
            audio=False, pan_range=Range(-1, 1), tilt_range=Range(-1, 1),
            zoom_range=Range(0, 1), notes=["Simulated camera — not real hardware"],
        )

    def _do_move_absolute(self, pan, tilt, zoom, speed):
        self._advance()
        self.command_log.append(("absolute", pan, tilt, zoom, speed))
        self._vel = [0.0, 0.0, 0.0]
        self._target = [pan, tilt, zoom]
        self._target_speed = speed or 1.0

    def _do_move_relative(self, pan, tilt, zoom, speed):
        self._advance()
        self.command_log.append(("relative", pan, tilt, zoom, speed))
        base = [
            (self._target[i] if self._target and self._target[i] is not None else self._pos[i])
            for i in range(3)
        ]
        self._do_move_absolute(clamp(base[0] + pan), clamp(base[1] + tilt),
                               clamp(base[2] + zoom, 0.0, 1.0), speed)
        self.command_log.pop()

    def _do_move_continuous(self, pan, tilt, zoom):
        self._advance()
        self.command_log.append(("continuous", pan, tilt, zoom))
        self._target = None
        self._vel = [pan, tilt, zoom]

    def _do_stop(self):
        self._advance()
        self.command_log.append(("stop",))
        self._target = None
        self._vel = [0.0, 0.0, 0.0]

    def _do_get_position(self) -> Position:
        self._advance()
        return Position(*self._pos)

    def _do_list_presets(self):
        return [{"token": k, "name": v["name"]} for k, v in self._presets.items()]

    def _do_goto_preset(self, token):
        preset = self._presets.get(token)
        if not preset:
            from .base import DriverError
            raise DriverError(f"Unknown preset {token}")
        self._do_move_absolute(preset["pan"], preset["tilt"], preset["zoom"], 1.0)

    def _do_set_preset(self, name, token):
        self._advance()
        token = token or str(len(self._presets) + 1)
        self._presets[token] = {"name": name, "pan": self._pos[0], "tilt": self._pos[1],
                                "zoom": self._pos[2]}
        return token

    def _do_remove_preset(self, token):
        self._presets.pop(token, None)
