"""Worker process: poll a JPEG snapshot URL and feed FFmpeg.

Run as ``python -m octoprint_octoptz.workers.snapshot_ingest ffmpeg ...``.
The URL and credentials arrive in the environment so they never show up
in ``ps`` output. If a poll fails the previous frame is repeated, so the
output stream stays up while the camera recovers.
"""

import os
import signal
import subprocess
import sys
import time

import requests


def main(argv):
    if not argv:
        print("usage: snapshot_ingest <ffmpeg argv...>", file=sys.stderr)
        return 2
    url = os.environ["OCTOPTZ_SNAPSHOT_URL"]
    interval = max(0.1, float(os.environ.get("OCTOPTZ_SNAPSHOT_INTERVAL", "1")))
    user = os.environ.get("OCTOPTZ_SNAPSHOT_USER") or None
    password = os.environ.get("OCTOPTZ_SNAPSHOT_PASSWORD") or ""
    kind = os.environ.get("OCTOPTZ_SNAPSHOT_AUTH", "basic")
    for key in ("OCTOPTZ_SNAPSHOT_PASSWORD", "OCTOPTZ_SNAPSHOT_USER"):
        os.environ.pop(key, None)
    auth = None
    if user:
        auth = (requests.auth.HTTPDigestAuth(user, password) if kind == "digest"
                else requests.auth.HTTPBasicAuth(user, password))

    ffmpeg = subprocess.Popen(argv, stdin=subprocess.PIPE)
    running = [True]

    def stop(*_):
        running[0] = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    session = requests.Session()
    last = None
    failures = 0
    try:
        while running[0] and ffmpeg.poll() is None:
            started = time.monotonic()
            try:
                r = session.get(url, auth=auth, timeout=max(2.0, interval * 2))
                if r.status_code == 200 and r.content[:2] == b"\xff\xd8":
                    last = r.content
                    failures = 0
                else:
                    failures += 1
            except requests.RequestException:
                failures += 1
            if failures and failures % 10 == 1:
                print(f"snapshot poll failing ({failures} in a row)", file=sys.stderr, flush=True)
            if last is not None:
                try:
                    ffmpeg.stdin.write(last)
                    ffmpeg.stdin.flush()
                except (BrokenPipeError, ValueError):
                    break
            time.sleep(max(0.0, interval - (time.monotonic() - started)))
    finally:
        try:
            ffmpeg.stdin.close()
        except OSError:
            pass
        try:
            ffmpeg.wait(5)
        except subprocess.TimeoutExpired:
            ffmpeg.kill()
    return ffmpeg.returncode or 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
