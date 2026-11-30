"""Wyze Cam Pan (v2/v3/v4, Pan Pro) through Docker Wyze Bridge.

Wyze publishes no local PTZ API. Docker Wyze Bridge (a separate project
the user runs themselves — OctoPTZ does not require or install Docker)
talks to the camera over Wyze's TUTK protocol and exposes:

* ``/api/<cam>/rotary_degree``  "h,v" — relative move in degrees
* ``/api/<cam>/rotary_action``  "left|right|up|down" — nudge
* ``/api/<cam>/ptz_position``   "v,h" — absolute, v 0-40°, h 0-350°
  (GET returns the current position)

Video comes from the bridge's RTSP/WebRTC/HLS output and is configured as
the camera's video source, independent of this control driver.

Cloud dependency: the bridge logs in to a Wyze account to obtain camera
credentials. Documented in docs/cameras/wyze.md.
"""

import urllib.parse
from typing import Optional

from ..capabilities import ZOOM_NONE, Capabilities, Range
from .base import DriverError, Position
from .http import _HttpBase

PAN_DEGREES = 350.0
TILT_DEGREES = 40.0


class WyzeBridgeDriver(_HttpBase):
    key = "wyze"
    name = "Wyze Cam Pan via Docker Wyze Bridge"
    config_schema = {
        "host": {"type": "string", "label": "Wyze Bridge host[:port]", "default": "localhost:5000"},
        "https": {"type": "boolean", "label": "Use HTTPS", "default": False},
        "camera_name": {"type": "string", "label": "Camera name in the bridge (URI form)"},
        "api_key": {"type": "string", "label": "Bridge API key (WB_API)", "secret": True},
    }

    def _cam(self) -> str:
        name = self.config.get("camera_name") or ""
        if not name or not all(c.isalnum() or c in "-_" for c in name):
            raise DriverError("Wyze Bridge camera name must be letters, digits, - or _")
        return name

    def _cmd(self, cmd: str, payload: Optional[str] = None):
        path = f"/api/{self._cam()}/{cmd}"
        query = {}
        if self.config.get("api_key"):
            query["api"] = self.config["api_key"]
        if query:
            path += "?" + urllib.parse.urlencode(query)
        r = self._request("POST" if payload is not None else "GET", path, payload, "text/plain")
        try:
            data = r.json()
        except ValueError as exc:
            raise DriverError("Wyze Bridge reply is not JSON") from exc
        if isinstance(data, dict) and data.get("status") == "error":
            raise DriverError(f"Wyze Bridge: {data.get('response') or data.get('error')}")
        return data

    def _do_connect(self) -> Capabilities:
        caps = Capabilities(pan=True, tilt=True, zoom=ZOOM_NONE, relative=True, absolute=True,
                            continuous=False, speed_control=False,
                            pan_range=Range(0, PAN_DEGREES), tilt_range=Range(0, TILT_DEGREES))
        try:
            self._do_get_position()
            caps.position_feedback = True
        except DriverError as exc:
            caps.position_feedback = False
            caps.absolute = False
            caps.notes.append(f"Position query failed: {exc}")
        caps.notes.append("Moves are discrete steps; Wyze has no continuous PTZ")
        return caps

    def _do_get_position(self) -> Position:
        data = self._cmd("ptz_position")
        resp = data.get("response", data) if isinstance(data, dict) else data
        if isinstance(resp, str) and "," in resp:
            v, h = (int(x) for x in resp.split(",")[:2])
        elif isinstance(resp, dict) and "horizontal" in resp:
            v, h = int(resp["vertical"]), int(resp["horizontal"])
        else:
            raise DriverError("Unexpected ptz_position reply")
        return Position(h / PAN_DEGREES * 2.0 - 1.0, v / TILT_DEGREES * 2.0 - 1.0, None)

    def _do_move_absolute(self, pan, tilt, zoom, speed):
        if pan is None or tilt is None:
            cur = self._do_get_position()
            pan = cur.pan if pan is None else pan
            tilt = cur.tilt if tilt is None else tilt
        h = int(round((pan + 1.0) / 2.0 * PAN_DEGREES))
        v = int(round((tilt + 1.0) / 2.0 * TILT_DEGREES))
        self._cmd("ptz_position", f"{v},{h}")

    def _do_move_relative(self, pan, tilt, zoom, speed):
        h = int(round(pan / 2.0 * PAN_DEGREES))
        v = int(round(tilt / 2.0 * TILT_DEGREES))
        if h or v:
            self._cmd("rotary_degree", f"{h},{v}")

    def _do_stop(self):
        # Discrete moves finish on their own; nothing to cancel.
        return None
