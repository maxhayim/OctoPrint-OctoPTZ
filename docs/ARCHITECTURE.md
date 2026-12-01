# OctoPTZ architecture

OctoPTZ is a single OctoPrint plugin (`octoprint_octoptz`). Its Python code runs inside OctoPrint's process. It does only light work there, and starts helper processes for everything heavy.

```
OctoPrint process                                     Child processes (supervised, nice +10)
─────────────────                                     ──────────────────────────────────────
plugin.py  (mixins, REST API, events, G-code hook)
 ├─ settings.py           schema, validation, secrets
 ├─ camera/manager.py     one command thread per camera ──▶ drivers (ONVIF, VISCA, UVC, …)
 ├─ tracking/engine.py    per-camera tracker ─────────────▶ workers/vision.py   (OpenCV)
 │    ├─ smoothing.py     PTZ controller (pure)
 │    ├─ telemetry.py     G-code → nozzle/print extent
 │    └─ calibration.py   printer↔camera model
 ├─ streaming/media_engine.py ────────────────────────────▶ mediamtx            (RTSP/RTMP/SRT/WebRTC/HLS)
 │    ├─ mediamtx.py      config generator (pure)          ffmpeg ingest       (USB/MJPEG/HTTP/JPEG → H.264)
 │    ├─ frames.py        frame tap ─────────────────────▶ ffmpeg JPEG tap     (one decode per camera)
 │    ├─ access.py        stream auth decisions            workers/snapshot_ingest.py (JPEG polling)
 │    └─ redistribution.py  output URLs + client guides
 ├─ api/stream_handlers.py  Tornado: MJPEG, snapshot, MPEG-TS, legacy HLS
 ├─ automation.py         print event → camera actions (own thread)
 ├─ recording/store.py    snapshots, recordings, retention
 └─ workers/supervisor.py spawn, restart with backoff, reap orphans
```

## Principles

1. **Printing comes first.** No blocking camera or network I/O happens on OctoPrint's comm thread. The G-code hook does a few float operations and returns. Camera commands run on a per-camera thread. Vision runs in another process with a memory limit and lower priority. A resource guard slows tracking down, and then pauses it, when CPU or memory runs high.
2. **One decode per camera.** The frame tap decodes the stream once into JPEG frames. MJPEG viewers, snapshots, the OctoPrint webcam, timelapse and tracking all share those frames. The tap starts on demand and stops when nobody is using it.
3. **Capabilities are facts.** Each driver reports what its protocol says the camera can do. Settings the user declares can only narrow that list. A command the camera can't perform raises `CapabilityError`, and the UI hides that control. Pan, tilt and zoom are never imitated by cropping.
4. **A single coordinate system.** Every driver uses pan and tilt from −1 to 1 and zoom from 0 to 1. Calibration (inversion, bounds, overview, home) sits between those normalised values and the driver.
5. **Command priority.** Manual commands come first, then event actions, then automatic tracking. A manual command starts an override window. Automatic commands that pile up are merged, so only the newest is sent. A continuous move without a heartbeat stops itself (dead-man timer).

## Streaming

MediaMTX does the protocol work. OctoPTZ writes its YAML config in `build_config()`, a pure function covered by unit tests, and MediaMTX reloads the file when it changes. Each camera becomes a MediaMTX path:

| Source type | How it gets in |
|---|---|
| rtsp, rtmp, srt, hls, webrtc | MediaMTX pulls it directly (`source:`), no re-encoding |
| push | the camera or encoder publishes into MediaMTX (`source: publisher`) |
| usb, mjpeg, http | FFmpeg encodes to H.264 (hardware encoder when one is found) and publishes over RTSP |
| jpeg | `workers/snapshot_ingest.py` polls the URL and pipes frames to FFmpeg |

Variants for each camera, all created on demand with `runOnDemand`:

- `<id>-video`: video only, for outputs that must not carry audio.
- `<id>-opus`: AAC audio transcoded to Opus for WebRTC browsers.

Publishing to YouTube, Twitch or any other RTMP/SRT server uses MediaMTX's `forward` feature.

### Endless HTTP streams use Tornado, not Flask

OctoPrint runs Flask inside Tornado through a WSGI container that **buffers the whole response**. A Flask generator for MJPEG would therefore never reach the browser. MJPEG, snapshots, MPEG-TS and legacy HLS are native Tornado handlers registered through `octoprint.server.http.routes`. They check access with OctoPrint's `access_validation_factory`, or with a stream token. See [ADR 0002](adr/0002-tornado-stream-routes.md).

### Authentication

MediaMTX is set to `authMethod: http` and calls `POST /plugin/octoptz/media_auth`. That endpoint only answers requests from localhost. `streaming/access.py` decides each request:

- The internal user `octoptz` (FFmpeg ingest, frame tap, recorder) is always allowed.
- Publishing needs the publisher password.
- Reading needs one of: the viewer password, a stream token (user `token`, the token as password, or `?token=`), an OctoPrint session token minted for WebRTC in the tab, or `open_read` mode.

Stream tokens are stored only as SHA-256 hashes and can be revoked individually.

## Tracking

```
frame tap ──JPEG──▶ vision worker ──box──▶ CameraTracker ──▶ PTZController ──▶ Camera (auto priority)
                       (detector)            │  loss policy       dead zone, hysteresis, smoothing,
G-code hook ──▶ PrinterTelemetry ────────────┘  (hold/overview/   rate limit, cooldown, damping,
                                                 telemetry aim)    confidence gate
```

- The tracker keeps **one frame in flight**. When the worker is slow, OctoPTZ drops frames instead of queueing them, so latency stays bounded.
- Detectors per mode:
  - `follow_printhead`: motion and a template.
  - `follow_print`: a persistence accumulator against a reference frame, with phase-correlation alignment so the camera's own movement doesn't count as change.
  - `follow_layer`: the top band of the print.
  - `custom`: a template tracker with re-acquisition across the whole frame.
- Movement direction calibration makes small known moves and measures the image shift. That gives the gain and sign the controller uses.

## Process supervision

Every child process is started in its own session, with `nice` and (on Linux) `PR_SET_PDEATHSIG`, and its PID is written to a pidfile.

- On startup OctoPTZ removes orphans from a previous crash. It only kills processes whose command line matches what it would have started.
- Crashed children restart with exponential backoff. After repeated failures a child is marked *failed* and appears in Diagnostics.
- stderr tails are kept for diagnostics, with secrets removed.

## Settings and secrets

`settings.py` holds the schema and validation. Secrets (passwords, tokens, stream keys) are replaced with a mask in `on_settings_load`. `on_settings_save` puts the stored values back for any field still showing the mask. Exports leave secrets out unless the user asks for them. Logs and diagnostic reports go through `security.redact`.
