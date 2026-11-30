"""Camera manager: owns drivers and serialises PTZ commands per camera.

Every camera gets one command thread, so a slow or unreachable camera
never blocks OctoPrint's web server or printer communication. Commands
carry a source:

* ``manual`` — from a user. Always wins: it drops queued automatic
  commands and starts a manual-override window that pauses tracking.
* ``auto`` — from the tracking engine. Only the newest pending one is kept.
* ``event`` — from print-event automation; treated like manual but does not
  start an override window.

Hold-to-move uses a dead-man timer: a continuous manual move stops on its
own unless the browser refreshes it, so a closed tab cannot leave a camera
spinning.
"""

import logging
import queue
import threading
import time
from typing import Callable, Dict, List, Optional

from ..security import redact
from .capabilities import Capabilities, CapabilityError
from .drivers import DRIVERS, DriverError, Position, PTZDriver

MANUAL, EVENT, AUTO = 0, 1, 2
SOURCE_PRIORITY = {"manual": MANUAL, "event": EVENT, "auto": AUTO}

MOTION_OPS = {"continuous", "absolute", "relative", "home", "overview", "goto_preset"}

RESUME_IMMEDIATE = "immediate"
RESUME_DELAY = "delay"
RESUME_MANUAL = "manual"


class Command:
    __slots__ = ("op", "args", "source", "done", "result", "error", "created")

    def __init__(self, op: str, args: Dict, source: str):
        self.op = op
        self.args = args
        self.source = source
        self.done = threading.Event()
        self.result = None
        self.error: Optional[Exception] = None
        self.created = time.monotonic()


class Calibration:
    """Direction and safe-bound settings applied on top of any driver."""

    def __init__(self, data: Optional[Dict] = None):
        data = data or {}
        self.invert_pan = bool(data.get("invert_pan", False))
        self.invert_tilt = bool(data.get("invert_tilt", False))
        self.pan_min = float(data.get("pan_min", -1.0))
        self.pan_max = float(data.get("pan_max", 1.0))
        self.tilt_min = float(data.get("tilt_min", -1.0))
        self.tilt_max = float(data.get("tilt_max", 1.0))
        self.zoom_max = float(data.get("zoom_max", 1.0))
        self.overview = data.get("overview")  # {"pan", "tilt", "zoom"} in user space
        self.home = data.get("home")

    def to_driver(self, pan, tilt):
        if pan is not None and self.invert_pan:
            pan = -pan
        if tilt is not None and self.invert_tilt:
            tilt = -tilt
        return pan, tilt

    def from_driver(self, pos: Position) -> Position:
        pan, tilt = self.to_driver(pos.pan, pos.tilt)  # inversion is its own inverse
        return Position(pan, tilt, pos.zoom)

    def clamp(self, pan, tilt, zoom):
        if pan is not None:
            pan = max(self.pan_min, min(self.pan_max, pan))
        if tilt is not None:
            tilt = max(self.tilt_min, min(self.tilt_max, tilt))
        if zoom is not None:
            zoom = max(0.0, min(self.zoom_max, zoom))
        return pan, tilt, zoom


class Camera:
    def __init__(self, config: Dict, driver: PTZDriver, notify: Callable[[str, Dict], None],
                 logger: logging.Logger, clock=time.monotonic):
        self.config = config
        self.id = config["id"]
        self.driver = driver
        self.calibration = Calibration(config.get("calibration"))
        self._notify = notify
        self._logger = logger
        self._clock = clock
        self._queue: "queue.PriorityQueue" = queue.PriorityQueue()
        self._seq = 0
        self._pending_auto: Optional[Command] = None
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self.last_error: Optional[str] = None
        self.last_position: Optional[Position] = None
        self.manual_until = 0.0
        self.manual_hold = False  # resume policy "manual": stays until resumed
        self._deadman_at = 0.0
        self._moving_continuous = False
        self.last_motion_at = 0.0  # when the head last started moving (for vision)
        self.last_command_at = 0.0

    @property
    def moving(self) -> bool:
        return self._moving_continuous

    # -- state
    @property
    def capabilities(self) -> Capabilities:
        return self.driver.capabilities

    @property
    def connected(self) -> bool:
        return self.driver.connected

    def automatic_allowed(self) -> bool:
        return not self.manual_hold and self._clock() >= self.manual_until

    def resume_automatic(self):
        self.manual_hold = False
        self.manual_until = 0.0
        self._notify("override", {"camera": self.id, "active": False})

    def _start_override(self):
        cfg = self.config.get("tracking", {})
        policy = cfg.get("resume_policy", RESUME_DELAY)
        if policy == RESUME_MANUAL:
            self.manual_hold = True
        elif policy == RESUME_DELAY:
            self.manual_until = self._clock() + float(cfg.get("override_seconds", 15))
        else:
            self.manual_until = self._clock() + 0.5
        self._notify("override", {"camera": self.id, "active": True,
                                  "policy": policy})

    # -- lifecycle
    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._loop, name=f"octoptz-ptz-{self.id}",
                                        daemon=True)
        self._thread.start()
        self.submit("connect", {}, "event")

    def stop(self, timeout: float = 3.0):
        self._running = False
        self._queue.put((-1, 0, None))
        if self._thread:
            self._thread.join(timeout)
        try:
            if self.driver.connected:
                if self._moving_continuous:
                    self.driver.stop()
                self.driver.disconnect()
        except Exception as exc:  # noqa: BLE001 — shutdown must not raise
            self._logger.debug("Disconnect of %s failed: %s", self.id, redact(str(exc)))

    # -- submission
    def submit(self, op: str, args: Dict, source: str = "manual") -> Command:
        cmd = Command(op, args, source)
        prio = SOURCE_PRIORITY.get(source, MANUAL)
        with self._lock:
            if source == "auto":
                if self._pending_auto is not None:
                    self._pending_auto.error = RuntimeError("superseded")
                    self._pending_auto.done.set()
                self._pending_auto = cmd
            elif source == "manual":
                if self._pending_auto is not None:
                    self._pending_auto.error = RuntimeError("manual override")
                    self._pending_auto.done.set()
                    self._pending_auto = None
                if op not in ("connect", "position", "list_presets"):
                    self._start_override()
            self._seq += 1
            self._queue.put((prio, self._seq, cmd))
        return cmd

    def call(self, op: str, args: Optional[Dict] = None, source: str = "manual",
             timeout: float = 8.0):
        cmd = self.submit(op, args or {}, source)
        if not cmd.done.wait(timeout):
            raise DriverError("Camera did not respond in time")
        if cmd.error:
            raise cmd.error
        return cmd.result

    # -- worker
    def _loop(self):
        while self._running:
            try:
                _prio, _seq, cmd = self._queue.get(timeout=0.2)
            except queue.Empty:
                self._check_deadman()
                continue
            if cmd is None:
                break
            if cmd.done.is_set():  # superseded
                continue
            with self._lock:
                if cmd is self._pending_auto:
                    self._pending_auto = None
            if cmd.source == "auto" and not self.automatic_allowed():
                cmd.error = RuntimeError("manual override active")
                cmd.done.set()
                continue
            try:
                if cmd.op in MOTION_OPS:
                    self.last_motion_at = self._clock()
                cmd.result = self._execute(cmd)
                self.last_command_at = self._clock()
                self.last_error = None
            except CapabilityError as exc:
                cmd.error = exc
            except Exception as exc:  # noqa: BLE001 — a driver must not kill the thread
                cmd.error = exc
                self.last_error = redact(str(exc))
                self._logger.warning("PTZ %s on %s failed: %s", cmd.op, self.id, self.last_error)
                self._notify("error", {"camera": self.id, "op": cmd.op, "error": self.last_error})
            finally:
                cmd.done.set()
            self._check_deadman()

    def _check_deadman(self):
        if self._moving_continuous and self._deadman_at and self._clock() > self._deadman_at:
            self._moving_continuous = False
            self._deadman_at = 0.0
            try:
                self.driver.stop()
            except Exception as exc:  # noqa: BLE001
                self._logger.warning("Dead-man stop failed on %s: %s", self.id, redact(str(exc)))

    def _execute(self, cmd: Command):
        a = cmd.args
        d = self.driver
        cal = self.calibration
        if cmd.op == "connect":
            if d.connected:
                d.disconnect()
            caps = d.connect()
            self._notify("connected", {"camera": self.id, "capabilities": caps.to_dict()})
            return caps.to_dict()
        if not d.connected:
            raise DriverError("Camera control is not connected")
        if cmd.op == "continuous":
            pan, tilt = cal.to_driver(a.get("pan", 0.0), a.get("tilt", 0.0))
            pan, tilt = self._limit_continuous(pan, tilt)
            zoom = a.get("zoom", 0.0)
            if not pan and not tilt and not zoom:
                d.stop()
                self._moving_continuous = False
                return None
            d.move_continuous(pan, tilt, zoom)
            self._moving_continuous = True
            hold = float(a.get("deadman", 1.5 if cmd.source == "manual" else 0.0))
            self._deadman_at = self._clock() + hold if hold > 0 else 0.0
            return None
        if cmd.op == "stop":
            self._moving_continuous = False
            self._deadman_at = 0.0
            d.stop()
            return None
        if cmd.op == "absolute":
            pan, tilt, zoom = cal.clamp(a.get("pan"), a.get("tilt"), a.get("zoom"))
            pan, tilt = cal.to_driver(pan, tilt)
            d.move_absolute(pan, tilt, zoom, a.get("speed", 1.0))
            return None
        if cmd.op == "relative":
            pan, tilt = a.get("pan", 0.0), a.get("tilt", 0.0)
            zoom = a.get("zoom", 0.0)
            if d.capabilities.absolute and d.capabilities.position_feedback:
                # Enforce safe bounds by turning the step into an absolute move.
                cur = cal.from_driver(d.get_position())
                tp, tt, tz = cal.clamp(
                    None if cur.pan is None else cur.pan + pan,
                    None if cur.tilt is None else cur.tilt + tilt,
                    None if (cur.zoom is None or not zoom) else cur.zoom + zoom)
                tp, tt = cal.to_driver(tp, tt)
                d.move_absolute(tp, tt, tz, a.get("speed", 1.0))
            else:
                pan, tilt = cal.to_driver(pan, tilt)
                d.move_relative(pan, tilt, zoom, a.get("speed", 1.0))
            return None
        if cmd.op == "position":
            pos = cal.from_driver(d.get_position())
            self.last_position = pos
            return pos.to_dict()
        if cmd.op == "home":
            if cal.home:
                return self._execute(Command("absolute", cal.home, cmd.source))
            if hasattr(d, "home"):
                d.home()
                return None
            raise CapabilityError("home", self.id)
        if cmd.op == "overview":
            if not cal.overview:
                raise DriverError("No overview position has been set")
            if d.capabilities.absolute:
                return self._execute(Command("absolute", cal.overview, cmd.source))
            token = cal.overview.get("native_preset")
            if token is not None and d.capabilities.presets:
                d.goto_preset(token)
                return None
            raise CapabilityError("absolute", self.id)
        if cmd.op == "goto_preset":
            return self._goto_preset(a["preset"])
        if cmd.op == "save_preset":
            return self._save_preset(a)
        if cmd.op == "list_presets":
            return d.list_presets()
        if cmd.op == "microphone":
            d.set_microphone_enabled(bool(a.get("enabled")))
            return None
        raise DriverError(f"Unknown command {cmd.op}")

    def _limit_continuous(self, pan, tilt):
        """Zero any axis that would push past the safe bounds."""
        if not (self.capabilities.position_feedback and self.last_position):
            return pan, tilt
        cal = self.calibration
        pos = self.last_position
        upan, utilt = cal.to_driver(pan, tilt)  # back to user space
        if pos.pan is not None and ((upan > 0 and pos.pan >= cal.pan_max)
                                    or (upan < 0 and pos.pan <= cal.pan_min)):
            pan = 0.0
        if pos.tilt is not None and ((utilt > 0 and pos.tilt >= cal.tilt_max)
                                     or (utilt < 0 and pos.tilt <= cal.tilt_min)):
            tilt = 0.0
        return pan, tilt

    def _goto_preset(self, preset: Dict):
        if preset.get("native_token") is not None and self.capabilities.presets:
            self.driver.goto_preset(preset["native_token"])
            return None
        if self.capabilities.software_presets and preset.get("pan") is not None:
            return self._execute(Command("absolute", {
                "pan": preset.get("pan"), "tilt": preset.get("tilt"), "zoom": preset.get("zoom"),
                "speed": preset.get("speed", 1.0)}, "manual"))
        raise CapabilityError("presets", self.id)

    def _save_preset(self, args: Dict) -> Dict:
        caps = self.capabilities
        out = {"name": args.get("name", "Preset")}
        if caps.position_feedback:
            pos = self.calibration.from_driver(self.driver.get_position())
            out.update({"pan": pos.pan, "tilt": pos.tilt, "zoom": pos.zoom})
        if caps.presets:
            out["native_token"] = self.driver.set_preset(out["name"], args.get("native_token"))
        elif not caps.software_presets:
            raise CapabilityError("presets", self.id)
        return out

    def status(self) -> Dict:
        return {
            "id": self.id,
            "name": self.config.get("name", self.id),
            "enabled": self.config.get("enabled", True),
            "driver": self.driver.key,
            "driver_name": self.driver.name,
            "connected": self.connected,
            "capabilities": self.capabilities.to_dict(),
            "position": self.last_position.to_dict() if self.last_position else None,
            "manual_override": not self.automatic_allowed(),
            "last_error": self.last_error,
            "simulated": self.driver.key == "simulated",
        }


class CameraManager:
    def __init__(self, notify: Callable[[str, Dict], None], logger: Optional[logging.Logger] = None,
                 driver_factory: Optional[Callable] = None):
        self._notify = notify
        self._logger = logger or logging.getLogger("octoprint.plugins.octoptz.cameras")
        self._factory = driver_factory or self._default_factory
        self._cameras: Dict[str, Camera] = {}
        self._lock = threading.RLock()

    def _default_factory(self, cam_cfg: Dict) -> PTZDriver:
        control = dict(cam_cfg.get("control") or {})
        key = control.get("driver", "none")
        cls = DRIVERS.get(key)
        if cls is None:
            raise DriverError(f"Unknown PTZ driver '{key}'")
        return cls(cam_cfg["id"], control, self._logger.getChild(key))

    def load(self, camera_configs: List[Dict]):
        """(Re)build cameras from settings; unchanged cameras keep running."""
        wanted = {c["id"]: c for c in camera_configs if c.get("enabled", True) and c.get("id")}
        with self._lock:
            for cam_id in list(self._cameras):
                cam = self._cameras[cam_id]
                if cam_id not in wanted or wanted[cam_id] != cam.config:
                    cam.stop()
                    del self._cameras[cam_id]
            for cam_id, cfg in wanted.items():
                if cam_id in self._cameras:
                    continue
                try:
                    driver = self._factory(cfg)
                except DriverError as exc:
                    self._logger.error("Camera %s: %s", cam_id, exc)
                    continue
                cam = Camera(cfg, driver, self._notify, self._logger)
                self._cameras[cam_id] = cam
                cam.start()

    def get(self, cam_id: str) -> Camera:
        with self._lock:
            cam = self._cameras.get(cam_id)
        if cam is None:
            raise KeyError(cam_id)
        return cam

    def all(self) -> List[Camera]:
        with self._lock:
            return list(self._cameras.values())

    def shutdown(self):
        with self._lock:
            for cam in self._cameras.values():
                cam.stop()
            self._cameras.clear()
