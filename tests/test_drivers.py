import pytest

from octoprint_octoptz.camera.capabilities import (ZOOM_DIGITAL, ZOOM_OPTICAL, ZOOM_UNSPECIFIED,
                                                   Capabilities, CapabilityError)
from octoprint_octoptz.camera.drivers import DRIVERS, DriverError
from octoprint_octoptz.camera.drivers import visca as V
from octoprint_octoptz.camera.drivers.http import (GenericHttpDriver, parse_amcrest_caps,
                                                   parse_amcrest_status, render_template)
from octoprint_octoptz.camera.drivers.onvif import (build_envelope, parse_ptz_options,
                                                    password_digest)
from octoprint_octoptz.camera.drivers.simulated import SimulatedDriver
from octoprint_octoptz.camera.drivers.uvc import UvcDriver, parse_ctrls


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


# -- VISCA -------------------------------------------------------------------

def test_visca_pan_tilt_drive_bytes():
    # Sony reference: 81 01 06 01 VV WW 01 03 FF = pan left
    assert V.cmd_pan_tilt_drive(1, -1, 0, 0x10, 0x10).hex() == "8101060110100103ff"
    assert V.cmd_pan_tilt_drive(1, 1, 1, 0x18, 0x14).hex() == "8101060118140201ff"
    assert V.cmd_pan_tilt_stop(1).hex() == "8101060101010303ff"


def test_visca_speed_clamped():
    assert V.cmd_pan_tilt_drive(1, 1, 0, 99, 99)[4:6] == bytes([0x18, 0x14])
    assert V.cmd_pan_tilt_drive(1, 1, 0, 0, 0)[4:6] == bytes([1, 1])


def test_visca_absolute_negative_nibbles():
    cmd = V.cmd_pan_tilt_absolute(1, -1, 0x1234, 0x18, 0x14)
    assert cmd[:6].hex() == "810106021814"
    assert cmd[6:10] == bytes([0xF, 0xF, 0xF, 0xF])
    assert cmd[10:14] == bytes([1, 2, 3, 4])
    assert cmd[-1] == 0xFF


def test_visca_zoom_and_preset():
    assert V.cmd_zoom_drive(1, 1, 7).hex() == "8101040727ff"
    assert V.cmd_zoom_drive(1, -1, 2).hex() == "8101040732ff"
    assert V.cmd_zoom_stop(1).hex() == "8101040700ff"
    assert V.cmd_preset(1, "recall", 5).hex() == "8101043f0205ff"
    assert V.cmd_zoom_direct(2, 0x4000).hex() == "8201044704000000ff"


def test_visca_replies():
    assert V.parse_pan_tilt_reply(bytes.fromhex("9050" "0f0f0f0f" "00000100" "ff")) == (-1, 16)
    assert V.parse_zoom_reply(bytes.fromhex("905004000000ff")) == 0x4000
    assert V.classify_reply(bytes.fromhex("9041ff")) == "ack"
    assert V.classify_reply(bytes.fromhex("9051ff")) == "completion"
    assert V.classify_reply(bytes.fromhex("906002ff")) == "error"


def test_visca_bad_address():
    with pytest.raises(ValueError):
        V.header(8)


def test_sony_ip_framing_roundtrip():
    pkt = V.sony_ip_wrap(b"\x81\x01\x06\x04\xff", V.SONY_IP_COMMAND, 7)
    assert pkt[:8].hex() == "0100000500000007"
    assert V.sony_ip_unwrap(pkt) == b"\x81\x01\x06\x04\xff"


class ScriptedTransport(V.Transport):
    def __init__(self, replies):
        self.sent = []
        self.replies = list(replies)

    def send(self, payload, inquiry=False):
        self.sent.append(payload)

    def read_packet(self, timeout):
        if not self.replies:
            raise DriverError("timeout")
        return self.replies.pop(0)


def test_visca_driver_connect_and_absolute_mapping():
    t = ScriptedTransport([bytes.fromhex("9050" "00000000" "00000000" "ff")])
    d = V.ViscaDriver("cam", {"pan_min": -1000, "pan_max": 1000, "tilt_min": -500,
                              "tilt_max": 500, "zoom_max": 0}, transport=t)
    caps = d.connect()
    assert caps.position_feedback and caps.absolute and caps.zoom == "none"
    t.replies += [bytes.fromhex("9041ff")]
    d.move_absolute(pan=0.5, tilt=-1.0)
    cmd = t.sent[-1]
    assert V._signed16(V._from_nibbles(cmd[6:10])) == 500
    assert V._signed16(V._from_nibbles(cmd[10:14])) == -500


def test_visca_error_reply_raises():
    t = ScriptedTransport([bytes.fromhex("9050" "00000000" "00000000" "ff"),
                           bytes.fromhex("906041ff")])
    d = V.ViscaDriver("cam", {"zoom_max": 0}, transport=t)
    d.connect()
    with pytest.raises(DriverError, match="not executable"):
        d.move_continuous(pan=1.0)


# -- capabilities ---------------------------------------------------------------

def test_capability_error_for_unsupported_operation():
    d = DRIVERS["none"]("cam", {})
    d.connect()
    with pytest.raises(CapabilityError):
        d.move_continuous(pan=0.5)
    with pytest.raises(CapabilityError):
        d.stop()


def test_declared_capabilities_cannot_exceed_protocol():
    base = Capabilities(pan=True, tilt=False, zoom=ZOOM_UNSPECIFIED, continuous=True)
    out = base.merge_declared({"pan": False, "tilt": True, "zoom": ZOOM_OPTICAL})
    assert out.pan is False
    assert out.tilt is False  # protocol said no
    assert out.zoom == ZOOM_OPTICAL  # unspecified may be clarified by the user
    digital = Capabilities(zoom=ZOOM_DIGITAL).merge_declared({"zoom": ZOOM_OPTICAL})
    assert digital.zoom == ZOOM_DIGITAL  # known digital can never become optical


def test_capabilities_roundtrip():
    caps = SimulatedDriver("c", {}).connect()
    again = Capabilities.from_dict(caps.to_dict())
    assert again.to_dict() == caps.to_dict()
    assert caps.software_presets


# -- simulated -------------------------------------------------------------------------

def test_simulated_motion_has_finite_speed():
    clock = FakeClock()
    d = SimulatedDriver("sim", {"max_speed": 0.5}, clock=clock)
    d.connect()
    d.move_absolute(pan=1.0, tilt=0.0)
    clock.t = 1.0
    assert d.get_position().pan == pytest.approx(0.5)
    clock.t = 3.0
    assert d.get_position().pan == pytest.approx(1.0)
    d.move_continuous(pan=-1.0)
    clock.t = 4.0
    assert d.get_position().pan == pytest.approx(0.5)
    d.stop()
    clock.t = 10.0
    assert d.get_position().pan == pytest.approx(0.5)


# -- UVC -------------------------------------------------------------------------------

LIST_CTRLS = """
User Controls

                     brightness 0x00980900 (int)    : min=0 max=255 step=1 default=128 value=128
Camera Controls

                   pan_absolute 0x009a0908 (int)    : min=-36000 max=36000 step=3600 default=0 value=0
                  tilt_absolute 0x009a0909 (int)    : min=-36000 max=36000 step=3600 default=0 value=0
                  zoom_absolute 0x009a090d (int)    : min=100 max=500 step=1 default=100 value=100
"""


def test_uvc_parse_and_capabilities():
    ctrls = parse_ctrls(LIST_CTRLS)
    assert ctrls["pan_absolute"]["min"] == -36000
    calls = []

    def runner(args):
        calls.append(args)
        if "--list-ctrls" in args:
            return LIST_CTRLS
        if any(a.startswith("--get-ctrl") for a in args):
            return "pan_absolute: 18000\ntilt_absolute: -36000\nzoom_absolute: 300\n"
        return ""

    d = UvcDriver("usb", {"device": "/dev/video0"}, runner=runner)
    caps = d.connect()
    assert caps.pan and caps.tilt and caps.absolute and not caps.continuous
    assert caps.zoom == ZOOM_UNSPECIFIED
    d.move_absolute(pan=0.5, tilt=-1.0, zoom=1.0)
    assert calls[-1] == ["v4l2-ctl", "-d", "/dev/video0",
                         "--set-ctrl=pan_absolute=18000,tilt_absolute=-36000,zoom_absolute=500"]
    pos = d.get_position()
    assert pos.pan == pytest.approx(0.5) and pos.tilt == pytest.approx(-1.0)
    assert pos.zoom == pytest.approx(0.5)


def test_uvc_rejects_bad_device_path():
    d = UvcDriver("usb", {"device": "/dev/video0;rm -rf /"}, runner=lambda a: "")
    with pytest.raises(DriverError):
        d.connect()


# -- ONVIF --------------------------------------------------------------------------------

def test_onvif_password_digest_known_vector():
    # From the WS-Security UsernameToken profile reference example.
    import base64
    nonce = base64.b64decode("LKqI6G/AikKCQrN0zqZFlg==")
    assert password_digest("userpassword", nonce, "2010-09-16T07:50:45Z") == \
        "tuOSpGlFlIXsozq4HFNeeGeFLEI="


def test_onvif_envelope_escapes_username():
    env = build_envelope("<x/>", username="a<b", password="p", nonce=b"0" * 16)
    assert "a&lt;b" in env and "PasswordDigest" in env


OPTIONS_XML = """<?xml version="1.0"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
 xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" xmlns:tt="http://www.onvif.org/ver10/schema">
<s:Body><tptz:GetConfigurationOptionsResponse><tptz:PTZConfigurationOptions><tt:Spaces>
<tt:AbsolutePanTiltPositionSpace><tt:URI>x</tt:URI>
 <tt:XRange><tt:Min>-1</tt:Min><tt:Max>1</tt:Max></tt:XRange>
 <tt:YRange><tt:Min>-0.5</tt:Min><tt:Max>1</tt:Max></tt:YRange></tt:AbsolutePanTiltPositionSpace>
<tt:ContinuousPanTiltVelocitySpace><tt:URI>y</tt:URI></tt:ContinuousPanTiltVelocitySpace>
</tt:Spaces></tptz:PTZConfigurationOptions></tptz:GetConfigurationOptionsResponse></s:Body></s:Envelope>"""


def test_onvif_parse_options():
    import xml.etree.ElementTree as ET
    opts = parse_ptz_options(ET.fromstring(OPTIONS_XML))
    xr, yr = opts["absolute_pt"]
    assert (xr.minimum, yr.minimum, yr.maximum) == (-1, -0.5, 1)
    assert opts["continuous_pt"] and not opts["relative_pt"] and opts["absolute_zoom"] is None


# -- HTTP ----------------------------------------------------------------------------------

def test_http_template_rejects_unknown_fields_and_encodes():
    assert render_template("/ptz?p={pan}&n={name}", {"pan": 0.5, "name": "a b&c"}) == \
        "/ptz?p=0.5000&n=a%20b%26c"
    with pytest.raises(DriverError):
        render_template("/x?{__class__}", {})


def test_http_driver_refuses_absolute_urls():
    d = GenericHttpDriver("c", {"host": "cam.local", "templates": {
        "stop": {"path": "http://evil.example/stop"}}})
    d.connect()
    with pytest.raises(DriverError):
        d._do_stop()


def test_amcrest_parsers():
    caps = parse_amcrest_caps("caps.Pan=true\ncaps.Tile=true\ncaps.Zoom=false\ncaps.Preset=true\n")
    assert caps.pan and caps.tilt and caps.presets and not caps.has_zoom
    pos = parse_amcrest_status("status.Postion[0]=180\nstatus.Postion[1]=45\nstatus.Postion[2]=1\n")
    assert pos.pan == pytest.approx(0.0) and pos.tilt == pytest.approx(0.5) and pos.zoom == 0.0
