"""Media engine: runs MediaMTX and the FFmpeg helpers under supervision and
exposes what the rest of the plugin needs (frames, stats, recordings).

Process layout (all children of OctoPrint, niced, killed with it):

    mediamtx ─┬─ pulls RTSP/RTMP/SRT/HLS/WHEP sources (passthrough)
              ├─ serves RTSP, RTMP, SRT, WebRTC, LL-HLS, recording, forwards
              └─ runs on-demand remux variants (<id>-video, <id>-opus)
    ffmpeg ingest  (USB / MJPEG / HTTP / JPEG cameras → H.264 → mediamtx)
    ffmpeg tap     (one per camera, on demand → JPEG frames)
    ffmpeg ts/hls  (per viewer / on demand, remux only)
"""

import os
import subprocess
import sys
import threading
import time
from typing import Dict, Iterator, List, Optional

from ..security import collect_secrets, redact
from ..workers.supervisor import ManagedProcess, Supervisor
from . import mediamtx as mtx
from .frames import FrameTap
from .ingestion import FFMPEG_TYPES, build_ffmpeg_ingest, choose_encoder, detect_encoders, find_binary

PROFILES = {
    "low": {"fps": 10, "bitrate_kbps": 1000, "x264_preset": "ultrafast", "tap_fps": 5,
            "tap_width": 960},
    "balanced": {"fps": 15, "bitrate_kbps": 2000, "x264_preset": "veryfast", "tap_fps": 10,
                 "tap_width": 1280},
    "high": {"fps": 30, "bitrate_kbps": 4000, "x264_preset": "veryfast", "tap_fps": 15,
             "tap_width": 1920},
}


class MediaEngine:
    def __init__(self, data_dir: str, logger, supervisor: Supervisor):
        self.data_dir = data_dir
        self.logger = logger
        self.supervisor = supervisor
        self.streaming: Dict = {}
        self.cameras: List[Dict] = []
        self.auth_url = ""
        self.ffmpeg: Optional[str] = None
        self.mediamtx: Optional[str] = None
        self.encoders: List[str] = []
        self.encoder: Optional[str] = None
        self.taps: Dict[str, FrameTap] = {}
        self.api: Optional[mtx.MediaMTXApi] = None
        self._lock = threading.RLock()
        self._ts_viewers: Dict[str, int] = {}
        self._last_bytes: Dict[str, tuple] = {}
        self._janitor: Optional[threading.Thread] = None
        self._running = False
        self.problems: List[str] = []

    # -- configuration ------------------------------------------------------------
    @property
    def config_path(self) -> str:
        return os.path.join(self.data_dir, "mediamtx.yml")

    @property
    def bin_dir(self) -> str:
        return os.path.join(self.data_dir, "bin")

    def profile(self) -> Dict:
        name = self.streaming.get("performance_profile", "balanced")
        base = dict(PROFILES.get(name, PROFILES["balanced"]))
        base.update(self.streaming.get("custom_profile") or {} if name == "custom" else {})
        return base

    def internal_url(self, path: str) -> str:
        port = (self.streaming.get("ports") or {}).get("rtsp", mtx.DEFAULT_PORTS["rtsp"])
        pw = (self.streaming.get("auth") or {}).get("internal_password", "")
        return f"rtsp://octoptz:{pw}@127.0.0.1:{int(port)}/{path}"

    def detect(self):
        self.ffmpeg = find_binary("ffmpeg", self.streaming.get("ffmpeg_path") or None)
        self.mediamtx = find_binary("mediamtx", self.streaming.get("mediamtx_path") or None,
                                    [self.bin_dir])
        self.encoders = detect_encoders(self.ffmpeg) if self.ffmpeg else []
        self.problems = []
        if not self.ffmpeg:
            self.problems.append("FFmpeg not found. On OctoPi/Raspberry Pi OS/Debian/Ubuntu: "
                                 "sudo apt install ffmpeg")
        if not self.mediamtx:
            self.problems.append("MediaMTX not installed. Use Settings → OctoPTZ → Streaming "
                                 "Inputs → Install MediaMTX, or set its path.")
        try:
            self.encoder = choose_encoder(self.encoders, self.streaming.get("encoder", "auto")) \
                if self.ffmpeg else None
        except ValueError as exc:
            self.encoder = None
            self.problems.append(str(exc))

    def configure(self, streaming: Dict, cameras: List[Dict], auth_url: str):
        with self._lock:
            self.streaming = streaming
            self.cameras = [c for c in cameras if c.get("enabled", True)]
            self.auth_url = auth_url
            self.detect()
            self.api = mtx.MediaMTXApi(
                (streaming.get("ports") or {}).get("api", mtx.DEFAULT_PORTS["api"]),
                (streaming.get("auth") or {}).get("internal_password", ""))

    def _secrets(self) -> List[str]:
        return collect_secrets(self.streaming) + collect_secrets(self.cameras)

    # -- lifecycle --------------------------------------------------------------------
    def start(self):
        with self._lock:
            if not self.streaming.get("enabled", True):
                self.logger.info("Streaming is disabled in settings")
                return
            if not self.mediamtx or not self.ffmpeg:
                for p in self.problems:
                    self.logger.warning(p)
                return
            cfg = mtx.build_config(self.streaming, self.cameras, self.auth_url, self.ffmpeg,
                                   self.data_dir)
            os.makedirs(self.data_dir, exist_ok=True)
            mtx.write_config(cfg, self.config_path)
            if not self.supervisor.get("mediamtx"):
                self.supervisor.add(ManagedProcess(
                    "mediamtx", [self.mediamtx, self.config_path], self.logger, nice=5,
                    secrets=self._secrets()))
            self._sync_ingest()
            self._sync_taps()
            self._running = True
            if not self._janitor or not self._janitor.is_alive():
                self._janitor = threading.Thread(target=self._janitor_loop, daemon=True,
                                                 name="octoptz-media-janitor")
                self._janitor.start()

    def reload(self, streaming: Dict, cameras: List[Dict], auth_url: str):
        """Apply new settings. MediaMTX hot-reloads its config file; FFmpeg
        helpers are only restarted for cameras whose settings changed."""
        old_cams = {c["id"]: c for c in self.cameras}
        self.configure(streaming, cameras, auth_url)
        if not self._running:
            self.start()
            return
        with self._lock:
            cfg = mtx.build_config(self.streaming, self.cameras, self.auth_url, self.ffmpeg,
                                   self.data_dir)
            mtx.write_config(cfg, self.config_path)
            new_cams = {c["id"]: c for c in self.cameras}
            for cid in set(old_cams) | set(new_cams):
                if old_cams.get(cid) != new_cams.get(cid):
                    self.supervisor.remove(f"ingest-{cid}")
                    tap = self.taps.pop(cid, None)
                    if tap:
                        tap.stop()
            self._sync_ingest()
            self._sync_taps()

    def stop(self):
        self._running = False
        for tap in list(self.taps.values()):
            tap.stop()
        self.taps.clear()
        self.supervisor.stop_all()

    def _sync_ingest(self):
        wanted = {c["id"]: c for c in self.cameras
                  if (c.get("video") or {}).get("type") in FFMPEG_TYPES}
        for name in self.supervisor.names():
            if name.startswith("ingest-") and name[7:] not in wanted:
                self.supervisor.remove(name)
        if not self.encoder:
            if wanted:
                self.logger.error("No usable H.264 encoder; FFmpeg cameras cannot start")
            return
        for cid, cam in wanted.items():
            name = f"ingest-{cid}"
            if self.supervisor.get(name):
                continue
            encoder = "copy" if (cam.get("video") or {}).get("input_format") == "h264" \
                else self.encoder
            try:
                argv, env = build_ffmpeg_ingest(self.ffmpeg, cam, self.internal_url(cid),
                                                encoder, self.profile())
            except ValueError as exc:
                self.logger.error("Camera %s: %s", cid, exc)
                continue
            if cam["video"]["type"] == "jpeg":
                argv = [sys.executable, "-m", "octoprint_octoptz.workers.snapshot_ingest"] + argv
            self.supervisor.add(ManagedProcess(name, argv, self.logger, env=env, nice=10,
                                               secrets=self._secrets()))

    def _sync_taps(self):
        prof = self.profile()
        for cam in self.cameras:
            cid = cam["id"]
            if cid in self.taps:
                continue
            out = cam.get("outputs") or {}
            self.taps[cid] = FrameTap(
                cid, self.internal_url(cid), self.ffmpeg, self.supervisor, self.logger,
                fps=float(out.get("mjpeg_fps") or prof["tap_fps"]),
                width=int(out.get("mjpeg_width") or prof["tap_width"]),
                quality=int(out.get("jpeg_quality", 5)), secrets=self._secrets())
        for cid in list(self.taps):
            if cid not in {c["id"] for c in self.cameras}:
                self.taps.pop(cid).stop()

    def _janitor_loop(self):
        while self._running:
            for tap in list(self.taps.values()):
                try:
                    tap.maybe_stop_idle()
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(5)

    # -- consumers ---------------------------------------------------------------------
    def tap(self, cam_id: str) -> FrameTap:
        tap = self.taps.get(cam_id)
        if tap is None:
            raise KeyError(cam_id)
        return tap

    def snapshot(self, cam_id: str, timeout: float = 5.0) -> Optional[bytes]:
        return self.tap(cam_id).latest(max_age=2.0, wait=timeout)

    def ts_stream(self, cam_id: str, video_only: bool = False) -> Iterator[bytes]:
        """MPEG-TS over HTTP for one viewer (remux, no transcode)."""
        limit = int(self.streaming.get("max_http_viewers", 4))
        with self._lock:
            if self._ts_viewers.get(cam_id, 0) >= limit:
                raise RuntimeError("Too many HTTP video viewers")
            self._ts_viewers[cam_id] = self._ts_viewers.get(cam_id, 0) + 1
        path = f"{cam_id}-video" if video_only else cam_id
        argv = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-rtsp_transport", "tcp", "-i", self.internal_url(path), "-map", "0:v",
                "-map", "0:a?", "-c", "copy", "-f", "mpegts", "pipe:1"]
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, start_new_session=True)

        def gen():
            try:
                while True:
                    chunk = proc.stdout.read(188 * 64)
                    if not chunk:
                        break
                    yield chunk
            finally:
                proc.kill()
                proc.wait()
                with self._lock:
                    self._ts_viewers[cam_id] = max(0, self._ts_viewers.get(cam_id, 1) - 1)

        return gen()

    def hls_dir(self, cam_id: str) -> str:
        """Classic MPEG-TS HLS for legacy players, generated on demand."""
        d = os.path.join(self.data_dir, "hls", cam_id)
        name = f"hls-{cam_id}"
        if not self.supervisor.get(name):
            os.makedirs(d, exist_ok=True)
            for f in os.listdir(d):
                os.remove(os.path.join(d, f))
            argv = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-rtsp_transport", "tcp", "-i", self.internal_url(cam_id), "-map", "0:v",
                    "-map", "0:a?", "-c", "copy", "-f", "hls", "-hls_time", "2",
                    "-hls_list_size", "6", "-hls_flags", "delete_segments+omit_endlist",
                    os.path.join(d, "index.m3u8")]
            self.supervisor.add(ManagedProcess(name, argv, self.logger, nice=10,
                                               secrets=self._secrets()))
        return d

    def set_recording(self, cam_id: str, enabled: bool):
        if not self.api:
            raise RuntimeError("Media engine is not running")
        rec = self.streaming.get("recording") or {}
        root = rec.get("path") or os.path.join(self.data_dir, "recordings")
        changes = {"record": bool(enabled)}
        if enabled:
            changes.update({"recordPath": os.path.join(root, "%path", "%Y-%m-%d_%H-%M-%S-%f"),
                            "recordFormat": "fmp4",
                            "recordSegmentDuration": rec.get("segment", "30m"),
                            "recordDeleteAfter": rec.get("retention", "7d")})
        self.api.patch_path(cam_id, changes)

    # -- status ------------------------------------------------------------------------------
    def stats(self) -> Dict:
        paths = {}
        if self.api:
            try:
                paths = self.api.paths()
            except Exception as exc:  # noqa: BLE001
                self.logger.debug("MediaMTX stats unavailable: %s", redact(str(exc)))
        now = time.monotonic()
        out = {}
        for cam in self.cameras:
            cid = cam["id"]
            p = paths.get(cid, {})
            received = p.get("bytesReceived", 0) or 0
            prev = self._last_bytes.get(cid)
            kbps = None
            if prev and now > prev[1]:
                kbps = round((received - prev[0]) * 8 / 1000 / (now - prev[1]), 1)
            self._last_bytes[cid] = (received, now)
            readers = len(p.get("readers") or [])
            for suffix in ("-video", "-opus", "-overlay"):
                readers += len((paths.get(cid + suffix) or {}).get("readers") or [])
            tracks = p.get("tracks2") or p.get("tracks") or []
            out[cid] = {
                "ready": bool(p.get("ready") or p.get("online")),
                "source": (p.get("source") or {}).get("type"),
                "tracks": [t.get("codec") if isinstance(t, dict) else t for t in tracks],
                "bitrate_kbps": kbps,
                "viewers": readers + self._ts_viewers.get(cid, 0),
                "tap": self.taps[cid].stats() if cid in self.taps else None,
                "ingest": (self.supervisor.get(f"ingest-{cid}").status()
                           if self.supervisor.get(f"ingest-{cid}") else None),
            }
        return out

    def dependency_status(self) -> Dict:
        def version(binary, args):
            if not binary:
                return None
            try:
                res = subprocess.run([binary] + args, capture_output=True, text=True, timeout=5)
                return (res.stdout or res.stderr).strip().splitlines()[0][:120]
            except (OSError, subprocess.TimeoutExpired, IndexError):
                return None

        return {
            "ffmpeg": {"path": self.ffmpeg, "version": version(self.ffmpeg, ["-version"])},
            "mediamtx": {"path": self.mediamtx, "version": version(self.mediamtx, ["--version"]),
                         "bundled_version": mtx.MEDIAMTX_VERSION},
            "encoders": self.encoders,
            "encoder": self.encoder,
            "problems": self.problems,
        }

    def install_mediamtx(self) -> str:
        path = mtx.install_mediamtx(self.bin_dir)
        self.detect()
        return path
