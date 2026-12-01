"""HTTP/HTTPS and REST PTZ drivers.

* ``GenericHttpDriver`` — user-defined request templates for any camera
  with an HTTP control API. Capabilities are declared by the user because
  an arbitrary HTTP API cannot be probed.
* ``AmcrestDriver`` — Amcrest/Dahua ``/cgi-bin/ptz.cgi`` (digest auth).
* ``ReolinkDriver`` — Reolink ``/api.cgi`` JSON API (token login).

Template values are always numbers or validated preset tokens that are
URL-encoded before substitution, and requests only ever go to the host the
user configured for this camera.
"""

import json
import string
import time
import urllib.parse
from typing import Dict, List, Optional

import requests

from ..capabilities import ZOOM_NONE, ZOOM_UNSPECIFIED, Capabilities
from .base import DriverError, Position, PTZDriver

ALLOWED_FIELDS = {"pan", "tilt", "zoom", "speed", "preset", "pan_dir", "tilt_dir", "zoom_dir",
                  "speed_int", "name"}


class _SafeFormatter(string.Formatter):
    def get_value(self, key, args, kwargs):
        if key not in ALLOWED_FIELDS:
            raise DriverError(f"Template field '{key}' is not allowed")
        return kwargs.get(key, "")


def render_template(template: str, values: Dict, url_encode: bool = True) -> str:
    clean = {}
    for k, v in values.items():
        text = f"{v:.4f}" if isinstance(v, float) else str(v)
        clean[k] = urllib.parse.quote(text, safe="") if url_encode else json.dumps(text)[1:-1]
    return _SafeFormatter().format(template, **clean)


class _HttpBase(PTZDriver):
    timeout = 3.0

    def __init__(self, camera_id, config, logger=None, session: Optional[requests.Session] = None):
        super().__init__(camera_id, config, logger)
        self._session = session or requests.Session()

    @property
    def base_url(self) -> str:
        host = self.config.get("host")
        if not host:
            raise DriverError("Camera host is not configured")
        scheme = "https" if self.config.get("https") else "http"
        port = self.config.get("port")
        return f"{scheme}://{host}:{int(port)}" if port else f"{scheme}://{host}"

    def _auth(self):
        kind = self.config.get("auth", "none")
        user, pw = self.config.get("username") or "", self.config.get("password") or ""
        if kind == "basic":
            return requests.auth.HTTPBasicAuth(user, pw), {}
        if kind == "digest":
            return requests.auth.HTTPDigestAuth(user, pw), {}
        if kind == "bearer":
            return None, {"Authorization": f"Bearer {self.config.get('token', '')}"}
        return None, {}

    def _request(self, method: str, path: str, body: Optional[str] = None,
                 content_type: str = "application/json") -> requests.Response:
        if path.startswith(("http://", "https://", "//")):
            raise DriverError("Templates must be paths on the configured host")
        if not path.startswith("/"):
            path = "/" + path
        auth, headers = self._auth()
        if body is not None:
            headers["Content-Type"] = content_type
        try:
            r = self._session.request(method.upper(), self.base_url + path, data=body,
                                      headers=headers, auth=auth, timeout=self.timeout,
                                      verify=bool(self.config.get("verify_tls", True)),
                                      allow_redirects=False)
        except requests.RequestException as exc:
            raise DriverError(f"HTTP request failed: {exc.__class__.__name__}") from exc
        if r.status_code >= 400:
            raise DriverError(f"Camera returned HTTP {r.status_code}")
        return r


class GenericHttpDriver(_HttpBase):
    key = "http"
    name = "Generic HTTP/HTTPS/REST"
    needs_declared_capabilities = True
    config_schema = {
        "host": {"type": "string", "label": "Camera host[:port]"},
        "https": {"type": "boolean", "label": "Use HTTPS", "default": False},
        "verify_tls": {"type": "boolean", "label": "Verify TLS certificate", "default": True},
        "auth": {"type": "select", "label": "Authentication",
                 "options": ["none", "basic", "digest", "bearer"], "default": "none"},
        "username": {"type": "string", "label": "Username"},
        "password": {"type": "string", "label": "Password", "secret": True},
        "token": {"type": "string", "label": "Bearer token", "secret": True},
        "templates": {"type": "templates", "label": "Request templates"},
    }

    # templates: {action: {"method": "GET", "path": "/ptz?pan={pan}", "body": "..."}}
    ACTIONS = ("continuous", "stop", "absolute", "relative", "goto_preset", "set_preset",
               "position")

    def _template(self, action: str) -> Optional[Dict]:
        return (self.config.get("templates") or {}).get(action)

    def _send(self, action: str, **values) -> requests.Response:
        tpl = self._template(action)
        if not tpl or not tpl.get("path"):
            raise DriverError(f"No HTTP template configured for '{action}'")
        path = render_template(tpl["path"], values, url_encode=True)
        body = tpl.get("body")
        if body:
            body = render_template(body, values, url_encode=False)
        return self._request(tpl.get("method", "GET"), path, body,
                             tpl.get("content_type", "application/json"))

    def _do_connect(self) -> Capabilities:
        has = lambda a: self._template(a) is not None  # noqa: E731
        # The upper bound of what templates make possible; the user's declared
        # capabilities (required for this driver) narrow it down.
        return Capabilities(
            pan=has("continuous") or has("absolute") or has("relative"),
            tilt=has("continuous") or has("absolute") or has("relative"),
            zoom=ZOOM_UNSPECIFIED,
            absolute=has("absolute"), relative=has("relative"), continuous=has("continuous"),
            speed_control=True, position_feedback=has("position"),
            presets=has("goto_preset"), audio=True,
        )

    def _dirs(self, pan=0.0, tilt=0.0, zoom=0.0):
        sign = lambda v: (v > 0) - (v < 0)  # noqa: E731
        return {"pan_dir": sign(pan), "tilt_dir": sign(tilt), "zoom_dir": sign(zoom)}

    def _do_move_continuous(self, pan, tilt, zoom):
        speed = max(abs(pan), abs(tilt), abs(zoom))
        self._send("continuous", pan=pan, tilt=tilt, zoom=zoom, speed=speed,
                   speed_int=int(round(speed * 100)), **self._dirs(pan, tilt, zoom))

    def _do_stop(self):
        self._send("stop")

    def _do_move_absolute(self, pan, tilt, zoom, speed):
        self._send("absolute", pan=pan if pan is not None else "", tilt=tilt if tilt is not None else "",
                   zoom=zoom if zoom is not None else "", speed=speed,
                   speed_int=int(round(speed * 100)))

    def _do_move_relative(self, pan, tilt, zoom, speed):
        self._send("relative", pan=pan, tilt=tilt, zoom=zoom, speed=speed,
                   speed_int=int(round(speed * 100)), **self._dirs(pan, tilt, zoom))

    def _do_get_position(self) -> Position:
        r = self._send("position")
        tpl = self._template("position")
        try:
            data = r.json()
        except ValueError as exc:
            raise DriverError("Position reply is not JSON") from exc

        def pick(path):
            if not path:
                return None
            cur = data
            for part in str(path).split("."):
                cur = cur[int(part)] if isinstance(cur, list) else cur.get(part)
            return float(cur)

        try:
            return Position(pick(tpl.get("pan_field")), pick(tpl.get("tilt_field")),
                            pick(tpl.get("zoom_field")))
        except (AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise DriverError("Position fields not found in reply") from exc

    def _do_list_presets(self):
        return []

    def _do_goto_preset(self, token):
        self._send("goto_preset", preset=_preset_token(token))

    def _do_set_preset(self, name, token):
        token = _preset_token(token or "1")
        self._send("set_preset", preset=token, name=name)
        return token


def _preset_token(token) -> str:
    token = str(token)
    if not token.isalnum() or len(token) > 32:
        raise DriverError("Preset token must be alphanumeric")
    return token


class AmcrestDriver(_HttpBase):
    """Amcrest / Dahua CGI PTZ (``/cgi-bin/ptz.cgi``)."""

    key = "amcrest"
    name = "Amcrest / Dahua HTTP API"
    config_schema = {
        "host": {"type": "string", "label": "Camera host[:port]"},
        "https": {"type": "boolean", "label": "Use HTTPS", "default": False},
        "verify_tls": {"type": "boolean", "label": "Verify TLS certificate", "default": False},
        "username": {"type": "string", "label": "Username", "default": "admin"},
        "password": {"type": "string", "label": "Password", "secret": True},
        "channel": {"type": "number", "label": "Channel", "default": 0},
    }

    def _auth(self):
        return requests.auth.HTTPDigestAuth(self.config.get("username") or "admin",
                                            self.config.get("password") or ""), {}

    def _ptz(self, action: str, code: str, arg1=0, arg2=0, arg3=0):
        q = urllib.parse.urlencode({"action": action, "channel": int(self.config.get("channel", 0)),
                                    "code": code, "arg1": arg1, "arg2": arg2, "arg3": arg3})
        return self._request("GET", f"/cgi-bin/ptz.cgi?{q}")

    def _do_connect(self) -> Capabilities:
        q = urllib.parse.urlencode({"action": "getCurrentProtocolCaps",
                                    "channel": int(self.config.get("channel", 0))})
        text = self._request("GET", f"/cgi-bin/ptz.cgi?{q}").text
        caps = parse_amcrest_caps(text)
        self._last_codes = []
        return caps

    def _do_move_continuous(self, pan, tilt, zoom):
        self._do_stop()
        speed = max(1, min(8, int(round(max(abs(pan), abs(tilt)) * 8))))
        codes = []
        if pan and tilt:
            codes.append(("Right" if pan > 0 else "Left") + ("Up" if tilt > 0 else "Down"))
        elif pan:
            codes.append("Right" if pan > 0 else "Left")
        elif tilt:
            codes.append("Up" if tilt > 0 else "Down")
        if zoom:
            codes.append("ZoomTele" if zoom > 0 else "ZoomWide")
        for code in codes:
            if len(code) > 5 and code not in ("ZoomTele", "ZoomWide"):
                self._ptz("start", code, speed, speed, 0)
            else:
                self._ptz("start", code, 0, speed, 0)
        self._last_codes = codes

    def _do_stop(self):
        for code in getattr(self, "_last_codes", []) or ["Left"]:
            self._ptz("stop", code, 0, 0, 0)
        self._last_codes = []

    def _do_get_position(self) -> Position:
        q = urllib.parse.urlencode({"action": "getStatus",
                                    "channel": int(self.config.get("channel", 0))})
        text = self._request("GET", f"/cgi-bin/ptz.cgi?{q}").text
        return parse_amcrest_status(text)

    def _do_move_absolute(self, pan, tilt, zoom, speed):
        # PositionABS: arg1 pan degrees 0-360, arg2 tilt degrees, arg3 zoom 1-128
        if pan is None or tilt is None:
            cur = self._do_get_position()
            pan = cur.pan if pan is None else pan
            tilt = cur.tilt if tilt is None else tilt
        self._ptz("start", "PositionABS", round((pan + 1.0) * 180.0, 1),
                  round(tilt * 90.0, 1), int(round(1 + (zoom or 0.0) * 127)))

    def _do_list_presets(self):
        return []

    def _do_goto_preset(self, token):
        self._ptz("start", "GotoPreset", 0, int(_preset_token(token)), 0)

    def _do_set_preset(self, name, token):
        token = _preset_token(token or "1")
        self._ptz("start", "SetPreset", 0, int(token), 0)
        return token

    def _do_remove_preset(self, token):
        self._ptz("start", "ClearPreset", 0, int(_preset_token(token)), 0)


def _kv_lines(text: str) -> Dict[str, str]:
    out = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def parse_amcrest_caps(text: str) -> Capabilities:
    kv = _kv_lines(text)
    flag = lambda k: kv.get(f"caps.{k}", "false").lower() == "true"  # noqa: E731
    pan, tilt, zoom = flag("Pan"), flag("Tile") or flag("Tilt"), flag("Zoom")
    caps = Capabilities(pan=pan, tilt=tilt, zoom=ZOOM_UNSPECIFIED if zoom else ZOOM_NONE,
                        continuous=pan or tilt, speed_control=pan or tilt,
                        presets=flag("Preset"), absolute=flag("AbsolutePosition")
                        or "caps.PtzMotionRange.HorizontalAngle[0]" in kv)
    caps.position_feedback = caps.absolute
    return caps


def parse_amcrest_status(text: str) -> Position:
    kv = _kv_lines(text)

    # Amcrest firmware spells it "Postion"; accept both.
    def val(i):
        for key in (f"status.Postion[{i}]", f"status.Position[{i}]"):
            if key in kv:
                return float(kv[key])
        return None
    pan, tilt, zoom = val(0), val(1), val(2)
    if pan is None:
        raise DriverError("Camera did not report its position")
    return Position(pan / 180.0 - 1.0, None if tilt is None else tilt / 90.0,
                    None if zoom is None else max(0.0, min(1.0, (zoom - 1) / 127.0)))


class ReolinkDriver(_HttpBase):
    """Reolink JSON API (``/api.cgi``) with token login."""

    key = "reolink"
    name = "Reolink HTTP API"
    config_schema = {
        "host": {"type": "string", "label": "Camera host[:port]"},
        "https": {"type": "boolean", "label": "Use HTTPS", "default": True},
        "verify_tls": {"type": "boolean", "label": "Verify TLS certificate", "default": False},
        "username": {"type": "string", "label": "Username", "default": "admin"},
        "password": {"type": "string", "label": "Password", "secret": True},
        "channel": {"type": "number", "label": "Channel", "default": 0},
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._token: Optional[str] = None
        self._token_expiry = 0.0

    def _api(self, cmd: str, param: Dict, login: bool = False) -> List:
        if not login and (not self._token or time.monotonic() > self._token_expiry):
            self._login()
        query = {"cmd": cmd}
        if not login:
            query["token"] = self._token
        body = json.dumps([{"cmd": cmd, "action": 0, "param": param}])
        r = self._request("POST", "/api.cgi?" + urllib.parse.urlencode(query), body)
        try:
            data = r.json()
        except ValueError as exc:
            raise DriverError("Reolink reply is not JSON") from exc
        if not data or data[0].get("code") != 0:
            detail = (data[0].get("error") or {}).get("detail") if data else "empty reply"
            raise DriverError(f"Reolink {cmd} failed: {detail}")
        return data

    def _login(self):
        data = self._api("Login", {"User": {"userName": self.config.get("username") or "admin",
                                            "password": self.config.get("password") or ""}},
                         login=True)
        token = data[0]["value"]["Token"]
        self._token = token["name"]
        self._token_expiry = time.monotonic() + max(60, int(token.get("leaseTime", 3600)) - 60)

    def _ctrl(self, op: str, speed: int = 32, preset: Optional[int] = None):
        param = {"channel": int(self.config.get("channel", 0)), "op": op, "speed": speed}
        if preset is not None:
            param["id"] = preset
        self._api("PtzCtrl", param)

    def _do_connect(self) -> Capabilities:
        self._login()
        caps = Capabilities(pan=True, tilt=True, continuous=True, speed_control=True,
                            zoom=ZOOM_UNSPECIFIED, presets=True)
        caps.notes.append("Reolink API exposes no capability query; pan/tilt assumed. "
                          "Untick unsupported features in the camera settings.")
        return caps

    def _do_move_continuous(self, pan, tilt, zoom):
        speed = max(1, min(64, int(round(max(abs(pan), abs(tilt), abs(zoom)) * 64))))
        if pan and tilt:
            op = ("Right" if pan > 0 else "Left") + ("Up" if tilt > 0 else "Down")
        elif pan:
            op = "Right" if pan > 0 else "Left"
        elif tilt:
            op = "Up" if tilt > 0 else "Down"
        elif zoom:
            op = "ZoomInc" if zoom > 0 else "ZoomDec"
        else:
            op = "Stop"
        self._ctrl(op, speed)

    def _do_stop(self):
        self._ctrl("Stop")

    def _do_list_presets(self):
        data = self._api("GetPtzPreset", {"channel": int(self.config.get("channel", 0))})
        presets = data[0].get("value", {}).get("PtzPreset", [])
        return [{"token": str(p["id"]), "name": p.get("name", "")}
                for p in presets if p.get("enable")]

    def _do_goto_preset(self, token):
        self._ctrl("ToPos", 32, int(_preset_token(token)))

    def _do_set_preset(self, name, token):
        token = _preset_token(token or "1")
        self._api("SetPtzPreset", {"PtzPreset": {"channel": int(self.config.get("channel", 0)),
                                                 "enable": 1, "id": int(token), "name": name}})
        return token
