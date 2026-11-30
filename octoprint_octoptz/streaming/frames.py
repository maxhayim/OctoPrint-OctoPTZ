"""Frame tap: one decode per camera, shared by MJPEG viewers, snapshots,
OctoPrint's webcam/timelapse integration and the tracking worker.

An FFmpeg child reads the camera's internal RTSP path and writes JPEG
frames to a pipe. OctoPrint's process only splits the byte stream at JPEG
markers (no image decoding happens here). The tap starts on demand and
stops after it has been idle for a while.
"""

import threading
import time
from typing import Callable, List, Optional

from ..workers.supervisor import ManagedProcess, Supervisor

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"
MAX_FRAME = 8 * 1024 * 1024


class JpegSplitter:
    """Incrementally splits a concatenated JPEG stream into frames."""

    def __init__(self, on_frame: Callable[[bytes], None]):
        self._buf = bytearray()
        self._on_frame = on_frame

    def feed(self, chunk: bytes):
        self._buf += chunk
        while True:
            start = self._buf.find(SOI)
            if start < 0:
                self._buf.clear()
                return
            if start:
                del self._buf[:start]
            end = self._buf.find(EOI, 2)
            if end < 0:
                if len(self._buf) > MAX_FRAME:
                    self._buf.clear()
                return
            frame = bytes(self._buf[: end + 2])
            del self._buf[: end + 2]
            self._on_frame(frame)


class FrameTap:
    def __init__(self, camera_id: str, input_url: str, ffmpeg: str, supervisor: Supervisor,
                 logger, fps: float = 10.0, width: int = 1280, quality: int = 5,
                 idle_timeout: float = 30.0, secrets: Optional[List[str]] = None):
        self.camera_id = camera_id
        self.input_url = input_url
        self.ffmpeg = ffmpeg
        self.supervisor = supervisor
        self.logger = logger
        self.fps = fps
        self.width = width
        self.quality = quality
        self.idle_timeout = idle_timeout
        self._secrets = secrets or []
        self._cond = threading.Condition()
        self._frame: Optional[bytes] = None
        self._frame_time = 0.0
        self._seq = 0
        self._last_use = 0.0
        self._pinned = 0  # consumers that keep the tap alive (tracking, recording)
        self._proc: Optional[ManagedProcess] = None
        self._lock = threading.Lock()
        self.frames_total = 0
        self._fps_window: List[float] = []
        self._subscribers: List[Callable[[bytes], None]] = []

    @property
    def name(self) -> str:
        return f"tap-{self.camera_id}"

    def argv(self) -> List[str]:
        vf = f"fps={self.fps:g},scale='min({int(self.width)},iw)':-2"
        return [self.ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin",
                "-rtsp_transport", "tcp", "-i", self.input_url, "-map", "0:v:0", "-an",
                "-vf", vf, "-c:v", "mjpeg", "-q:v", str(int(self.quality)),
                "-f", "image2pipe", "pipe:1"]

    def _on_frame(self, frame: bytes):
        now = time.monotonic()
        with self._cond:
            self._frame = frame
            self._frame_time = now
            self._seq += 1
            self.frames_total += 1
            self._fps_window = [t for t in self._fps_window if now - t < 5.0] + [now]
            self._cond.notify_all()
            subscribers = list(self._subscribers)
        for cb in subscribers:
            try:
                cb(frame)
            except Exception:  # noqa: BLE001 — a broken viewer must not stop the tap
                pass

    def subscribe(self, callback: Callable[[bytes], None]):
        """Push every new frame to ``callback`` (called on the reader thread;
        it must return quickly). Keeps the tap running until unsubscribed."""
        with self._cond:
            self._subscribers.append(callback)
        self.pin()
        if self._frame is not None:
            callback(self._frame)

    def unsubscribe(self, callback: Callable[[bytes], None]):
        with self._cond:
            if callback in self._subscribers:
                self._subscribers.remove(callback)
            else:
                return
        self.unpin()

    @property
    def viewers(self) -> int:
        return len(self._subscribers)

    def ensure_running(self):
        with self._lock:
            self._last_use = time.monotonic()
            if self._proc and self._proc.state in ("running", "restarting"):
                return
            splitter = JpegSplitter(self._on_frame)
            self._proc = ManagedProcess(self.name, self.argv(), self.logger,
                                        stdout_handler=splitter.feed, nice=10,
                                        secrets=self._secrets)
            self.supervisor.add(self._proc)

    def pin(self):
        with self._lock:
            self._pinned += 1
        self.ensure_running()

    def unpin(self):
        with self._lock:
            self._pinned = max(0, self._pinned - 1)
            self._last_use = time.monotonic()

    def maybe_stop_idle(self):
        with self._lock:
            idle = time.monotonic() - self._last_use
            if self._proc and not self._pinned and idle > self.idle_timeout:
                self.supervisor.remove(self.name)
                self._proc = None
                with self._cond:
                    self._frame = None

    def stop(self):
        with self._lock:
            if self._proc:
                self.supervisor.remove(self.name)
                self._proc = None

    def latest(self, max_age: float = 5.0, wait: float = 5.0) -> Optional[bytes]:
        self.ensure_running()
        deadline = time.monotonic() + wait
        with self._cond:
            while True:
                if self._frame and time.monotonic() - self._frame_time <= max_age:
                    return self._frame
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)

    def frames(self, stop_event: threading.Event, timeout: float = 10.0):
        """Generator of new frames for one MJPEG viewer."""
        seen = -1
        while not stop_event.is_set():
            self.ensure_running()
            with self._cond:
                if self._seq == seen:
                    if not self._cond.wait(timeout):
                        return
                if self._frame is None or self._seq == seen:
                    continue
                seen = self._seq
                frame = self._frame
            yield frame

    def stats(self):
        now = time.monotonic()
        recent = [t for t in self._fps_window if now - t < 5.0]
        return {"running": bool(self._proc and self._proc.state == "running"),
                "fps": round(len(recent) / 5.0, 1), "frames": self.frames_total,
                "age": round(now - self._frame_time, 1) if self._frame_time else None,
                "pinned": self._pinned, "viewers": len(self._subscribers)}
