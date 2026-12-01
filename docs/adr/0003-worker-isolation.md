# ADR 0003 — Vision and media in separate processes

**Status:** accepted (0.1.0)

## Context

OctoPrint's serial communication is timing-sensitive. A stall of a few hundred milliseconds can starve the printer's buffer. Computer vision (OpenCV), and media work in general, takes a lot of CPU and memory, can crash (native code), and holds Python's GIL while it runs.

## Decision

- **OpenCV is never imported into OctoPrint's process.** Tracking runs `python -m octoprint_octoptz.workers.vision` as a child process, using a small length-prefixed protocol on stdin/stdout. Only one frame is in flight at a time; when the worker is busy, frames are dropped.
- The worker reduces each frame and converts it to greyscale while decoding. On Linux it gets a memory limit (`RLIMIT_AS`) and runs at `nice +10`.
- MediaMTX and FFmpeg are supervised children too. They run in their own sessions so the whole group can be killed, and on Linux they die with OctoPrint (`PR_SET_PDEATHSIG`). A pidfile lets OctoPTZ clean up orphans after a crash.
- The package's `__init__.py` imports nothing heavy. `__plugin_load__` imports the plugin lazily, so workers don't load OctoPrint either.

## Consequences

- An OpenCV crash or out-of-memory kill takes down only the worker. The supervisor restarts it and tracking resumes.
- Without OpenCV installed, the plugin still runs: video, PTZ and streaming work, and tracking reports the missing dependency.
- A small cost per frame for copying JPEG bytes over a pipe. This is negligible at tracking frame rates (2–10 fps).
