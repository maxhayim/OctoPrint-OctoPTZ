"""Computer-vision detectors tuned for 3D printing. Runs only inside the
vision worker process (OpenCV and NumPy are never imported by OctoPrint's
own process).

All boxes are normalised (x, y, w, h) in 0…1 image coordinates, origin top
left. Frames are 8-bit greyscale, already reduced in size.

* ``PrintheadDetector`` — the fastest-moving compact blob between
  consecutive frames while the camera is still.
* ``PrintObjectDetector`` — pixels that differ from a reference frame of
  the bed and *stay* different (the print grows, the head comes and goes),
  with motion masked out. Small camera moves are compensated by
  phase-correlation alignment; a large move rebuilds the reference.
* ``LayerDetector`` — vertical position of the active layer: the
  printhead's height, median-filtered over seconds, horizontally anchored on
  the print.
* ``TemplateTracker`` — user-selected target, normalised cross-correlation
  with local search, slow template refresh and full-frame reacquisition.
"""

import collections
from typing import Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

Box = Tuple[float, float, float, float]


def _mask_from_regions(shape, roi: Optional[Box], exclusions: Sequence[Box]) -> np.ndarray:
    h, w = shape
    mask = np.zeros((h, w), np.uint8)
    if roi:
        x, y, bw, bh = roi
        mask[int(y * h):int((y + bh) * h), int(x * w):int((x + bw) * w)] = 255
    else:
        mask[:] = 255
    for (x, y, bw, bh) in exclusions or []:
        mask[int(y * h):int((y + bh) * h), int(x * w):int((x + bw) * w)] = 0
    return mask


def _largest_box(binary: np.ndarray, min_area_frac: float) -> Optional[Tuple[Box, float]]:
    n, _labels, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
    if n <= 1:
        return None
    h, w = binary.shape
    areas = stats[1:, cv2.CC_STAT_AREA]
    idx = int(np.argmax(areas)) + 1
    area = float(stats[idx, cv2.CC_STAT_AREA])
    if area < min_area_frac * h * w:
        return None
    x, y, bw, bh = (stats[idx, cv2.CC_STAT_LEFT], stats[idx, cv2.CC_STAT_TOP],
                    stats[idx, cv2.CC_STAT_WIDTH], stats[idx, cv2.CC_STAT_HEIGHT])
    return (x / w, y / h, bw / w, bh / h), area / (h * w)


def global_shift(prev: np.ndarray, cur: np.ndarray) -> Tuple[float, float, float]:
    """(dx, dy, response) in pixels between two frames."""
    a = np.float32(prev)
    b = np.float32(cur)
    win = cv2.createHanningWindow(a.shape[::-1], cv2.CV_32F)
    (dx, dy), response = cv2.phaseCorrelate(a, b, win)
    return dx, dy, response


class Detector:
    kind = "base"

    def __init__(self, roi: Optional[Box] = None, exclusions: Sequence[Box] = ()):
        self.roi = roi
        self.exclusions = list(exclusions)
        self._mask = None

    def mask(self, shape):
        if self._mask is None or self._mask.shape != shape:
            self._mask = _mask_from_regions(shape, self.roi, self.exclusions)
        return self._mask

    def update(self, gray: np.ndarray, camera_moved: bool) -> Optional[Dict]:
        raise NotImplementedError


class PrintheadDetector(Detector):
    kind = "printhead"

    def __init__(self, roi=None, exclusions=(), threshold: int = 25):
        super().__init__(roi, exclusions)
        self.threshold = threshold
        self._prev = None
        self._last: Optional[Box] = None
        self._conf = 0.0

    def motion_mask(self, gray):
        if self._prev is None or self._prev.shape != gray.shape:
            return None
        diff = cv2.absdiff(gray, self._prev)
        _, binary = cv2.threshold(diff, self.threshold, 255, cv2.THRESH_BINARY)
        binary = cv2.bitwise_and(binary, self.mask(gray.shape))
        binary = cv2.morphologyEx(binary, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        return cv2.dilate(binary, np.ones((7, 7), np.uint8), iterations=2)

    def update(self, gray, camera_moved):
        blurred = cv2.GaussianBlur(gray, (5, 5), 0)
        if camera_moved:
            self._prev = blurred
            self._conf *= 0.5
            return self._result()
        motion = self.motion_mask(blurred)
        self._prev = blurred
        if motion is None:
            return None
        found = _largest_box(motion, 0.0008)
        if found:
            box, area = found
            # The head is compact: penalise blobs covering much of the frame
            # (lighting change, someone walking past).
            compact = 1.0 if area < 0.08 else max(0.0, 1.0 - (area - 0.08) * 5)
            self._last = box
            self._conf = 0.6 * self._conf + 0.4 * compact
        else:
            self._conf *= 0.8
        return self._result()

    def _result(self):
        if self._last is None:
            return None
        return {"box": self._last, "confidence": round(float(self._conf), 3), "kind": self.kind}


class PrintObjectDetector(Detector):
    kind = "print"

    def __init__(self, roi=None, exclusions=(), threshold: int = 22, persistence: int = 6):
        super().__init__(roi, exclusions)
        self.threshold = threshold
        self.persistence = persistence
        self._head = PrintheadDetector(roi, exclusions)
        self._ref = None
        self._acc = None
        self._offset = np.zeros(2, np.float32)
        self._last: Optional[Box] = None
        self._conf = 0.0
        self._history = collections.deque(maxlen=10)

    def reset(self):
        self._ref = None
        self._acc = None
        self._offset[:] = 0

    def _align(self, gray):
        """Estimate shift of the reference into the current view."""
        dx, dy, resp = global_shift(self._ref, gray)
        h, w = gray.shape
        if resp < 0.05 or abs(dx) > 0.25 * w or abs(dy) > 0.25 * h:
            return None
        return np.float32([[1, 0, dx], [0, 1, dy]])

    def update(self, gray, camera_moved):
        blurred = cv2.GaussianBlur(gray, (5, 5), 0)
        motion = self._head.motion_mask(blurred) if not camera_moved else None
        self._head.update(gray, camera_moved)
        if self._ref is None or self._ref.shape != blurred.shape:
            self._ref = blurred
            self._acc = np.zeros(blurred.shape, np.uint8)
            return self._result()
        ref = self._ref
        acc = self._acc
        if camera_moved:
            m = self._align(blurred)
            if m is None:
                # Too large a move to compensate: keep the last box (the
                # engine knows where it asked the camera to go) and rebuild.
                self._ref = blurred
                self._acc = np.zeros(blurred.shape, np.uint8)
                self._conf *= 0.5
                return self._result()
            h, w = blurred.shape
            ref = cv2.warpAffine(ref, m, (w, h), borderMode=cv2.BORDER_REPLICATE)
            acc = cv2.warpAffine(acc, m, (w, h), borderValue=0)
            self._ref, self._acc = ref, acc
            if self._last:
                x, y, bw, bh = self._last
                self._last = (x + m[0, 2] / w, y + m[1, 2] / h, bw, bh)
        diff = cv2.absdiff(blurred, ref)
        _, changed = cv2.threshold(diff, self.threshold, 255, cv2.THRESH_BINARY)
        changed = cv2.bitwise_and(changed, self.mask(blurred.shape))
        if motion is not None:
            changed = cv2.bitwise_and(changed, cv2.bitwise_not(motion))
        grow = (changed > 0).astype(np.uint8)
        acc = np.where(grow > 0, np.minimum(acc.astype(np.uint16) + 1, 255),
                       np.where(acc > 0, acc - 1, 0)).astype(np.uint8)
        self._acc = acc
        persistent = np.where(acc >= self.persistence, 255, 0).astype(np.uint8)
        persistent = cv2.morphologyEx(persistent, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        found = _largest_box(persistent, 0.0015)
        if found:
            box, _area = found
            self._history.append(box)
            # Stable boxes = confident; a jumping box = not the print.
            if len(self._history) >= 3:
                xs = np.array([b[0] + b[2] / 2 for b in self._history])
                ys = np.array([b[1] + b[3] / 2 for b in self._history])
                spread = float(np.std(xs) + np.std(ys))
                stability = max(0.0, 1.0 - spread * 8)
            else:
                stability = 0.5
            self._last = box
            self._conf = 0.7 * self._conf + 0.3 * stability
        else:
            self._conf *= 0.9
        return self._result()

    def _result(self):
        if self._last is None:
            return None
        return {"box": self._last, "confidence": round(float(self._conf), 3), "kind": self.kind}


class LayerDetector(Detector):
    """Active layer: printhead height (median over a window) + print centre."""

    kind = "layer"

    def __init__(self, roi=None, exclusions=(), window: int = 25):
        super().__init__(roi, exclusions)
        self._print = PrintObjectDetector(roi, exclusions)
        self._ys = collections.deque(maxlen=window)
        self._xs = collections.deque(maxlen=window)

    def update(self, gray, camera_moved):
        pr = self._print.update(gray, camera_moved)
        head = self._print._head._result()
        if camera_moved:
            self._ys.clear()
            self._xs.clear()
        if head and head["confidence"] > 0.3:
            x, y, w, h = head["box"]
            self._ys.append(y + h)  # nozzle tip ≈ bottom of the head blob
            self._xs.append(x + w / 2)
        if len(self._ys) < 5:
            return None
        cy = float(np.median(self._ys))
        if pr and pr["confidence"] > 0.3:
            px, py, pw, ph = pr["box"]
            cx, width = px + pw / 2, pw
        else:
            cx, width = float(np.median(self._xs)), 0.2
        height = 0.15
        conf = min(1.0, len(self._ys) / self._ys.maxlen) * (head["confidence"] if head else 0.3)
        return {"box": (cx - width / 2, cy - height / 2, width, height),
                "confidence": round(float(conf), 3), "kind": self.kind}


class TemplateTracker(Detector):
    kind = "custom"

    def __init__(self, box: Box, roi=None, exclusions=(), threshold: float = 0.55):
        super().__init__(roi, exclusions)
        self.initial_box = box
        self.threshold = threshold
        self._tpl = None
        self._box: Optional[Box] = None
        self._conf = 0.0
        self.lost_frames = 0

    def _crop(self, gray, box):
        h, w = gray.shape
        x, y, bw, bh = box
        x0, y0 = max(0, int(x * w)), max(0, int(y * h))
        x1, y1 = min(w, int((x + bw) * w)), min(h, int((y + bh) * h))
        return gray[y0:y1, x0:x1]

    def update(self, gray, camera_moved):
        if self._tpl is None:
            tpl = self._crop(gray, self.initial_box)
            if tpl.size < 64:
                return None
            self._tpl = tpl.copy()
            self._box = self.initial_box
            self._conf = 1.0
            return self._result()
        h, w = gray.shape
        th, tw = self._tpl.shape
        best = (-1.0, None, 1.0)
        local = self.lost_frames == 0
        for scale in (0.9, 1.0, 1.1):
            tpl = cv2.resize(self._tpl, (max(8, int(tw * scale)), max(8, int(th * scale))))
            if local and self._box:
                x, y, bw, bh = self._box
                pad_x, pad_y = bw * (1.5 if camera_moved else 0.8), bh * (1.5 if camera_moved else 0.8)
                sx0, sy0 = max(0, int((x - pad_x) * w)), max(0, int((y - pad_y) * h))
                sx1, sy1 = min(w, int((x + bw + pad_x) * w)), min(h, int((y + bh + pad_y) * h))
            else:
                sx0, sy0, sx1, sy1 = 0, 0, w, h  # reacquisition: whole frame
            region = gray[sy0:sy1, sx0:sx1]
            if region.shape[0] < tpl.shape[0] or region.shape[1] < tpl.shape[1]:
                continue
            res = cv2.matchTemplate(region, tpl, cv2.TM_CCOEFF_NORMED)
            _, score, _, loc = cv2.minMaxLoc(res)
            if score > best[0]:
                best = (score, (sx0 + loc[0], sy0 + loc[1], tpl.shape[1], tpl.shape[0]), scale)
        score, rect, scale = best
        if rect is None or score < self.threshold:
            self.lost_frames += 1
            self._conf *= 0.7
            return self._result()
        self.lost_frames = 0
        x, y, bw, bh = rect
        self._box = (x / w, y / h, bw / w, bh / h)
        self._conf = float(score)
        if score > 0.8 and scale == 1.0 and not camera_moved:
            # slow template refresh copes with the print's appearance changing
            patch = gray[y:y + bh, x:x + bw]
            if patch.shape == self._tpl.shape:
                self._tpl = cv2.addWeighted(self._tpl, 0.9, patch, 0.1, 0)
        return self._result()

    def _result(self):
        if self._box is None:
            return None
        return {"box": self._box, "confidence": round(float(self._conf), 3), "kind": self.kind,
                "lost_frames": self.lost_frames}


def make_detector(mode: str, params: Dict) -> Optional[Detector]:
    roi = tuple(params["roi"]) if params.get("roi") else None
    excl: List[Box] = [tuple(e) for e in params.get("exclusions") or []]
    if mode == "follow_print":
        return PrintObjectDetector(roi, excl)
    if mode == "follow_printhead":
        return PrintheadDetector(roi, excl)
    if mode == "follow_layer":
        return LayerDetector(roi, excl)
    if mode == "custom" and params.get("target"):
        return TemplateTracker(tuple(params["target"]), roi, excl)
    return None
