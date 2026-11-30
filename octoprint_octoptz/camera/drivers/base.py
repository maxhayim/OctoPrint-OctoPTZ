"""PTZ driver interface.

All drivers speak one normalised coordinate system so the tracking engine
never needs to know which protocol is underneath:

* pan, tilt:  -1.0 … +1.0  (absolute: full mechanical range; +pan = right,
  +tilt = up after the user's direction calibration is applied)
* zoom:        0.0 … 1.0   (0 = widest)
* velocities: -1.0 … +1.0  (fraction of the camera's maximum speed)

A driver that cannot perform an operation raises ``CapabilityError``; it
never silently ignores a command.
"""

import logging
import threading
from typing import Dict, List, Optional

from ..capabilities import Capabilities, CapabilityError


class DriverError(Exception):
    """A command reached the driver but the camera rejected it or failed."""


class Position:
    __slots__ = ("pan", "tilt", "zoom")

    def __init__(self, pan: Optional[float] = None, tilt: Optional[float] = None,
                 zoom: Optional[float] = None):
        self.pan = pan
        self.tilt = tilt
        self.zoom = zoom

    def to_dict(self) -> Dict:
        return {"pan": self.pan, "tilt": self.tilt, "zoom": self.zoom}

    def __repr__(self):
        return f"Position(pan={self.pan}, tilt={self.tilt}, zoom={self.zoom})"


def clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


class PTZDriver:
    """Base class. Subclasses override the ``_do_*`` hooks they support."""

    #: unique key used in camera configs
    key = "base"
    #: human readable name
    name = "Base"
    #: config fields the UI should ask for (name -> {type, label, secret, default})
    config_schema: Dict[str, Dict] = {}
    #: True when the protocol cannot report capabilities and the user must
    #: declare them (e.g. generic HTTP)
    needs_declared_capabilities = False

    def __init__(self, camera_id: str, config: Dict, logger: Optional[logging.Logger] = None):
        self.camera_id = camera_id
        self.config = dict(config or {})
        self.logger = logger or logging.getLogger(f"octoprint.plugins.octoptz.driver.{self.key}")
        self.capabilities = Capabilities()
        self.connected = False
        self._lock = threading.RLock()

    # -- lifecycle ---------------------------------------------------------

    def connect(self) -> Capabilities:
        with self._lock:
            self.capabilities = self._do_connect()
            declared = self.config.get("declared_capabilities")
            if declared:
                self.capabilities = self.capabilities.merge_declared(declared)
            self.connected = True
            return self.capabilities

    def disconnect(self) -> None:
        with self._lock:
            try:
                self._do_disconnect()
            finally:
                self.connected = False

    # -- movement ----------------------------------------------------------

    def move_absolute(self, pan: Optional[float] = None, tilt: Optional[float] = None,
                      zoom: Optional[float] = None, speed: float = 1.0) -> None:
        self._require("absolute")
        if pan is not None:
            self._require("pan")
        if tilt is not None:
            self._require("tilt")
        if zoom is not None:
            self._require_zoom()
        with self._lock:
            self._do_move_absolute(
                None if pan is None else clamp(pan),
                None if tilt is None else clamp(tilt),
                None if zoom is None else clamp(zoom, 0.0, 1.0),
                clamp(speed, 0.0, 1.0),
            )

    def move_relative(self, pan: float = 0.0, tilt: float = 0.0, zoom: float = 0.0,
                      speed: float = 1.0) -> None:
        self._require("relative")
        if pan:
            self._require("pan")
        if tilt:
            self._require("tilt")
        if zoom:
            self._require_zoom()
        with self._lock:
            self._do_move_relative(clamp(pan, -2, 2), clamp(tilt, -2, 2),
                                   clamp(zoom), clamp(speed, 0.0, 1.0))

    def move_continuous(self, pan: float = 0.0, tilt: float = 0.0, zoom: float = 0.0) -> None:
        self._require("continuous")
        if pan:
            self._require("pan")
        if tilt:
            self._require("tilt")
        if zoom:
            self._require_zoom()
        with self._lock:
            self._do_move_continuous(clamp(pan), clamp(tilt), clamp(zoom))

    def stop(self) -> None:
        if not self.capabilities.can_move and not self.capabilities.has_zoom:
            raise CapabilityError("movement", self.camera_id)
        with self._lock:
            self._do_stop()

    def get_position(self) -> Position:
        self._require("position_feedback")
        with self._lock:
            return self._do_get_position()

    # -- presets -------------------------------------------------------------

    def list_presets(self) -> List[Dict]:
        self._require("presets")
        with self._lock:
            return self._do_list_presets()

    def goto_preset(self, token: str) -> None:
        self._require("presets")
        with self._lock:
            self._do_goto_preset(str(token))

    def set_preset(self, name: str, token: Optional[str] = None) -> str:
        self._require("presets")
        with self._lock:
            return self._do_set_preset(name, token)

    def remove_preset(self, token: str) -> None:
        self._require("presets")
        with self._lock:
            self._do_remove_preset(str(token))

    # -- audio ----------------------------------------------------------------

    def set_microphone_enabled(self, enabled: bool) -> None:
        """Turn the camera microphone itself on/off (not playback muting)."""
        raise CapabilityError("microphone_control", self.camera_id)

    # -- info -----------------------------------------------------------------

    def info(self) -> Dict:
        return {"driver": self.key, "name": self.name, "connected": self.connected,
                "capabilities": self.capabilities.to_dict()}

    # -- helpers ----------------------------------------------------------------

    def _require(self, capability: str) -> None:
        if not getattr(self.capabilities, capability, False):
            raise CapabilityError(capability, self.camera_id)

    def _require_zoom(self) -> None:
        if not self.capabilities.has_zoom:
            raise CapabilityError("zoom", self.camera_id)

    # -- hooks to override ----------------------------------------------------------

    def _do_connect(self) -> Capabilities:
        raise NotImplementedError

    def _do_disconnect(self) -> None:
        pass

    def _do_move_absolute(self, pan, tilt, zoom, speed) -> None:
        raise CapabilityError("absolute", self.camera_id)

    def _do_move_relative(self, pan, tilt, zoom, speed) -> None:
        raise CapabilityError("relative", self.camera_id)

    def _do_move_continuous(self, pan, tilt, zoom) -> None:
        raise CapabilityError("continuous", self.camera_id)

    def _do_stop(self) -> None:
        raise CapabilityError("stop", self.camera_id)

    def _do_get_position(self) -> Position:
        raise CapabilityError("position_feedback", self.camera_id)

    def _do_list_presets(self) -> List[Dict]:
        raise CapabilityError("presets", self.camera_id)

    def _do_goto_preset(self, token: str) -> None:
        raise CapabilityError("presets", self.camera_id)

    def _do_set_preset(self, name: str, token: Optional[str]) -> str:
        raise CapabilityError("presets", self.camera_id)

    def _do_remove_preset(self, token: str) -> None:
        raise CapabilityError("presets", self.camera_id)
