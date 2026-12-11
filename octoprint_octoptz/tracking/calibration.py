"""Calibration: relating printer coordinates and the image to camera moves.

Two independent pieces, both optional (tracking falls back to pure vision):

1. **Printer → PTZ model.** In the wizard the user (or the jog step) aims
   the camera at the nozzle for several printer positions and OctoPTZ
   records (x, y, z) → (pan, tilt). We fit pan and tilt as affine
   functions of the printer coordinates by least squares. For a
   bed-slinger, the bed's Y movement does not move the nozzle relative to
   the camera, so Y is dropped from the nozzle model.

2. **Image → PTZ gain.** How far the picture shifts for a known small
   relative move; measured by moving the camera a little and comparing
   frames with phase correlation. Stored as ``pan_gain``/``tilt_gain`` used
   by the controller. Also detects inverted axes.
"""

from typing import Dict, List, Optional, Sequence, Tuple

ARCH_CARTESIAN = "cartesian"     # gantry moves XY over a fixed bed
ARCH_COREXY = "corexy"
ARCH_BEDSLINGER = "bedslinger"   # bed moves in Y
ARCH_DELTA = "delta"
# CoreXY and delta printers move the head in X/Y like a gantry, so they share the
# Cartesian model; only bed-slingers (bed moves in Y) need a different one.
ARCHITECTURES = (ARCH_CARTESIAN, ARCH_COREXY, ARCH_BEDSLINGER, ARCH_DELTA)


def _solve(a: List[List[float]], b: List[float]) -> List[float]:
    """Gaussian elimination with partial pivoting (small systems only)."""
    n = len(a)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    scale = max(abs(v) for row in a for v in row) or 1.0
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-9 * scale:
            raise ValueError("calibration points are degenerate (move along more axes)")
        m[col], m[piv] = m[piv], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                for c in range(col, n + 1):
                    m[r][c] -= f * m[col][c]
    return [m[i][n] / m[i][i] for i in range(n)]


def least_squares(rows: Sequence[Sequence[float]], ys: Sequence[float],
                  ridge: float = 0.0) -> List[float]:
    k = len(rows[0])
    ata = [[sum(r[i] * r[j] for r in rows) + (ridge if i == j else 0.0) for j in range(k)]
           for i in range(k)]
    aty = [sum(r[i] * y for r, y in zip(rows, ys)) for i in range(k)]
    return _solve(ata, aty)


class PrinterCameraModel:
    def __init__(self, architecture: str = ARCH_CARTESIAN):
        if architecture not in ARCHITECTURES:
            raise ValueError(f"Unknown printer type {architecture!r}")
        self.architecture = architecture
        self.pan_coef: Optional[List[float]] = None
        self.tilt_coef: Optional[List[float]] = None
        self.rms_error: Optional[float] = None
        self.points: List[Dict] = []

    def _features(self, x: float, y: float, z: float) -> List[float]:
        if self.architecture == ARCH_BEDSLINGER:
            return [x, z, 1.0]
        return [x, y, z, 1.0]

    def add_point(self, x, y, z, pan, tilt):
        self.points.append({"x": x, "y": y, "z": z, "pan": pan, "tilt": tilt})

    def fit(self) -> float:
        need = 3 if self.architecture == ARCH_BEDSLINGER else 4
        if len(self.points) < need:
            raise ValueError(f"need at least {need} calibration points")
        rows = [self._features(p["x"], p["y"], p["z"]) for p in self.points]
        self.pan_coef = least_squares(rows, [p["pan"] for p in self.points])
        self.tilt_coef = least_squares(rows, [p["tilt"] for p in self.points])
        err = 0.0
        for p, r in zip(self.points, rows):
            pp = sum(c * f for c, f in zip(self.pan_coef, r))
            pt = sum(c * f for c, f in zip(self.tilt_coef, r))
            err += (pp - p["pan"]) ** 2 + (pt - p["tilt"]) ** 2
        self.rms_error = (err / len(self.points)) ** 0.5
        return self.rms_error

    @property
    def ready(self) -> bool:
        return self.pan_coef is not None

    def predict(self, x: float, y: float, z: float) -> Tuple[float, float]:
        if not self.ready:
            raise ValueError("model not fitted")
        f = self._features(x, y, z)
        pan = sum(c * v for c, v in zip(self.pan_coef, f))
        tilt = sum(c * v for c, v in zip(self.tilt_coef, f))
        return max(-1.0, min(1.0, pan)), max(-1.0, min(1.0, tilt))

    def to_dict(self) -> Dict:
        return {"architecture": self.architecture, "points": self.points,
                "pan_coef": self.pan_coef, "tilt_coef": self.tilt_coef,
                "rms_error": self.rms_error}

    @classmethod
    def from_dict(cls, data: Optional[Dict]) -> "PrinterCameraModel":
        data = data or {}
        m = cls(data.get("architecture", ARCH_CARTESIAN))
        m.points = list(data.get("points") or [])
        m.pan_coef = data.get("pan_coef")
        m.tilt_coef = data.get("tilt_coef")
        m.rms_error = data.get("rms_error")
        return m


def gain_from_shift(ptz_step: float, image_shift_fraction: float) -> Tuple[float, bool]:
    """From a test move: normalised PTZ units per half-frame of image shift,
    and whether the axis is inverted.

    ``image_shift_fraction`` is the measured scene shift divided by half the
    frame size (positive = scene moved right/up). Panning right moves the
    scene left, so a correctly oriented axis gives a negative shift.
    """
    if abs(image_shift_fraction) < 1e-3:
        raise ValueError("the picture did not move; increase the test step")
    inverted = image_shift_fraction > 0
    return abs(ptz_step / image_shift_fraction), inverted


WIZARD_STEPS = [
    {"key": "area", "title": "Printing area",
     "help": "Draw the printing area on the live view. Tracking only looks inside it."},
    {"key": "orientation", "title": "Camera orientation",
     "help": "Flip or rotate the picture until the bed is the right way up."},
    {"key": "range", "title": "Movement range",
     "help": "OctoPTZ reads the camera's reported range; drive to each end to confirm."},
    {"key": "direction", "title": "Movement direction",
     "help": "OctoPTZ makes a small test move and watches the picture to learn direction "
             "and how far the picture moves per step."},
    {"key": "printer", "title": "Printer ↔ camera",
     "help": "Optional. Pick your printer type, then centre the nozzle in the view at a "
             "few positions (the printer is only moved if you jog it yourself)."},
    {"key": "bounds", "title": "Safe bounds",
     "help": "Drive to the furthest positions the camera may reach and store them."},
    {"key": "overview", "title": "Overview position",
     "help": "Frame the whole printer and save it as the overview."},
    {"key": "test", "title": "Test tracking",
     "help": "Run tracking for a minute on the live view and check that it is calm."},
]
