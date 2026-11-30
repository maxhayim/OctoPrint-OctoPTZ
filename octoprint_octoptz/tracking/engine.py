"""Tracking engine (runs as light threads in OctoPrint's process; all image
work happens in the vision worker subprocess).

Per camera, one loop:

    frame tap ──JPEG──▶ vision worker ──box+confidence──▶ fuse with telemetry
         ▲                                                        │
         └──────── physical PTZ command (source="auto") ◀── controller

Safeguards: one frame in flight (bounded queue = 1, older frames dropped),
results older than the max latency are ignored, CPU pressure lowers the
frame rate and finally suspends tracking, manual commands always win.
"""

import json
import logging
import sys
import threading
import time
from typing import Callable, Dict, Optional

from ..camera.capabilities import CapabilityError
from ..workers.supervisor import ManagedProcess, Supervisor
from ..workers.vision import FRAME_HEADER, MessageReader, encode_message
from .calibration import PrinterCameraModel
from .smoothing import Observation, PTZController, TrackingSettings
from .telemetry import PrinterTelemetry

MODES = ("off", "follow_print", "follow_layer", "follow_printhead", "custom", "manual", "overview")
VISION_MODES = {"follow_print", "follow_layer", "follow_printhead", "custom"}
MOVE_SETTLE = 0.8  # seconds after a move during which frames count as "camera moving"


def box_to_observation(det: Dict) -> Optional[Observation]:
    if not det or not det.get("box"):
        return None
    x, y, w, h = det["box"]
    cx, cy = x + w / 2, y + h / 2
    return Observation(x=(cx - 0.5) * 2, y=(0.5 - cy) * 2, size=h,
                       confidence=float(det.get("confidence", 0.0)))


class CameraTracker:
    def __init__(self, camera, tap_provider: Callable, supervisor: Supervisor,
                 telemetry: PrinterTelemetry, notify: Callable, logger: logging.Logger,
                 resources: "ResourceGuard"):
        self.camera = camera
        self.tap_provider = tap_provider
        self.supervisor = supervisor
        self.telemetry = telemetry
        self.notify = notify
        self.logger = logger
        self.resources = resources
        self.mode = "off"
        self.target = None
        self.settings = TrackingSettings()
        self.controller: Optional[PTZController] = None
        self.model = PrinterCameraModel()
        self.state = "idle"
        self.confidence = 0.0
        self.latency_ms = None
        self.process_ms = None
        self.fps = 0.0
        self.last_detection = None
        self.error: Optional[str] = None
        self._worker: Optional[ManagedProcess] = None
        self._awaiting = False
        self._awaiting_since = 0.0
        self._result_lock = threading.Lock()
        self._results = []
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lost_since = None
        self._pinned = False
        self._recovery_done = False
        self._worker_configured = False
        self.roi = None
        self.exclusions = []
        self.fps_target = 4.0
        self.max_latency = 1.5
        self.loss_behavior = "hold"
        self.reduce = 2

    @property
    def worker_name(self) -> str:
        return f"vision-{self.camera.id}"

    # -- configuration
    def configure(self, cfg: Dict):
        self.settings = TrackingSettings.from_dict(cfg)
        self.roi = cfg.get("roi")
        self.exclusions = cfg.get("exclusions") or []
        self.fps_target = float(cfg.get("fps", 4))
        self.max_latency = float(cfg.get("max_latency_ms", 1500)) / 1000.0
        self.loss_behavior = cfg.get("target_loss", "hold")  # hold | overview | reacquire
        self.reduce = int(cfg.get("reduce", 2))
        self.model = PrinterCameraModel.from_dict(
            (self.camera.config.get("calibration") or {}).get("printer_model"))
        caps = self.camera.capabilities.to_dict()
        self.controller = PTZController(self.settings, caps)
        if self._worker:
            self._send_config()

    def set_mode(self, mode: str, target=None):
        if mode not in MODES:
            raise ValueError(f"unknown tracking mode {mode}")
        if mode in VISION_MODES and not self.camera.capabilities.can_move:
            raise CapabilityError("pan/tilt movement", self.camera.id)
        if mode == "custom" and not target:
            raise ValueError("custom target needs a selected region")
        self.mode = mode
        self.target = target
        self._recovery_done = False
        if self.controller:
            self.controller.reset()
        if mode == "overview":
            self._goto_overview()
        if mode == "manual":
            self.camera.manual_hold = True
        elif mode != "off":
            self.camera.resume_automatic()
        if mode in VISION_MODES:
            self._start()
            self._send_config()
        else:
            self._stop_vision()
        self._publish(force=True)

    def _goto_overview(self):
        try:
            self.camera.submit("overview", {}, "event")
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)

    # -- worker
    def _start(self):
        if not self._worker or self._worker.state in ("stopped", "failed", "exited"):
            reader = MessageReader(self._on_message)
            self._worker = ManagedProcess(
                self.worker_name, [sys.executable, "-m", "octoprint_octoptz.workers.vision"],
                self.logger, stdin_pipe=True, stdout_handler=reader.feed, nice=15,
                env={"OCTOPTZ_VISION_THREADS": "1",
                     "OCTOPTZ_VISION_MEMORY_MB": str(self.resources.vision_memory_mb)},
                on_exit=lambda code: self._on_worker_exit(code))
            self.supervisor.add(self._worker)
            self._worker_configured = False
        if not self._pinned:
            try:
                self.tap_provider(self.camera.id).pin()
                self._pinned = True
            except KeyError:
                self.error = "No video for this camera"
        if not self._thread or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True,
                                            name=f"octoptz-track-{self.camera.id}")
            self._thread.start()

    def _on_worker_exit(self, code):
        self._awaiting = False
        self._worker_configured = False
        if code not in (0, None):
            self.error = f"Vision worker exited ({code})"

    def _send_config(self):
        if not self._worker:
            return
        cfg = {"mode": self.mode, "roi": self.roi, "exclusions": self.exclusions,
               "target": self.target, "reduce": self.reduce}
        # Wait briefly for the process to exist (it is started asynchronously).
        for _ in range(50):
            if self._worker.write(encode_message(b"C", json.dumps(cfg).encode())):
                self._worker_configured = True
                return
            time.sleep(0.02)

    def _stop_vision(self):
        self._stop.set()
        if self._worker:
            self.supervisor.remove(self.worker_name)
            self._worker = None
        if self._pinned:
            try:
                self.tap_provider(self.camera.id).unpin()
            except KeyError:
                pass
            self._pinned = False
        self._awaiting = False

    def shutdown(self):
        self._stop_vision()

    def _on_message(self, kind: bytes, payload: bytes):
        if kind == b"E":
            self.error = payload.decode("utf-8", "replace")
            self.logger.error("Vision worker: %s", self.error)
            return
        try:
            msg = json.loads(payload)
        except ValueError:
            return
        if "configured" in msg:
            return
        with self._result_lock:
            self._results.append(msg)
        self._awaiting = False

    # -- loop
    def _loop(self):
        times = []
        while not self._stop.is_set():
            period = 1.0 / max(0.2, self.resources.scaled_fps(self.fps_target))
            started = time.monotonic()
            if self.resources.suspended:
                self.state = "suspended"
                self._publish()
                self._stop.wait(1.0)
                continue
            if not self._worker_configured:
                self._send_config()
            self._feed_frame()
            self._consume_results()
            self._publish()
            times = [t for t in times if started - t < 5.0] + [started]
            self.fps = round(len(times) / 5.0, 1)
            self._stop.wait(max(0.0, period - (time.monotonic() - started)))

    def _camera_moving(self) -> bool:
        cam = self.camera
        return cam.moving or (time.monotonic() - cam.last_motion_at) < MOVE_SETTLE

    def _feed_frame(self):
        if not self._worker:
            return
        if self._awaiting and time.monotonic() - self._awaiting_since < 5.0:
            return  # one frame in flight: drop instead of queueing
        try:
            tap = self.tap_provider(self.camera.id)
        except KeyError:
            return
        frame = tap.latest(max_age=1.0, wait=0.0)
        if not frame:
            return
        header = FRAME_HEADER.pack(time.monotonic(), 1 if self._camera_moving() else 0)
        if self._worker.write(encode_message(b"F", header + frame)):
            self._awaiting = True
            self._awaiting_since = time.monotonic()

    def _consume_results(self):
        with self._result_lock:
            results, self._results = self._results, []
        if not results:
            return
        msg = results[-1]
        age = time.monotonic() - float(msg.get("ts", 0))
        self.latency_ms = round(age * 1000)
        self.process_ms = msg.get("process_ms")
        if msg.get("error"):
            self.error = msg["error"]
        det = msg.get("detection")
        self.last_detection = det
        if age > self.max_latency:
            self.state = "stale"
            return  # acting on old frames causes overshoot
        obs = box_to_observation(det)
        self.confidence = obs.confidence if obs else 0.0
        if self._camera_moving() and self.mode != "custom":
            return  # wait for the image to settle before correcting again
        cmd = self.controller.update(obs)
        self.state = self.controller.state
        self._handle_loss()
        if cmd and self.camera.automatic_allowed():
            op = cmd.pop("op")
            try:
                self.camera.submit(op, cmd, "auto")
            except Exception as exc:  # noqa: BLE001
                self.error = str(exc)

    def _handle_loss(self):
        if self.state != "lost":
            self._lost_since = None
            self._recovery_done = False
            return
        if self._recovery_done:
            return
        self._recovery_done = True
        if self.loss_behavior == "overview":
            self._goto_overview()
        elif self.loss_behavior == "telemetry" and self.model.ready:
            center = self.telemetry.print_center()
            if center and self.camera.capabilities.absolute:
                pan, tilt = self.model.predict(*center)
                self.camera.submit("absolute", {"pan": pan, "tilt": tilt}, "auto")

    _last_pub = 0.0

    def _publish(self, force=False):
        now = time.monotonic()
        if not force and now - self._last_pub < 1.0:
            return
        self._last_pub = now
        self.notify("tracking", self.status())

    def status(self) -> Dict:
        return {"camera": self.camera.id, "mode": self.mode, "state": self.state,
                "confidence": round(self.confidence, 2), "latency_ms": self.latency_ms,
                "process_ms": self.process_ms, "fps": self.fps,
                "detection": self.last_detection, "error": self.error,
                "manual_override": not self.camera.automatic_allowed(),
                "suspended": self.resources.suspended,
                "worker": self._worker.status() if self._worker else None}


class ResourceGuard:
    """Watches CPU and memory; degrades then suspends tracking under load."""

    def __init__(self, settings: Dict, logger):
        self.update(settings)
        self.logger = logger
        self.cpu = 0.0
        self.mem = 0.0
        self.suspended = False
        self._factor = 1.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="octoptz-resources")
        self._thread.start()

    def update(self, settings: Dict):
        self.max_cpu = float(settings.get("max_cpu_percent", 80))
        self.suspend_cpu = float(settings.get("suspend_cpu_percent", 95))
        self.max_mem = float(settings.get("max_memory_percent", 90))
        self.vision_memory_mb = int(settings.get("vision_memory_mb", 512))

    def _loop(self):
        try:
            import psutil
        except ImportError:
            return
        psutil.cpu_percent(None)
        while not self._stop.wait(3.0):
            self.cpu = psutil.cpu_percent(None)
            self.mem = psutil.virtual_memory().percent
            was = self.suspended
            if self.cpu >= self.suspend_cpu or self.mem >= self.max_mem:
                self.suspended = True
            elif self.cpu < self.max_cpu * 0.8:
                self.suspended = False
            if self.cpu > self.max_cpu:
                self._factor = max(0.25, self._factor * 0.7)
            elif self.cpu < self.max_cpu * 0.7:
                self._factor = min(1.0, self._factor * 1.2)
            if self.suspended != was:
                self.logger.warning("Tracking %s (CPU %.0f%%, memory %.0f%%)",
                                    "suspended" if self.suspended else "resumed",
                                    self.cpu, self.mem)

    def scaled_fps(self, fps: float) -> float:
        return fps * self._factor

    def stop(self):
        self._stop.set()

    def status(self):
        return {"cpu": self.cpu, "memory": self.mem, "suspended": self.suspended,
                "fps_factor": round(self._factor, 2)}


class TrackingEngine:
    def __init__(self, camera_manager, tap_provider, supervisor, telemetry, notify, logger,
                 perf_settings: Dict):
        self.cameras = camera_manager
        self.tap_provider = tap_provider
        self.supervisor = supervisor
        self.telemetry = telemetry
        self.notify = notify
        self.logger = logger
        self.resources = ResourceGuard(perf_settings, logger)
        self.trackers: Dict[str, CameraTracker] = {}

    def tracker(self, cam_id: str) -> CameraTracker:
        if cam_id not in self.trackers:
            cam = self.cameras.get(cam_id)
            t = CameraTracker(cam, self.tap_provider, self.supervisor, self.telemetry,
                              self.notify, self.logger, self.resources)
            t.configure(cam.config.get("tracking") or {})
            self.trackers[cam_id] = t
        return self.trackers[cam_id]

    def set_mode(self, cam_id: str, mode: str, target=None):
        t = self.tracker(cam_id)
        t.configure(t.camera.config.get("tracking") or {})
        t.set_mode(mode, target)
        return t.status()

    def reload(self):
        for cam_id, t in list(self.trackers.items()):
            try:
                cam = self.cameras.get(cam_id)
            except KeyError:
                t.shutdown()
                del self.trackers[cam_id]
                continue
            mode, target = t.mode, t.target
            t.shutdown()
            nt = CameraTracker(cam, self.tap_provider, self.supervisor, self.telemetry,
                               self.notify, self.logger, self.resources)
            nt.configure(cam.config.get("tracking") or {})
            self.trackers[cam_id] = nt
            if mode != "off":
                try:
                    nt.set_mode(mode, target)
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning("Could not restore tracking on %s: %s", cam_id, exc)

    def status(self):
        return {cid: t.status() for cid, t in self.trackers.items()}

    def shutdown(self):
        for t in self.trackers.values():
            t.shutdown()
        self.resources.stop()
