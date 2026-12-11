"""Unit tests for the remaining drivers (Reolink, MQTT, Wyze Bridge), the
MediaMTX config generator, FFmpeg ingest commands, stream access policy,
output URLs, settings validation/import, recording storage and automation."""

import json
import os
import threading
import time

import pytest

from octoprint_octoptz.camera.capabilities import CapabilityError
from octoprint_octoptz.camera.drivers.base import DriverError
from octoprint_octoptz.camera.drivers.http import ReolinkDriver
from octoprint_octoptz.camera.drivers.mqtt import MqttDriver
from octoprint_octoptz.camera.drivers.wyze import WyzeBridgeDriver
from octoprint_octoptz.automation import Automation
from octoprint_octoptz.recording.store import RecordingStore
from octoprint_octoptz.security import ValidationError
from octoprint_octoptz.settings import (export_config, import_config, normalise_camera,
                                        validate_camera)
from octoprint_octoptz.streaming import mediamtx as mtx
from octoprint_octoptz.streaming.access import (AccessPolicy, hash_token, mint_session_token,
                                                new_stream_token)
from octoprint_octoptz.streaming.ingestion import (build_ffmpeg_ingest, choose_encoder,
                                                   mediamtx_source)
from octoprint_octoptz.streaming.redistribution import build_outputs


# --------------------------------------------------------------------- fakes
class FakeResponse:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status

    def json(self):
        if isinstance(self._data, (bytes, str)):
            raise ValueError("not json")
        return self._data


class FakeSession:
    """Records requests; replies from a callable(method, url, body)."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def request(self, method, url, data=None, **kw):
        self.calls.append({"method": method, "url": url, "body": data, **kw})
        return FakeResponse(self.reply(method, url, data))


class FakeMqtt:
    def __init__(self):
        self.published = []
        self.subscribed = []

    def publish(self, topic, payload, qos=0):
        self.published.append((topic, payload, qos))
        return type("Info", (), {"rc": 0})()

    def subscribe(self, topic):
        self.subscribed.append(topic)


# --------------------------------------------------------------------- Reolink
def reolink_reply(method, url, body):
    cmd = json.loads(body)[0]["cmd"]
    if cmd == "Login":
        return [{"cmd": "Login", "code": 0, "value": {"Token": {"name": "tok123", "leaseTime": 3600}}}]
    if cmd == "GetPtzPreset":
        return [{"cmd": cmd, "code": 0, "value": {"PtzPreset": [
            {"id": 1, "name": "Bed", "enable": 1}, {"id": 2, "name": "", "enable": 0}]}}]
    return [{"cmd": cmd, "code": 0, "value": {"rspCode": 200}}]


def test_reolink_login_continuous_and_presets():
    s = FakeSession(reolink_reply)
    d = ReolinkDriver("c", {"host": "10.0.0.9", "password": "pw"}, session=s)
    caps = d.connect()
    assert caps.continuous and caps.presets
    assert "cmd=Login" in s.calls[0]["url"] and "token" not in s.calls[0]["url"]
    d.move_continuous(pan=-0.5, tilt=0.5)
    body = json.loads(s.calls[-1]["body"])[0]
    assert "token=tok123" in s.calls[-1]["url"]
    assert body["cmd"] == "PtzCtrl" and body["param"]["op"] == "LeftUp"
    assert body["param"]["speed"] == 32
    d.stop()
    assert json.loads(s.calls[-1]["body"])[0]["param"]["op"] == "Stop"
    assert d.list_presets() == [{"token": "1", "name": "Bed"}]
    d.goto_preset("1")
    p = json.loads(s.calls[-1]["body"])[0]["param"]
    assert p["op"] == "ToPos" and p["id"] == 1
    with pytest.raises(DriverError):
        d.goto_preset("1; rm")
    assert all(c["allow_redirects"] is False for c in s.calls)


def test_reolink_error_code_raises():
    def reply(method, url, body):
        cmd = json.loads(body)[0]["cmd"]
        if cmd == "Login":
            return reolink_reply(method, url, body)
        return [{"cmd": cmd, "code": 1, "error": {"detail": "not support"}}]

    d = ReolinkDriver("c", {"host": "h"}, session=FakeSession(reply))
    d.connect()
    with pytest.raises(DriverError, match="not support"):
        d.move_continuous(pan=1)


# --------------------------------------------------------------------- MQTT
def test_mqtt_templates_and_state():
    client = FakeMqtt()
    cfg = {"state_topic": "ptz/state", "templates": {
        "continuous": {"topic": "ptz/move", "payload": '{{"p": {pan}, "t": {tilt}, "s": {speed_int}}}'},
        "stop": {"topic": "ptz/stop", "payload": "1"},
        "absolute": {"topic": "ptz/abs", "payload": "{pan},{tilt}", "qos": 1}}}
    d = MqttDriver("c", {**cfg, "declared_capabilities": {"pan": True, "tilt": True}},
                   client=client)
    caps = d.connect()
    assert client.subscribed == ["ptz/state"]
    assert caps.continuous and caps.absolute and not caps.relative and caps.position_feedback
    d.move_continuous(pan=0.5, tilt=-0.25)
    assert client.published[-1] == ("ptz/move", '{"p": 0.5000, "t": -0.2500, "s": 50}', 0)
    d.move_absolute(pan=0.1, tilt=0.2)
    assert client.published[-1] == ("ptz/abs", "0.1000,0.2000", 1)
    with pytest.raises(CapabilityError):
        d.move_relative(pan=0.1)
    msg = type("M", (), {"payload": b'{"pan": 0.3, "tilt": -0.1}'})()
    d._on_message(None, None, msg)
    pos = d.get_position()
    assert (pos.pan, pos.tilt, pos.zoom) == (0.3, -0.1, None)


def test_mqtt_rejects_wildcard_topics():
    d = MqttDriver("c", {"templates": {"stop": {"topic": "ptz/#"}, "continuous": {"topic": "x"}}},
                   client=FakeMqtt())
    d.connect()
    with pytest.raises(DriverError, match="wildcard"):
        d.stop()


# --------------------------------------------------------------------- Wyze
def test_wyze_bridge_position_and_moves():
    state = {"pos": "20,175"}

    def reply(method, url, body):
        if "ptz_position" in url and method == "GET":
            return {"status": "success", "response": state["pos"]}
        return {"status": "success", "response": "ok"}

    s = FakeSession(reply)
    d = WyzeBridgeDriver("c", {"host": "bridge:5000", "camera_name": "pan-cam", "api_key": "k"},
                         session=s)
    caps = d.connect()
    assert caps.absolute and caps.position_feedback and not caps.continuous and not caps.has_zoom
    pos = d.get_position()
    assert pos.pan == pytest.approx(0.0) and pos.tilt == pytest.approx(0.0)
    assert "api=k" in s.calls[-1]["url"]
    d.move_absolute(pan=1.0, tilt=-1.0)
    assert s.calls[-1]["method"] == "POST" and s.calls[-1]["body"] == "0,350"  # "v,h"
    d.move_relative(pan=0.2, tilt=0.0)
    assert "/api/pan-cam/rotary_degree" in s.calls[-1]["url"] and s.calls[-1]["body"] == "35,0"
    with pytest.raises(CapabilityError):
        d.move_continuous(pan=1)


def test_wyze_bad_camera_name_and_error_reply():
    d = WyzeBridgeDriver("c", {"host": "b", "camera_name": "../x"},
                         session=FakeSession(lambda *a: {}))
    with pytest.raises(DriverError):
        d._cam()
    d = WyzeBridgeDriver("c", {"host": "b", "camera_name": "cam"},
                         session=FakeSession(lambda *a: {"status": "error", "response": "offline"}))
    caps = d.connect()  # position failure → no absolute, still connects
    assert not caps.absolute and not caps.position_feedback
    assert any("offline" in n for n in caps.notes)


# --------------------------------------------------------------------- MediaMTX config
AUTH = {"internal_password": "ipw", "read_password": "rpw", "publish_password": "ppw"}


def test_build_config_sources_variants_forwards(tmp_path):
    cams = [
        {"id": "rt", "video": {"type": "rtsp", "url": "rtsp://10.0.0.5/s", "username": "u",
                               "password": "p@ss", "rtsp_transport": "tcp"},
         "outputs": {"record": True, "forward": [
             {"enabled": True, "url": "rtmp://a.rtmp.youtube.com/live2", "stream_key": "KEY", "audio": True},
             {"enabled": True, "url": "rtmp://live.twitch.tv/app", "stream_key": "TW", "audio": False},
             {"enabled": False, "url": "rtmp://x/y"}]}},
        {"id": "usb", "video": {"type": "usb", "device": "/dev/video0"}, "outputs": {}},
        {"id": "wr", "video": {"type": "webrtc", "url": "https://cam/whep"}},
        {"id": "off", "enabled": False, "video": {"type": "push"}},
    ]
    cfg = mtx.build_config({"auth": AUTH}, cams, "http://127.0.0.1:5000/plugin/octoptz/media_auth",
                           "/usr/bin/ffmpeg", str(tmp_path))
    p = cfg["paths"]
    assert cfg["rtspAddress"] == "127.0.0.1:8554" and cfg["apiAddress"] == "127.0.0.1:9997"
    assert cfg["authMethod"] == "http"
    assert p["rt"]["source"] == "rtsp://u:p%40ss@10.0.0.5/s" and p["rt"]["rtspTransport"] == "tcp"
    assert p["rt"]["record"] and p["rt"]["recordFormat"] == "fmp4"
    assert p["rt"]["forward"] == [{"dest": "rtmp://a.rtmp.youtube.com/live2#KEY"}]
    # video-only publish target goes out from the -video variant, kept running
    assert p["rt-video"]["forward"] == [{"dest": "rtmp://live.twitch.tv/app#TW"}]
    assert "runOnInit" in p["rt-video"] and "runOnDemand" not in p["rt-video"]
    assert "-an" in p["rt-video"]["runOnInit"]
    assert "libopus" in p["rt-opus"]["runOnDemand"]
    assert p["usb"]["source"] == "publisher" and p["usb"]["alwaysAvailable"] is True
    assert p["wr"]["source"] == "wheps://cam/whep"
    assert "off" not in p and "off-video" not in p


def test_build_config_lan_tls_and_lists(tmp_path):
    s = {"auth": AUTH, "bind_address": "::", "tls": {"cert": "/c.pem", "key": "/k.pem"},
         "protocols": {"rtsps": True, "https_media": True},
         "webrtc_additional_hosts": "192.168.1.5, octopi.local", "ice_servers": "stun:s:3478"}
    cfg = mtx.build_config(s, [], "http://x", None, str(tmp_path))
    assert cfg["rtspAddress"] == "[::]:8554"
    assert cfg["rtspEncryption"] == "optional" and cfg["rtmpEncryption"] == "no"
    assert cfg["webrtcEncryption"] is True and cfg["hlsServerCert"] == "/c.pem"
    assert cfg["webrtcAdditionalHosts"] == ["192.168.1.5", "octopi.local"]
    assert cfg["webrtcICEServers2"] == [{"url": "stun:s:3478"}]
    assert cfg["apiAddress"] == "127.0.0.1:9997"  # API never leaves localhost


def test_write_config_is_private(tmp_path):
    path = tmp_path / "mediamtx.yml"
    mtx.write_config({"a": 1}, str(path))
    assert (os.stat(path).st_mode & 0o777) == 0o600


def test_platform_asset_names():
    assert mtx.platform_asset("v1.21.4", "aarch64", "linux").endswith("linux_arm64.tar.gz")
    assert mtx.platform_asset("v1.21.4", "armv7l", "linux").endswith("linux_armv7.tar.gz")
    assert mtx.platform_asset("v1.21.4", "x86_64", "linux").endswith("linux_amd64.tar.gz")


# --------------------------------------------------------------------- ingest
def test_ffmpeg_ingest_commands():
    prof = {"fps": 15, "bitrate_kbps": 2000, "x264_preset": "veryfast"}
    argv, env = build_ffmpeg_ingest("ffmpeg", {"video": {"type": "mjpeg", "url": "http://cam/v",
                                                         "username": "u", "password": "p"}},
                                    "rtsp://octoptz:x@127.0.0.1:8554/c", "libx264", prof)
    assert "http://u:p@cam/v" in argv and "-an" in argv and argv[-1].endswith("/c")
    assert argv[argv.index("-g") + 1] == "15"
    argv, env = build_ffmpeg_ingest("ffmpeg", {"video": {"type": "jpeg", "url": "http://cam/s.jpg",
                                                         "password": "secret"}},
                                    "rtsp://x/c", "libx264", prof)
    assert "secret" not in " ".join(argv) and env["OCTOPTZ_SNAPSHOT_PASSWORD"] == "secret"
    with pytest.raises(ValidationError):
        build_ffmpeg_ingest("ffmpeg", {"video": {"type": "usb", "device": "/etc/passwd"}},
                            "rtsp://x/c", "libx264", prof)
    with pytest.raises(ValidationError):
        build_ffmpeg_ingest("ffmpeg", {"video": {"type": "usb", "device": "/dev/video0"},
                                       "audio": {"enabled": True, "device": "hw:1;rm"}},
                            "rtsp://x/c", "libx264", prof)


def test_choose_encoder_and_sources():
    assert choose_encoder(["libx264", "h264_v4l2m2m"]) == "h264_v4l2m2m"
    with pytest.raises(ValidationError):
        choose_encoder(["libx264"], "h264_nvenc")
    assert mediamtx_source({"type": "push"}) == "publisher"
    assert mediamtx_source({"type": "usb"}) is None
    with pytest.raises(ValidationError):
        mediamtx_source({"type": "rtsp", "url": "file:///etc/passwd"})


# --------------------------------------------------------------------- access
def test_access_policy_decisions():
    tok, rec = new_stream_token("obs", ["cam1"])
    assert rec["hash"] == hash_token(tok) and tok not in json.dumps(rec)
    pol = AccessPolicy({"auth": {**AUTH, "session_secret": "s", "tokens": [rec]}})
    ok = pol.check_mediamtx
    assert ok({"user": "octoptz", "password": "ipw", "action": "api"})
    assert not ok({"user": "viewer", "password": "rpw", "action": "api"})
    assert ok({"user": "publisher", "password": "ppw", "action": "publish", "path": "cam1"})
    assert not ok({"user": "viewer", "password": "rpw", "action": "publish", "path": "cam1"})
    assert ok({"user": "viewer", "password": "rpw", "action": "read", "path": "cam1"})
    assert not ok({"user": "viewer", "password": "wrong", "action": "read", "path": "cam1"})
    assert ok({"user": "token", "password": tok, "action": "read", "path": "cam1-video"})
    assert not ok({"user": "token", "password": tok, "action": "read", "path": "cam2"})
    assert ok({"action": "read", "path": "cam1", "query": f"token={tok}"})
    sess = mint_session_token("s", "admin", ["cam2"], ttl=60)
    assert ok({"action": "read", "path": "cam2", "token": sess})
    assert not ok({"action": "read", "path": "cam1", "token": sess})
    expired = mint_session_token("s", "admin", [], ttl=-1)
    assert not ok({"action": "read", "path": "cam1", "token": expired})
    open_pol = AccessPolicy({"auth": {**AUTH, "mode": "open_read"}})
    assert open_pol.check_mediamtx({"action": "read", "path": "x"})
    assert not open_pol.check_mediamtx({"action": "publish", "path": "x"})


# --------------------------------------------------------------------- outputs
def test_outputs_mask_password_unless_revealed():
    s = {"protocols": {"rtsps": True, "hls_classic": True}}
    masked = build_outputs("cam", s, "octopi.local", "http://octopi.local/plugin/octoptz",
                           {"user": "viewer", "password": "rpw"}, "optz_tok")
    urls = " ".join(o["url"] for o in masked)
    assert "rpw" not in urls and "optz_tok" not in urls and "<password>" in urls
    shown = build_outputs("cam", s, "octopi.local", "http://octopi.local/plugin/octoptz",
                          {"user": "viewer", "password": "rpw"}, "optz_tok", reveal=True)
    by = {o["label"]: o["url"] for o in shown}
    assert by["RTSP"] == "rtsp://viewer:rpw@octopi.local:8554/cam"
    assert by["SRT"] == "srt://octopi.local:8890?streamid=read:cam:viewer:rpw"
    assert by["MJPEG"].endswith("/stream/cam/mjpeg?token=optz_tok")
    assert "RTSPS" in by and "HLS (MPEG-TS, legacy players)" in by
    v6 = build_outputs("cam", {}, "fd00::5", "http://x")
    assert any(o["url"].startswith("rtsp://viewer:<password>@[fd00::5]:8554") for o in v6)


# --------------------------------------------------------------------- settings
def test_validate_and_normalise_camera():
    assert validate_camera({"id": "cam1", "video": {"type": "rtsp", "url": "rtsp://10.0.0.5/s"},
                            "control": {"driver": "onvif"}}) == []
    assert validate_camera({"id": "cam1-video"})  # reserved suffix
    assert validate_camera({"id": "../etc"})
    problems = validate_camera({"id": "c", "video": {"type": "rtsp", "url": "http://169.254.169.254/"},
                                "control": {"driver": "nope"}})
    assert any("Video URL" in p for p in problems) and any("nope" in p for p in problems)
    cam = normalise_camera({"id": "c"})
    assert cam["control"]["driver"] == "none" and "tracking" in cam


def test_export_import_keeps_secrets():
    current = {"streaming": {"auth": {**AUTH, "tokens": [{"hash": "h"}]}},
               "cameras": [{"id": "c", "video": {"type": "rtsp", "url": "rtsp://h/s",
                                                 "password": "campw"}}]}
    exp = export_config(current)
    text = json.dumps(exp)
    assert "campw" not in text and "rpw" not in text and '"tokens"' not in text
    exp["settings"]["cameras"][0]["name"] = "Renamed"
    merged = import_config(current, exp)
    assert merged["cameras"][0]["video"]["password"] == "campw"
    assert merged["cameras"][0]["name"] == "Renamed"
    assert merged["streaming"]["auth"]["read_password"] == "rpw"
    with pytest.raises(ValidationError):
        import_config(current, {"something": 1})


# --------------------------------------------------------------------- recordings
def test_recording_store_paths_and_limit(tmp_path):
    store = RecordingStore(str(tmp_path / "rec"))
    a = store.save_snapshot("cam", b"\xff\xd8a" * 100)
    time.sleep(0.01)
    os.utime(os.path.join(store.root, a), (1, 1))  # make it the oldest
    b = store.save_snapshot("cam", b"\xff\xd8b" * 100)
    (tmp_path / "secret.mp4").write_bytes(b"x")
    assert store.resolve(a)
    assert store.resolve("../secret.mp4") is None
    assert store.resolve("/etc/passwd") is None
    assert store.resolve("cam/snapshots/../../../secret.mp4") is None
    assert len(store.list("cam")) == 2
    assert store.enforce_limit(350) == 1
    assert [r["path"] for r in store.list()] == [b]


# --------------------------------------------------------------------- automation
def test_automation_runs_actions_in_order_and_survives_failures():
    done = threading.Event()
    calls = []

    def boom(cam, action):
        calls.append(("boom", cam))
        raise RuntimeError("camera offline")

    def track(cam, action):
        calls.append(("track", cam, action.get("mode")))
        done.set()

    auto = Automation({"overview": boom, "start_tracking": track}, lambda: ["a", "b"],
                      lambda: "b", __import__("logging").getLogger("t"))
    auto.update({"PrintStarted": [{"action": "overview", "camera": "*"},
                                  {"action": "start_tracking", "mode": "follow_print"},
                                  {"action": "send_gcode"}]})  # unknown action dropped
    auto.on_event("PrintStarted")
    assert done.wait(5)
    auto.stop()
    assert calls == [("boom", "a"), ("boom", "b"), ("track", "b", "follow_print")]
    assert [h["ok"] for h in auto.history] == [False, False, True]


def test_supervisor_drops_ffmpeg_pixel_format_noise():
    from octoprint_octoptz.workers.supervisor import _NOISE

    assert _NOISE.search("[swscaler @ 0x55c0] deprecated pixel format used, make sure you did set range correctly")
    assert not _NOISE.search("Connection refused")


def test_mediamtx_install_offline_fails_gracefully(tmp_path):
    import pytest
    import requests

    from octoprint_octoptz.streaming import mediamtx

    class Offline:
        def get(self, *a, **k):
            raise requests.ConnectionError("network unreachable")

    with pytest.raises(RuntimeError, match="Could not download MediaMTX"):
        mediamtx.install_mediamtx(str(tmp_path), session=Offline())
    assert not any(tmp_path.iterdir())


def test_printer_model_rejects_unknown_architecture():
    import pytest

    from octoprint_octoptz.tracking.calibration import ARCHITECTURES, PrinterCameraModel

    for arch in ARCHITECTURES:
        assert PrinterCameraModel(arch).architecture == arch
    with pytest.raises(ValueError):
        PrinterCameraModel("scara")


def test_storage_limit_removes_oldest_recordings(tmp_path):
    import logging
    import os
    import time

    from octoprint_octoptz.plugin import OctoPTZPlugin
    from octoprint_octoptz.recording.store import RecordingStore

    store = RecordingStore(str(tmp_path))
    cam = tmp_path / "printer1"
    cam.mkdir()
    for i in range(3):
        f = cam / f"2026-12-0{i + 1}.mp4"
        f.write_bytes(b"x" * 1024 * 1024)
        os.utime(f, (time.time() - 1000 + i, time.time() - 1000 + i))

    class FakeSettings:
        def get(self, path):
            assert path == ["streaming", "recording"]
            return {"max_storage_gb": 2.5 / 1024}  # 2.5 MB

    plugin = OctoPTZPlugin()
    plugin.recordings = store
    plugin._settings = FakeSettings()
    plugin._logger = logging.getLogger("test")
    plugin._enforce_storage_limit()
    left = sorted(p.name for p in cam.iterdir())
    assert left == ["2026-12-02.mp4", "2026-12-03.mp4"]
