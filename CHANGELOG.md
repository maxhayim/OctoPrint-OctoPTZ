# Changelog

All notable changes to OctoPTZ are recorded here. This project follows [Semantic Versioning](https://semver.org/) and the [Keep a Changelog](https://keepachangelog.com/) format.

## [0.1.0] — Unreleased

First version.

### Added

- **PTZ drivers:** ONVIF, USB UVC/V4L2, VISCA (serial, USB-serial, TCP, UDP, Sony VISCA-over-IP), generic HTTP/REST, Amcrest/Dahua, Reolink, MQTT, Wyze Cam Pan via Docker Wyze Bridge, and a simulated head for testing.
- **Capabilities:** detected from the camera; unsupported controls are hidden; zoom type is shown only when the protocol reports it.
- **Camera manager:** manual > event > automatic priority, manual override with resume policies, a dead-man stop for hold-to-move, safe bounds, inversion, home and overview.
- **Media engine** (MediaMTX v1.21.4 + FFmpeg):
  - inputs: USB, MJPEG, HTTP, JPEG polling, RTSP, RTMP, SRT, HLS, WebRTC and push;
  - outputs: RTSP(S), RTMP(S), SRT, WebRTC/WHEP, HLS/LL-HLS, legacy HLS, MJPEG, snapshots, MPEG-TS over HTTP and a player page;
  - `-video` (no audio) and `-opus` variants; publishing to YouTube, Twitch or any RTMP/SRT server; fMP4 recording with retention.
- **Tracking:** Follow Print, Follow Layer, Follow Printhead, Custom Target, Manual and Overview, with a vision worker process, a calm controller, target-loss policies and a resource guard.
- **Calibration:** wizard steps for orientation, movement direction (measured), safe bounds, overview and home, plus an optional printer↔camera model.
- **OctoPrint integration:** webcam provider (Control tab, snapshots, timelapse with a preset), 7 permissions, print-event automation, settings in 16 sections, first-run wizard and a Control-tab webcam view.
- **Security:** localhost-only media by default; viewer and publisher credentials; revocable stream tokens; session tokens for WebRTC; secrets masked, left out of exports and removed from logs and diagnostics.
- **Diagnostics:** dependency and encoder detection, worker status, a report with secrets removed, and MediaMTX install with SHA-256 check.
- **Tests:** 75 tests, including real MediaMTX/FFmpeg integration and a full OctoPrint 2.0.2 end-to-end run with the virtual printer.

### Not yet verified

- No physical PTZ camera has been tested. See [docs/compatibility.md](docs/compatibility.md).
- No Raspberry Pi performance measurements.
