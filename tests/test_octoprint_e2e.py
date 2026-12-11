"""End-to-end: a real OctoPrint server with OctoPTZ installed.

Uses OctoPrint's bundled virtual printer, the simulated PTZ head and an
FFmpeg test pattern pushed into OctoPTZ. Covers plugin lifecycle,
settings masking, permissions, streaming endpoints (Tornado routes), PTZ
API, tracking via the vision worker, G-code telemetry, print-event
automation, the webcam provider, and that a print still completes.
"""

import os
import shutil
import signal
import socket
import subprocess
import time

import pytest
import requests
import yaml

pytestmark = pytest.mark.integration

need = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("mediamtx") and shutil.which("octoprint")),
    reason="octoprint, ffmpeg and mediamtx required")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


GCODE = "\n".join(
    ["G28", "G90", "M83", "G1 Z0.2 F3000"]
    + [f"G1 X{20 + (i % 10) * 5} Y{20 + (i // 10) * 2} E0.5 F6000" for i in range(60)]
    + ["G1 Z0.4"] + [f"G1 X{60 - (i % 10) * 4} Y{30 + (i // 10)} E0.4 F6000" for i in range(40)]
    + ["M400"]) + "\n"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    base = tmp_path_factory.mktemp("octoprint")
    port = free_port()
    ports = {k: free_port() for k in ("rtsp", "rtsps", "rtmp", "rtmps", "hls", "webrtc",
                                       "webrtc_udp", "srt", "api")}
    config = {
        "server": {"firstRun": False, "onlineCheck": {"enabled": False},
                   "pluginBlacklist": {"enabled": False}},
        "devel": {"virtualPrinter": {"enabled": True}},
        "plugins": {
            "virtual_printer": {"enabled": True, "okAfterResend": False, "throttle": 0.005},
            "softwareupdate": {"check_overlay_url": "", "cache_ttl": 99999},
            "announcements": {"enabled_channels": []},
            "tracking": {"enabled": False},
            "octoptz": {
                "streaming": {"ports": ports, "mediamtx_path": shutil.which("mediamtx"),
                              "performance_profile": "low",
                              "auth": {"internal_password": "int-pw", "read_password": "read-pw",
                                       "publish_password": "pub-pw", "session_secret": "sess"}},
                "tracking_defaults": {"fps": 4, "confidence_threshold": 0.3},
                "events": {"PrintStarted": [{"action": "start_tracking", "mode": "follow_printhead"}],
                           "PrintDone": [{"action": "stop_tracking"}]},
                "cameras": [{
                    "id": "printer1", "name": "Printer 1",
                    "video": {"type": "push"},
                    "control": {"driver": "simulated", "max_speed": 2.0},
                    "calibration": {"overview": {"pan": 0.0, "tilt": 0.1, "zoom": 0.0}},
                }],
            },
        },
    }
    (base / "config.yaml").write_text(yaml.safe_dump(config))
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    octoprint = shutil.which("octoprint")
    subprocess.run([octoprint, "--basedir", str(base), "user", "add", "admin", "--password",
                    "admin-pw", "--admin"], check=True, capture_output=True, env=env)
    log = open(base / "server.out", "wb")
    proc = subprocess.Popen([octoprint, "serve", "--basedir", str(base), "--host", "127.0.0.1",
                             "--port", str(port)], stdout=log, stderr=subprocess.STDOUT, env=env,
                            start_new_session=True)
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            if requests.get(url + "/api/version", timeout=2).status_code in (200, 401, 403):
                break
        except requests.RequestException:
            time.sleep(1)
    else:
        os.killpg(proc.pid, signal.SIGTERM)
        raise RuntimeError("OctoPrint did not start:\n" + (base / "server.out").read_text()[-3000:])
    try:
        yield {"url": url, "ports": ports, "base": base, "proc": proc}
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(30)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
        log.close()


def login(server):
    s = requests.Session()
    s.get(server["url"] + "/")  # sets the CSRF cookie

    def set_csrf():
        csrf = next((c.value for c in s.cookies if c.name.startswith("csrf_token")), None)
        if csrf:
            s.headers["X-CSRF-Token"] = csrf

    set_csrf()
    r = s.post(server["url"] + "/api/login", json={"user": "admin", "pass": "admin-pw",
                                                   "remember": False})
    r.raise_for_status()
    set_csrf()
    return s


def wait_for(pred, timeout=30, step=0.5):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = pred()
            if last:
                return last
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(step)
    raise AssertionError(f"condition not met: {last!r}")


@need
def test_full_plugin(server):
    url = server["url"]
    plug = url + "/plugin/octoptz"
    anon = requests.Session()

    # --- permissions: anonymous gets nothing
    assert anon.get(plug + "/status").status_code == 403
    assert anon.get(plug + "/stream/printer1/snapshot.jpg").status_code == 403

    s = login(server)
    status = wait_for(lambda: (lambda st: st if st["cameras"] else None)(
        s.get(plug + "/status").json()), 60)
    cam = status["cameras"][0]
    assert status["local_only"] is True  # default bind is 127.0.0.1; the tab skips WebRTC from other hosts
    assert cam["id"] == "printer1" and cam["simulated"] is True

    # --- the UI renders: tab, settings and webcam templates, and the packed JS
    page = s.get(url + "/")
    assert page.status_code == 200
    for marker in ("tab_plugin_octoptz", "settings_plugin_octoptz", "octoptz_webcam_root"):
        assert marker in page.text, marker
    # the setup wizard is only offered while no camera is configured
    assert "wizard_plugin_octoptz" not in page.text
    # rendering the page issues a fresh CSRF cookie; send the matching header from now on
    s.headers["X-CSRF-Token"] = next(c.value for c in s.cookies if c.name.startswith("csrf_token"))
    js = s.get(url + "/static/webassets/packed_plugins.js")
    assert js.status_code == 200 and "OctoPTZSettingsViewModel" in js.text

    # --- settings API masks secrets
    settings = s.get(url + "/api/settings").json()["plugins"]["octoptz"]
    assert settings["streaming"]["auth"]["read_password"] == "__octoptz_secret__"

    # --- CSRF: a cookie-authenticated POST without the token is refused
    no_csrf = requests.Session()
    no_csrf.cookies = s.cookies
    assert no_csrf.post(plug + "/cameras/printer1/ptz", json={"op": "stop"}).status_code in (400, 403)

    # --- video: push the FFmpeg test pattern in as the camera
    def rtsp_open():
        with socket.create_connection(("127.0.0.1", server["ports"]["rtsp"]), timeout=1):
            return True

    wait_for(rtsp_open, 30)
    pub = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i",
         "testsrc2=size=640x360:rate=15", "-c:v", "libx264", "-preset", "ultrafast",
         "-tune", "zerolatency", "-g", "15", "-f", "rtsp", "-rtsp_transport", "tcp",
         f"rtsp://publisher:pub-pw@127.0.0.1:{server['ports']['rtsp']}/printer1"],
        stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        wait_for(lambda: s.get(plug + "/status").json()["cameras"][0]["stream"]["ready"], 30)

        snap = s.get(plug + "/stream/printer1/snapshot.jpg", timeout=20)
        assert snap.status_code == 200 and snap.content[:2] == b"\xff\xd8"

        # MJPEG streams through the Tornado route (not buffered)
        r = s.get(plug + "/stream/printer1/mjpeg", stream=True, timeout=20)
        assert r.headers["Content-Type"].startswith("multipart/x-mixed-replace")
        got = b""
        for chunk in r.iter_content(8192):
            got += chunk
            if got.count(b"\xff\xd9") >= 3:
                break
        r.close()
        assert got.count(b"--octoptzframe") >= 3

        # MPEG-TS over HTTP
        r = s.get(plug + "/stream/printer1/live.ts", stream=True, timeout=20)
        first = next(r.iter_content(188 * 10))
        r.close()
        assert first[0] == 0x47

        # Stream token gives access without a session; revocation removes it
        tok = s.post(plug + "/tokens", json={"name": "obs"}).json()
        assert anon.get(plug + f"/stream/printer1/snapshot.jpg?token={tok['token']}",
                        timeout=20).status_code == 200
        assert s.delete(plug + f"/tokens/{tok['id']}").json()["ok"]
        assert anon.get(plug + f"/stream/printer1/snapshot.jpg?token={tok['token']}").status_code == 403

        # Output catalogue
        outs = s.get(plug + "/cameras/printer1/outputs").json()
        protocols = {o["protocol"] for o in outs["outputs"]}
        assert {"rtsp", "rtmp", "srt", "webrtc", "whep", "hls", "mjpeg", "snapshot", "http",
                "player"} <= protocols
        assert all("read-pw" not in o["url"] for o in outs["outputs"])
        revealed = s.get(plug + "/cameras/printer1/outputs?reveal=1").json()
        assert any("read-pw" in o["url"] for o in revealed["outputs"])

        # Player page renders for a logged-in user
        player = s.get(plug + "/player/printer1")
        assert player.status_code == 200 and "whep" in player.text

        # --- PTZ API against the simulated head
        assert s.post(plug + "/cameras/printer1/ptz", json={"op": "absolute", "pan": 0.4,
                                                             "tilt": -0.2}).json()["ok"]
        pos = wait_for(lambda: (lambda p: p if abs(p["pan"] - 0.4) < 0.01 else None)(
            s.get(plug + "/cameras/printer1/position").json()), 10)
        assert pos["tilt"] == pytest.approx(-0.2, abs=0.01)
        bad = s.post(plug + "/cameras/printer1/ptz", json={"op": "explode"})
        assert bad.status_code == 400
        # presets (software presets: simulated head has absolute + feedback, and native)
        r = s.post(plug + "/cameras/printer1/presets", json={"action": "save", "name": "Bed"})
        assert r.status_code == 200, r.text
        assert any(p["name"] == "Bed" for p in r.json()["presets"])
        s.post(plug + "/cameras/printer1/resume", json={})

        # --- webcam provider
        webcams = s.get(url + "/api/settings").json()["webcam"]["webcams"]
        ours = [w for w in webcams if w["name"] == "octoptz_printer1"]
        assert ours and ours[0]["canSnapshot"] and ours[0]["provider"] == "octoptz"

        # --- a real print on the virtual printer
        s.post(url + "/api/connection", json={"command": "connect", "port": "VIRTUAL",
                                              "baudrate": 115200}).raise_for_status()
        wait_for(lambda: s.get(url + "/api/connection").json()["current"]["state"] == "Operational", 30)
        files = {"file": ("octoptz_test.gcode", GCODE.encode())}
        s.post(url + "/api/files/local", files=files, data={"select": "true", "print": "true"}
               ).raise_for_status()

        # automation started tracking on PrintStarted (vision worker running)
        tracking = wait_for(lambda: (lambda t: t if t["mode"] == "follow_printhead" else None)(
            s.get(plug + "/status").json()["cameras"][0]["tracking"]), 20)
        assert tracking["mode"] == "follow_printhead"
        wait_for(lambda: s.get(plug + "/status").json()["cameras"][0]["tracking"]["fps"] > 0, 20)

        # print completes normally with tracking active
        job = wait_for(lambda: (lambda j: j if j["state"] == "Operational" and
                                j["progress"]["completion"] in (100, 100.0) else None)(
            {"state": s.get(url + "/api/job").json()["state"],
             "progress": s.get(url + "/api/job").json()["progress"]}), 120, 1.0)
        assert job

        # telemetry from the G-code hook saw the print's extent
        tel = s.get(plug + "/status").json()["printer"]["telemetry"]
        assert tel["print_box"]["min"][:2] == [20.0, 20.0]
        assert tel["layers"] == 2

        # PrintDone → stop_tracking
        wait_for(lambda: s.get(plug + "/status").json()["cameras"][0]["tracking"]["mode"] == "off", 20)

        # --- diagnostics never leak secrets
        report = s.get(plug + "/diagnostics/report").text
        for secret in ("int-pw", "read-pw", "pub-pw"):
            assert secret not in report
        diag = s.get(plug + "/diagnostics").json()
        assert diag["dependencies"]["mediamtx"]["path"]
        assert any(w["name"] == "mediamtx" and w["state"] == "running" for w in diag["workers"])

        # --- no OctoPrint deprecation warnings or errors caused by OctoPTZ
        with open(os.path.join(str(server["base"]), "logs", "octoprint.log"), encoding="utf-8") as f:
            problems = [line for line in f if "octoptz" in line.lower()
                        and ("deprecat" in line.lower() or " - ERROR - " in line or "Traceback" in line)]
        assert not problems, problems
    finally:
        if pub.poll() is None:
            os.killpg(pub.pid, signal.SIGTERM)
            pub.wait(10)
