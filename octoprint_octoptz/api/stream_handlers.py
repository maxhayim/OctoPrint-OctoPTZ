"""Streaming endpoints as native Tornado handlers.

OctoPrint runs Flask blueprints through a WSGI container that buffers the
whole response, which cannot carry an endless MJPEG or MPEG-TS stream. These
handlers are registered through the ``octoprint.server.http.routes`` hook
instead and stream directly on Tornado's event loop.

Access: a logged-in OctoPrint user (session or API key) with the OctoPTZ
"View cameras" permission, or a valid stream token in ``?token=``.
"""

import asyncio
import os

import tornado.iostream
import tornado.process
import tornado.web
from tornado.ioloop import IOLoop

BOUNDARY = "octoptzframe"


class _Base(tornado.web.RequestHandler):
    def initialize(self, plugin):
        self.plugin = plugin

    def set_default_headers(self):
        self.set_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.set_header("X-Content-Type-Options", "nosniff")

    def _authorize(self, cam_id: str):
        token = self.get_query_argument("token", None)
        if self.plugin.stream_access_ok(self.request, cam_id, token):
            return
        raise tornado.web.HTTPError(403)

    def _engine(self):
        engine = self.plugin.media
        if engine is None:
            raise tornado.web.HTTPError(503)
        return engine

    def _tap(self, cam_id):
        try:
            return self._engine().tap(cam_id)
        except KeyError:
            raise tornado.web.HTTPError(404)


class MjpegHandler(_Base):
    async def get(self, cam_id):
        self._authorize(cam_id)
        tap = self._tap(cam_id)
        loop = IOLoop.current()
        event = asyncio.Event()
        latest = [None]

        def on_frame(frame):
            latest[0] = frame
            loop.add_callback(event.set)

        self.set_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
        tap.subscribe(on_frame)
        try:
            while True:
                try:
                    await asyncio.wait_for(event.wait(), timeout=15)
                except asyncio.TimeoutError:
                    break
                event.clear()
                frame = latest[0]
                if frame is None:
                    continue
                self.write(f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                           f"Content-Length: {len(frame)}\r\n\r\n".encode())
                self.write(frame)
                self.write(b"\r\n")
                await self.flush()
        except tornado.iostream.StreamClosedError:
            pass
        finally:
            tap.unsubscribe(on_frame)


class SnapshotHandler(_Base):
    async def get(self, cam_id):
        self._authorize(cam_id)
        self._tap(cam_id)
        frame = await IOLoop.current().run_in_executor(None, self._engine().snapshot, cam_id, 8.0)
        if not frame:
            raise tornado.web.HTTPError(504)
        self.set_header("Content-Type", "image/jpeg")
        self.finish(frame)


class TsHandler(_Base):
    async def get(self, cam_id):
        self._authorize(cam_id)
        engine = self._engine()
        if cam_id not in {c["id"] for c in engine.cameras}:
            raise tornado.web.HTTPError(404)
        if not engine.ffmpeg:
            raise tornado.web.HTTPError(503)
        video_only = self.get_query_argument("audio", "1") == "0"
        limit = int(engine.streaming.get("max_http_viewers", 4))
        if engine._ts_viewers.get(cam_id, 0) >= limit:
            raise tornado.web.HTTPError(429)
        engine._ts_viewers[cam_id] = engine._ts_viewers.get(cam_id, 0) + 1
        path = f"{cam_id}-video" if video_only else cam_id
        argv = [engine.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-rtsp_transport", "tcp", "-i", engine.internal_url(path), "-map", "0:v",
                "-map", "0:a?", "-c", "copy", "-f", "mpegts", "pipe:1"]
        proc = tornado.process.Subprocess(argv, stdout=tornado.process.Subprocess.STREAM,
                                          stderr=open(os.devnull, "wb"),
                                          stdin=open(os.devnull, "rb"))
        self.set_header("Content-Type", "video/mp2t")
        try:
            while True:
                chunk = await proc.stdout.read_bytes(188 * 256, partial=True)
                self.write(chunk)
                await self.flush()
        except (tornado.iostream.StreamClosedError, OSError):
            pass
        finally:
            try:
                proc.proc.kill()
                proc.proc.wait(2)
            except Exception:  # noqa: BLE001
                pass
            engine._ts_viewers[cam_id] = max(0, engine._ts_viewers.get(cam_id, 1) - 1)


class HlsHandler(_Base):
    """Classic MPEG-TS HLS for legacy players (generated on demand)."""

    async def get(self, cam_id, filename):
        self._authorize(cam_id)
        engine = self._engine()
        if not (engine.streaming.get("protocols") or {}).get("hls_classic"):
            raise tornado.web.HTTPError(404)
        if filename != "index.m3u8" and not (filename.startswith("index") and filename.endswith(".ts")):
            raise tornado.web.HTTPError(404)
        directory = engine.hls_dir(cam_id)
        path = os.path.join(directory, filename)
        for _ in range(60):  # first playlist takes a few seconds to appear
            if os.path.isfile(path):
                break
            await asyncio.sleep(0.25)
        else:
            raise tornado.web.HTTPError(504)
        with open(path, "rb") as f:
            data = f.read()
        if filename.endswith(".m3u8"):
            token = self.get_query_argument("token", None)
            if token:  # carry the token into segment URLs
                lines = []
                for line in data.decode().splitlines():
                    if line.endswith(".ts"):
                        line = f"{line}?token={token}"
                    lines.append(line)
                data = ("\n".join(lines) + "\n").encode()
            self.set_header("Content-Type", "application/vnd.apple.mpegurl")
        else:
            self.set_header("Content-Type", "video/mp2t")
        self.finish(data)


def routes(plugin):
    kw = {"plugin": plugin}
    cam = r"([a-z0-9][a-z0-9_\-]{0,47})"
    return [
        (rf"/stream/{cam}/mjpeg", MjpegHandler, kw),
        (rf"/stream/{cam}/snapshot\.jpg", SnapshotHandler, kw),
        (rf"/stream/{cam}/live\.ts", TsHandler, kw),
        (rf"/stream/{cam}/hls/([A-Za-z0-9_.]+)", HlsHandler, kw),
    ]
