"""Vision worker process: ``python -m octoprint_octoptz.workers.vision``.

Talks over stdin/stdout with length-prefixed messages:

    >I  length of (type byte + payload)
    B   type: C = config (JSON), F = frame, Q = quit       (parent → worker)
              R = result (JSON), E = error (text)           (worker → parent)

Frame payload: >d timestamp, B camera_moved flag, then JPEG bytes. Frames
are decoded at reduced size in greyscale (cv2.IMREAD_REDUCED_GRAYSCALE_*),
which is much cheaper than a full decode. The worker drops nothing itself;
the parent only sends a frame when the previous result has come back, so
there is never a backlog (bounded queue of one).
"""

import json
import os
import struct
import sys
import time

HEADER = struct.Struct(">I")
FRAME_HEADER = struct.Struct(">dB")


def encode_message(kind: bytes, payload: bytes) -> bytes:
    return HEADER.pack(len(payload) + 1) + kind + payload


class MessageReader:
    """Incremental decoder for the parent side (fed from stdout chunks)."""

    def __init__(self, on_message):
        self._buf = bytearray()
        self._on_message = on_message

    def feed(self, chunk: bytes):
        self._buf += chunk
        while len(self._buf) >= 4:
            (n,) = HEADER.unpack_from(self._buf)
            if n > 64 * 1024 * 1024:
                self._buf.clear()
                return
            if len(self._buf) < 4 + n:
                return
            kind = bytes(self._buf[4:5])
            payload = bytes(self._buf[5:4 + n])
            del self._buf[:4 + n]
            self._on_message(kind, payload)


def _read_exact(stream, n):
    data = b""
    while len(data) < n:
        chunk = stream.read(n - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def _limit_memory(mb: int):
    if mb <= 0:
        return
    try:
        import resource

        limit = mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (ImportError, ValueError, OSError):
        pass


def main():
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    def send(kind: bytes, payload: bytes):
        stdout.write(encode_message(kind, payload))
        stdout.flush()

    _limit_memory(int(os.environ.get("OCTOPTZ_VISION_MEMORY_MB", "0")))
    try:
        import cv2
        import numpy as np

        from ..tracking.detection import make_detector
    except ImportError as exc:
        send(b"E", f"OpenCV unavailable: {exc}".encode())
        return 3
    cv2.setNumThreads(int(os.environ.get("OCTOPTZ_VISION_THREADS", "1")))

    detector = None
    mode = None
    reduce_flag = cv2.IMREAD_REDUCED_GRAYSCALE_2
    while True:
        head = _read_exact(stdin, 4)
        if head is None:
            return 0
        (n,) = HEADER.unpack(head)
        body = _read_exact(stdin, n)
        if body is None:
            return 0
        kind, payload = body[:1], body[1:]
        if kind == b"Q":
            return 0
        if kind == b"C":
            cfg = json.loads(payload)
            mode = cfg.get("mode")
            detector = make_detector(mode, cfg)
            reduce_flag = {1: cv2.IMREAD_GRAYSCALE, 2: cv2.IMREAD_REDUCED_GRAYSCALE_2,
                           4: cv2.IMREAD_REDUCED_GRAYSCALE_4,
                           8: cv2.IMREAD_REDUCED_GRAYSCALE_8}.get(int(cfg.get("reduce", 2)),
                                                                   cv2.IMREAD_REDUCED_GRAYSCALE_2)
            send(b"R", json.dumps({"configured": mode}).encode())
            continue
        if kind == b"F":
            ts, moved = FRAME_HEADER.unpack_from(payload)
            started = time.monotonic()
            jpeg = np.frombuffer(payload[FRAME_HEADER.size:], np.uint8)
            gray = cv2.imdecode(jpeg, reduce_flag)
            result = {"ts": ts, "mode": mode, "detection": None}
            if gray is not None and detector is not None:
                try:
                    result["detection"] = detector.update(gray, bool(moved))
                except Exception as exc:  # noqa: BLE001 — report, keep running
                    result["error"] = f"{exc.__class__.__name__}: {exc}"
            result["process_ms"] = round((time.monotonic() - started) * 1000, 1)
            if gray is not None:
                result["size"] = [int(gray.shape[1]), int(gray.shape[0])]
            send(b"R", json.dumps(result).encode())


if __name__ == "__main__":
    sys.exit(main())
