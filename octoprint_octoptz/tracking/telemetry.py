"""Printer telemetry gathered from OctoPrint without touching the printer.

Fed from the ``octoprint.comm.protocol.gcode.sent`` hook (runs on the
printer communication thread, so ``on_gcode_sent`` does only a tiny parse
and never blocks) and from OctoPrint's PositionUpdate / ZChange events.

Caveat built into everything here: a *sent* G-code position is where the
printer will be once its planner buffer drains, not where it is now. We
therefore use sent XY only for slow-moving quantities (the extent of what
has been printed, the current layer height) and never as the instantaneous
nozzle position. Reported positions (M114 → PositionUpdate) are preferred
when they arrive.
"""

import threading
import time
from typing import Dict, Optional

AXES = "XYZE"


class PrinterTelemetry:
    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        with self._lock:
            self.absolute = True
            self.e_absolute = True
            self.pos = {"X": 0.0, "Y": 0.0, "Z": 0.0, "E": 0.0}
            self.offset = {"X": 0.0, "Y": 0.0, "Z": 0.0, "E": 0.0}
            self.homed = False
            self.extrude_min = None  # [x, y, z]
            self.extrude_max = None
            self.layer_z = None
            self.layer_count = 0
            self.reported = None
            self.reported_at = 0.0
            self.sent_at = 0.0
            self.printing = False

    def on_gcode_sent(self, cmd: str):
        """Cheap parse of G0/G1/G2/G3/G90/G91/M82/M83/G92/G28."""
        if not cmd or cmd[0] not in "GgMm":
            return
        parts = cmd.split(";", 1)[0].split()
        if not parts:
            return
        code = parts[0].upper()
        if code in ("G0", "G1", "G2", "G3"):
            self._move(parts[1:])
        elif code == "G90":
            self.absolute = True
            self.e_absolute = True
        elif code == "G91":
            self.absolute = False
            self.e_absolute = False
        elif code == "M82":
            self.e_absolute = True
        elif code == "M83":
            self.e_absolute = False
        elif code == "G92":
            self._set_position(parts[1:])
        elif code == "G28":
            with self._lock:
                self.homed = True
                axes = [p[0].upper() for p in parts[1:] if p and p[0].upper() in "XYZ"] or ["X", "Y", "Z"]
                for a in axes:
                    self.pos[a] = 0.0
                    self.offset[a] = 0.0

    def _values(self, params):
        out = {}
        for p in params:
            if len(p) < 2:
                continue
            axis = p[0].upper()
            if axis in AXES or axis == "F":
                try:
                    out[axis] = float(p[1:])
                except ValueError:
                    pass
        return out

    def _set_position(self, params):
        vals = self._values(params)
        with self._lock:
            for a in AXES:
                if a in vals:
                    # G92 redefines the logical position without moving.
                    self.offset[a] = self.pos[a] + self.offset[a] - vals[a]
                    self.pos[a] = vals[a]

    def _move(self, params):
        vals = self._values(params)
        with self._lock:
            prev = dict(self.pos)
            for a in "XYZ":
                if a in vals:
                    self.pos[a] = vals[a] if self.absolute else self.pos[a] + vals[a]
            extruding = False
            if "E" in vals:
                if self.e_absolute:
                    extruding = vals["E"] > self.pos["E"] + 1e-6
                    self.pos["E"] = vals["E"]
                else:
                    extruding = vals["E"] > 1e-6
                    self.pos["E"] += vals["E"]
            self.sent_at = time.monotonic()
            moved_xy = prev["X"] != self.pos["X"] or prev["Y"] != self.pos["Y"]
            if extruding and moved_xy:
                p = [self.pos["X"] + self.offset["X"], self.pos["Y"] + self.offset["Y"],
                     self.pos["Z"] + self.offset["Z"]]
                if self.extrude_min is None:
                    self.extrude_min, self.extrude_max = list(p), list(p)
                else:
                    for i in range(3):
                        self.extrude_min[i] = min(self.extrude_min[i], p[i])
                        self.extrude_max[i] = max(self.extrude_max[i], p[i])
                if self.layer_z is None or p[2] > self.layer_z + 1e-3:
                    self.layer_z = p[2]
                    self.layer_count += 1

    def on_position_update(self, payload: Dict):
        try:
            rep = {a: float(payload[a.lower()]) for a in "xyz" if payload.get(a.lower()) is not None}
        except (TypeError, ValueError):
            return
        with self._lock:
            self.reported = rep
            self.reported_at = time.monotonic()

    def snapshot(self) -> Dict:
        with self._lock:
            box = None
            if self.extrude_min is not None:
                box = {"min": list(self.extrude_min), "max": list(self.extrude_max)}
            fresh = self.reported if self.reported and time.monotonic() - self.reported_at < 5 else None
            return {
                "sent_position": {a.lower(): self.pos[a] + self.offset[a] for a in "XYZ"},
                "reported_position": fresh,
                "print_box": box,
                "layer_z": self.layer_z,
                "layers": self.layer_count,
                "printing": self.printing,
            }

    def print_center(self) -> Optional[list]:
        with self._lock:
            if self.extrude_min is None:
                return None
            return [(self.extrude_min[i] + self.extrude_max[i]) / 2 for i in range(3)]
