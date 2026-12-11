"""End-to-end media test with real MediaMTX and FFmpeg binaries.

FFmpeg's test pattern is published into OctoPTZ as a "pushed" camera; the
test then checks authentication, the frame tap (MJPEG/snapshot source), an
RTSP read, the video-only variant and the MPEG-TS output.
"""

import http.server
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time

import pytest

from octoprint_octoptz.streaming.access import AccessPolicy
from octoprint_octoptz.streaming.media_engine import MediaEngine
from octoprint_octoptz.workers.supervisor import Supervisor

pytestmark = pytest.mark.integration

need = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("mediamtx")),
                          reason="ffmpeg and mediamtx binaries required")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def auth_server():
    calls = []
    policy_box = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            ok = policy_box["policy"].check_mediamtx(body)
            self.send_response(200 if ok else 401)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, policy_box, calls
    srv.shutdown()


def wait_for(pred, timeout=20.0, step=0.25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if pred():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(step)
    return False


@need
def test_push_camera_end_to_end(tmp_path, auth_server):
    srv, policy_box, calls = auth_server
    ports = {"rtsp": free_port(), "rtsps": free_port(), "rtmp": free_port(),
             "rtmps": free_port(), "hls": free_port(), "webrtc": free_port(),
             "webrtc_udp": free_port(), "srt": free_port(), "api": free_port()}
    streaming = {
        "enabled": True, "bind_address": "127.0.0.1", "ports": ports,
        "auth": {"mode": "credentials", "internal_password": "int-secret",
                 "read_user": "viewer", "read_password": "view-secret",
                 "publish_user": "publisher", "publish_password": "pub-secret",
                 "session_secret": "s"},
        "protocols": {"rtsp": True, "rtmp": True, "srt": True, "hls": True, "webrtc": True},
        "performance_profile": "low",
    }
    policy_box["policy"] = AccessPolicy(streaming)
    cams = [{"id": "printer1", "enabled": True, "video": {"type": "push"}, "outputs": {}}]
    log = logging.getLogger("test.media")
    sup = Supervisor(str(tmp_path / "pids.json"), log)
    engine = MediaEngine(str(tmp_path), log, sup)
    engine.configure(streaming, cams, f"http://127.0.0.1:{srv.server_port}/auth")
    engine.start()
    publisher = None
    try:
        assert wait_for(lambda: engine.api.paths() is not None, 15), "MediaMTX API did not come up: %s" % \
            sup.get("mediamtx").status()
        # A wrong publish password is refused.
        bad = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i",
             "testsrc=size=320x240:rate=10", "-t", "1", "-c:v", "libx264", "-f", "rtsp",
             f"rtsp://publisher:wrong@127.0.0.1:{ports['rtsp']}/printer1"],
            capture_output=True, timeout=20)
        assert bad.returncode != 0
        publisher = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i",
             "testsrc=size=640x360:rate=15", "-f", "lavfi", "-i", "sine=frequency=440",
             "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "15",
             "-c:a", "aac", "-f", "rtsp", "-rtsp_transport", "tcp",
             f"rtsp://publisher:pub-secret@127.0.0.1:{ports['rtsp']}/printer1"],
            stdin=subprocess.DEVNULL)
        assert wait_for(lambda: engine.stats()["printer1"]["ready"], 15)

        # Frame tap → JPEG snapshot
        frame = engine.snapshot("printer1", timeout=15)
        assert frame and frame[:2] == b"\xff\xd8" and frame[-2:] == b"\xff\xd9"

        # Viewer credentials can read over RTSP; anonymous cannot.
        probe = ["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-show_entries",
                 "stream=codec_name", "-of", "csv=p=0"]
        ok = subprocess.run(probe + [f"rtsp://viewer:view-secret@127.0.0.1:{ports['rtsp']}/printer1"],
                            capture_output=True, text=True, timeout=20)
        assert "h264" in ok.stdout and "aac" in ok.stdout
        anon = subprocess.run(probe + [f"rtsp://127.0.0.1:{ports['rtsp']}/printer1"],
                              capture_output=True, text=True, timeout=20)
        assert "h264" not in anon.stdout

        # Video-only variant (on-demand remux) has no audio track.
        vo = subprocess.run(probe + [f"rtsp://viewer:view-secret@127.0.0.1:{ports['rtsp']}/printer1-video"],
                            capture_output=True, text=True, timeout=30)
        assert "h264" in vo.stdout and "aac" not in vo.stdout

        # MPEG-TS over HTTP output
        assert engine.acquire_ts_viewer("printer1")
        ts = subprocess.Popen(engine.ts_argv("printer1"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            data = ts.stdout.read(188 * 200)
        finally:
            ts.kill()
            ts.wait(5)
            engine.release_ts_viewer("printer1")
        assert data[0] == 0x47  # MPEG-TS sync byte

        stats = engine.stats()["printer1"]
        assert "H264" in stats["tracks"]
        assert any(c.get("user") == "viewer" for c in calls)
    finally:
        if publisher:
            publisher.terminate()
            publisher.wait(5)
        engine.stop()
        sup.stop_all()  # never leave MediaMTX running (it would hold ports for the next run)
    # Everything was cleaned up.
    assert json.load(open(tmp_path / "pids.json")) == []
    assert not os.path.exists(tmp_path / "mediamtx.yml.tmp")
