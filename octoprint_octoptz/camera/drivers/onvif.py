"""ONVIF Profile S PTZ driver using plain SOAP over HTTP.

Implemented directly on ``requests`` + ``xml.etree`` instead of a WSDL
toolkit: it keeps the dependency footprint small on a Raspberry Pi and lets
us control timeouts so a slow camera never stalls OctoPrint.

Authentication uses WS-Security UsernameToken with PasswordDigest, with the
camera's clock offset taken from GetSystemDateAndTime (many cameras reject
tokens when their clock drifts). HTTP digest auth is used as a fallback.
"""

import base64
import datetime
import hashlib
import os
import time
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

import requests

from ..capabilities import ZOOM_NONE, ZOOM_UNSPECIFIED, Capabilities, Range
from .base import DriverError, Position, PTZDriver

NS = {
    "s": "http://www.w3.org/2003/05/soap-envelope",
    "tds": "http://www.onvif.org/ver10/device/wsdl",
    "trt": "http://www.onvif.org/ver10/media/wsdl",
    "tptz": "http://www.onvif.org/ver20/ptz/wsdl",
    "tt": "http://www.onvif.org/ver10/schema",
}

WSSE_NS = ("http://docs.oasis-open.org/wss/2004/01/"
           "oasis-200401-wss-wssecurity-secext-1.0.xsd")
WSU_NS = ("http://docs.oasis-open.org/wss/2004/01/"
          "oasis-200401-wss-wssecurity-utility-1.0.xsd")
PW_DIGEST = ("http://docs.oasis-open.org/wss/2004/01/"
             "oasis-200401-wss-username-token-profile-1.0#PasswordDigest")


def password_digest(password: str, nonce: bytes, created: str) -> str:
    sha = hashlib.sha1(nonce + created.encode("utf-8") + password.encode("utf-8")).digest()
    return base64.b64encode(sha).decode("ascii")


def _xml_escape(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def build_envelope(body: str, username: Optional[str] = None, password: Optional[str] = None,
                   clock_offset: float = 0.0, nonce: Optional[bytes] = None) -> str:
    security = ""
    if username:
        nonce = nonce or os.urandom(16)
        created = (datetime.datetime.now(datetime.timezone.utc)
                   + datetime.timedelta(seconds=clock_offset)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        security = (
            f'<s:Header><wsse:Security xmlns:wsse="{WSSE_NS}" xmlns:wsu="{WSU_NS}" '
            's:mustUnderstand="1"><wsse:UsernameToken>'
            f"<wsse:Username>{_xml_escape(username)}</wsse:Username>"
            f'<wsse:Password Type="{PW_DIGEST}">'
            f"{password_digest(password or '', nonce, created)}</wsse:Password>"
            f"<wsse:Nonce>{base64.b64encode(nonce).decode('ascii')}</wsse:Nonce>"
            f"<wsu:Created>{created}</wsu:Created>"
            "</wsse:UsernameToken></wsse:Security></s:Header>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<s:Envelope xmlns:s="{NS["s"]}" xmlns:tds="{NS["tds"]}" xmlns:trt="{NS["trt"]}" '
        f'xmlns:tptz="{NS["tptz"]}" xmlns:tt="{NS["tt"]}">'
        f"{security}<s:Body>{body}</s:Body></s:Envelope>"
    )


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def find_all(root: ET.Element, name: str) -> List[ET.Element]:
    return [el for el in root.iter() if _local(el.tag) == name]


def find_first(root: ET.Element, name: str) -> Optional[ET.Element]:
    for el in root.iter():
        if _local(el.tag) == name:
            return el
    return None


def child(el: Optional[ET.Element], name: str) -> Optional[ET.Element]:
    if el is None:
        return None
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def parse_range(el: Optional[ET.Element]) -> Optional[Range]:
    if el is None:
        return None
    mn, mx = child(el, "Min"), child(el, "Max")
    if mn is None or mx is None:
        return None
    return Range(float(mn.text), float(mx.text))


def parse_ptz_options(root: ET.Element) -> Dict:
    """Parse GetConfigurationOptionsResponse into a capability summary."""
    spaces = find_first(root, "Spaces")
    out = {"absolute_pt": None, "absolute_zoom": None, "relative_pt": False,
           "relative_zoom": False, "continuous_pt": False, "continuous_zoom": False}
    if spaces is None:
        return out
    for el in spaces:
        name = _local(el.tag)
        if name == "AbsolutePanTiltPositionSpace":
            out["absolute_pt"] = (parse_range(child(el, "XRange")),
                                  parse_range(child(el, "YRange")))
        elif name == "AbsoluteZoomPositionSpace":
            out["absolute_zoom"] = parse_range(child(el, "XRange"))
        elif name == "RelativePanTiltTranslationSpace":
            out["relative_pt"] = True
        elif name == "RelativeZoomTranslationSpace":
            out["relative_zoom"] = True
        elif name == "ContinuousPanTiltVelocitySpace":
            out["continuous_pt"] = True
        elif name == "ContinuousZoomVelocitySpace":
            out["continuous_zoom"] = True
    return out


class OnvifDriver(PTZDriver):
    key = "onvif"
    name = "ONVIF PTZ"
    config_schema = {
        "host": {"type": "string", "label": "Camera host or IP"},
        "port": {"type": "number", "label": "ONVIF HTTP port", "default": 80},
        "username": {"type": "string", "label": "Username"},
        "password": {"type": "string", "label": "Password", "secret": True},
        "profile_token": {"type": "string", "label": "Media profile token (blank = first)"},
        "https": {"type": "boolean", "label": "Use HTTPS", "default": False},
        "verify_tls": {"type": "boolean", "label": "Verify TLS certificate", "default": True},
    }

    timeout = 4.0

    def __init__(self, camera_id, config, logger=None, session: Optional[requests.Session] = None):
        super().__init__(camera_id, config, logger)
        self._session = session or requests.Session()
        self._clock_offset = 0.0
        self._ptz_url: Optional[str] = None
        self._media_url: Optional[str] = None
        self._profile: Optional[str] = None
        self._pt_space = None
        self._zoom_space = None

    # -- transport
    @property
    def device_url(self) -> str:
        scheme = "https" if self.config.get("https") else "http"
        port = int(self.config.get("port") or (443 if scheme == "https" else 80))
        return f"{scheme}://{self.config.get('host')}:{port}/onvif/device_service"

    def _call(self, url: str, body: str, auth: bool = True) -> ET.Element:
        user = self.config.get("username") if auth else None
        envelope = build_envelope(body, user, self.config.get("password"), self._clock_offset)
        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
        try:
            r = self._session.post(url, data=envelope.encode("utf-8"), headers=headers,
                                   timeout=self.timeout,
                                   verify=bool(self.config.get("verify_tls", True)))
            if r.status_code == 401 and user:
                r = self._session.post(
                    url, data=build_envelope(body).encode("utf-8"), headers=headers,
                    timeout=self.timeout, verify=bool(self.config.get("verify_tls", True)),
                    auth=requests.auth.HTTPDigestAuth(user, self.config.get("password") or ""))
        except requests.RequestException as exc:
            raise DriverError(f"ONVIF request failed: {exc.__class__.__name__}") from exc
        try:
            root = ET.fromstring(r.content)
        except ET.ParseError as exc:
            raise DriverError(f"ONVIF reply is not XML (HTTP {r.status_code})") from exc
        fault = find_first(root, "Fault")
        if fault is not None:
            reason = find_first(fault, "Text")
            raise DriverError(f"ONVIF fault: {reason.text if reason is not None else 'unknown'}")
        if r.status_code >= 400:
            raise DriverError(f"ONVIF HTTP {r.status_code}")
        return root

    def _sync_clock(self):
        try:
            root = self._call(self.device_url, "<tds:GetSystemDateAndTime/>", auth=False)
            utc = find_first(root, "UTCDateTime")
            date, tm = child(utc, "Date"), child(utc, "Time")
            cam = datetime.datetime(
                int(child(date, "Year").text), int(child(date, "Month").text),
                int(child(date, "Day").text), int(child(tm, "Hour").text),
                int(child(tm, "Minute").text), int(child(tm, "Second").text),
                tzinfo=datetime.timezone.utc)
            self._clock_offset = (cam - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        except (DriverError, AttributeError, TypeError, ValueError):
            self._clock_offset = 0.0

    # -- lifecycle
    def _do_connect(self) -> Capabilities:
        if not self.config.get("host"):
            raise DriverError("ONVIF host is not configured")
        self._sync_clock()
        root = self._call(self.device_url,
                          '<tds:GetCapabilities><tds:Category>All</tds:Category></tds:GetCapabilities>')
        ptz = find_first(root, "PTZ")
        media = find_first(root, "Media")
        self._ptz_url = child(ptz, "XAddr").text if child(ptz, "XAddr") is not None else None
        self._media_url = child(media, "XAddr").text if child(media, "XAddr") is not None else None
        caps = Capabilities(multiple_streams=False)
        if not self._media_url:
            raise DriverError("Camera exposes no ONVIF media service")
        profiles = self._call(self._media_url, "<trt:GetProfiles/>")
        prof_els = find_all(profiles, "Profiles")
        caps.multiple_streams = len(prof_els) > 1
        wanted = self.config.get("profile_token")
        chosen = None
        for p in prof_els:
            if not wanted or p.get("token") == wanted:
                chosen = p
                break
        if chosen is None:
            raise DriverError("ONVIF media profile not found")
        self._profile = chosen.get("token")
        if find_first(chosen, "AudioEncoderConfiguration") is not None:
            caps.audio = True
        ptz_conf = find_first(chosen, "PTZConfiguration")
        if not self._ptz_url or ptz_conf is None:
            caps.notes.append("Camera reports no ONVIF PTZ service for this profile")
            return caps
        opts = parse_ptz_options(self._call(
            self._ptz_url,
            "<tptz:GetConfigurationOptions><tptz:ConfigurationToken>"
            f"{_xml_escape(ptz_conf.get('token'))}</tptz:ConfigurationToken>"
            "</tptz:GetConfigurationOptions>"))
        if opts["absolute_pt"]:
            caps.absolute = True
            caps.pan_range, caps.tilt_range = opts["absolute_pt"]
        caps.relative = opts["relative_pt"]
        caps.continuous = opts["continuous_pt"]
        caps.pan = caps.tilt = bool(opts["absolute_pt"] or opts["relative_pt"] or opts["continuous_pt"])
        if opts["absolute_zoom"] or opts["continuous_zoom"] or opts["relative_zoom"]:
            # ONVIF does not say whether zoom is optical or digital. It stays
            # "unspecified" until the user declares it in the camera settings.
            caps.zoom = ZOOM_UNSPECIFIED
            caps.zoom_range = opts["absolute_zoom"]
            caps.notes.append("ONVIF does not report whether zoom is optical or digital")
        else:
            caps.zoom = ZOOM_NONE
        caps.speed_control = caps.continuous
        try:
            self._status()
            caps.position_feedback = True
        except DriverError:
            caps.position_feedback = False
        try:
            self._call(self._ptz_url, f"<tptz:GetPresets><tptz:ProfileToken>"
                       f"{_xml_escape(self._profile)}</tptz:ProfileToken></tptz:GetPresets>")
            caps.presets = True
        except DriverError:
            caps.presets = False
        return caps

    def get_stream_uri(self) -> Optional[str]:
        root = self._call(
            self._media_url,
            "<trt:GetStreamUri><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream>"
            "<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>"
            f"<trt:ProfileToken>{_xml_escape(self._profile)}</trt:ProfileToken></trt:GetStreamUri>")
        uri = find_first(root, "Uri")
        return uri.text if uri is not None else None

    # -- helpers
    def _profile_xml(self) -> str:
        return f"<tptz:ProfileToken>{_xml_escape(self._profile)}</tptz:ProfileToken>"

    def _vector(self, tag: str, pan, tilt, zoom) -> str:
        parts = ""
        if pan is not None or tilt is not None:
            parts += f'<tt:PanTilt x="{float(pan or 0):.4f}" y="{float(tilt or 0):.4f}"/>'
        if zoom is not None and self.capabilities.has_zoom:
            parts += f'<tt:Zoom x="{float(zoom):.4f}"/>'
        return f"<tptz:{tag}>{parts}</tptz:{tag}>"

    def _scale(self, value, rng: Optional[Range]):
        if value is None or rng is None:
            return value
        return rng.minimum + (value + 1.0) / 2.0 * (rng.maximum - rng.minimum)

    def _unscale(self, value, rng: Optional[Range]):
        if value is None or rng is None or rng.maximum == rng.minimum:
            return value
        return (value - rng.minimum) / (rng.maximum - rng.minimum) * 2.0 - 1.0

    def _status(self) -> ET.Element:
        return self._call(self._ptz_url, f"<tptz:GetStatus>{self._profile_xml()}</tptz:GetStatus>")

    # -- movement
    def _do_move_absolute(self, pan, tilt, zoom, speed):
        if (pan is None) != (tilt is None):
            current = self._do_get_position()
            pan = current.pan if pan is None else pan
            tilt = current.tilt if tilt is None else tilt
        body = (f"<tptz:AbsoluteMove>{self._profile_xml()}"
                + self._vector("Position", self._scale(pan, self.capabilities.pan_range),
                               self._scale(tilt, self.capabilities.tilt_range), zoom)
                + self._vector("Speed", speed if pan is not None else None,
                               speed if tilt is not None else None,
                               speed if zoom is not None else None)
                + "</tptz:AbsoluteMove>")
        self._call(self._ptz_url, body)

    def _do_move_relative(self, pan, tilt, zoom, speed):
        body = (f"<tptz:RelativeMove>{self._profile_xml()}"
                + self._vector("Translation", pan, tilt, zoom if zoom else None)
                + self._vector("Speed", speed, speed, speed if zoom else None)
                + "</tptz:RelativeMove>")
        self._call(self._ptz_url, body)

    def _do_move_continuous(self, pan, tilt, zoom):
        body = (f"<tptz:ContinuousMove>{self._profile_xml()}"
                + self._vector("Velocity", pan, tilt, zoom)
                + "</tptz:ContinuousMove>")
        self._call(self._ptz_url, body)

    def _do_stop(self):
        self._call(self._ptz_url,
                   f"<tptz:Stop>{self._profile_xml()}<tptz:PanTilt>true</tptz:PanTilt>"
                   "<tptz:Zoom>true</tptz:Zoom></tptz:Stop>")

    def _do_get_position(self) -> Position:
        root = self._status()
        pos = find_first(root, "Position")
        pt, zm = child(pos, "PanTilt"), child(pos, "Zoom")
        if pt is None:
            raise DriverError("Camera did not report its position")
        return Position(
            self._unscale(float(pt.get("x")), self.capabilities.pan_range),
            self._unscale(float(pt.get("y")), self.capabilities.tilt_range),
            float(zm.get("x")) if zm is not None else None)

    # -- presets
    def _do_list_presets(self):
        root = self._call(self._ptz_url,
                          f"<tptz:GetPresets>{self._profile_xml()}</tptz:GetPresets>")
        out = []
        for p in find_all(root, "Preset"):
            name = child(p, "Name")
            out.append({"token": p.get("token"), "name": name.text if name is not None else ""})
        return out

    def _do_goto_preset(self, token):
        self._call(self._ptz_url,
                   f"<tptz:GotoPreset>{self._profile_xml()}<tptz:PresetToken>"
                   f"{_xml_escape(token)}</tptz:PresetToken></tptz:GotoPreset>")

    def _do_set_preset(self, name, token):
        tok = f"<tptz:PresetToken>{_xml_escape(token)}</tptz:PresetToken>" if token else ""
        root = self._call(self._ptz_url,
                          f"<tptz:SetPreset>{self._profile_xml()}<tptz:PresetName>"
                          f"{_xml_escape(name)}</tptz:PresetName>{tok}</tptz:SetPreset>")
        el = find_first(root, "PresetToken")
        return el.text if el is not None else (token or "")

    def _do_remove_preset(self, token):
        self._call(self._ptz_url,
                   f"<tptz:RemovePreset>{self._profile_xml()}<tptz:PresetToken>"
                   f"{_xml_escape(token)}</tptz:PresetToken></tptz:RemovePreset>")

    def home(self):
        self._call(self._ptz_url,
                   f"<tptz:GotoHomePosition>{self._profile_xml()}</tptz:GotoHomePosition>")


def ws_discovery(timeout: float = 2.0) -> List[Dict]:
    """Find ONVIF devices on the local network with a WS-Discovery probe."""
    import socket
    import uuid

    probe = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        f"<e:Header><w:MessageID>uuid:{uuid.uuid4()}</w:MessageID>"
        "<w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>"
        "<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>"
        "</e:Header><e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types>"
        "</d:Probe></e:Body></e:Envelope>"
    ).encode("utf-8")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.settimeout(0.3)
    found: Dict[str, Dict] = {}
    try:
        sock.sendto(probe, ("239.255.255.250", 3702))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            try:
                root = ET.fromstring(data)
            except ET.ParseError:
                continue
            xaddrs = find_first(root, "XAddrs")
            scopes = find_first(root, "Scopes")
            found[addr[0]] = {
                "host": addr[0],
                "xaddrs": (xaddrs.text or "").split() if xaddrs is not None else [],
                "scopes": (scopes.text or "").split() if scopes is not None else [],
                "driver": "onvif",
            }
    finally:
        sock.close()
    return list(found.values())
