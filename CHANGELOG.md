# Changelog

All notable changes to OctoPTZ are recorded here. This project follows [Semantic Versioning](https://semver.org/) and the [Keep a Changelog](https://keepachangelog.com/) format.

## [0.1.2] — 2026-12-11

### Fixed

- The OctoPTZ tab no longer stays on "connecting" with a black picture and no stream outputs when the page is opened directly on the OctoPTZ tab (for example after a reload or an update). The player now starts as soon as the camera list arrives. Found on the Raspberry Pi 4 while updating to 0.1.1.
- Stream output URLs in the OctoPTZ tab use most of the column width instead of wrapping a few characters per line.
- Installing MediaMTX while offline (or with GitHub unreachable) now shows a clear message instead of a server error.
- *Settings → Recording → Storage limit* now works: every 10 minutes the oldest recordings are deleted while the folder is over the limit. Before, the setting was saved but ignored.
- *Start browser playback muted* is now honoured. Before, playback always started muted.
- The browser player page used a template name that OctoPrint 2.1 will no longer accept. The end-to-end test now fails on any OctoPrint deprecation warning that mentions OctoPTZ.
- The MPEG-TS viewer count and FFmpeg command existed twice; there is now one implementation, used by the HTTP stream and the tests.
- Values in the command strings MediaMTX runs through the shell are quoted. They were already restricted to safe characters, so this is defence in depth. SECURITY.md said no shell is ever involved; it now describes this case accurately.
- A printer type other than Cartesian, CoreXY, bed-slinger or delta is refused.

### Changed

- Project layout follows the [OctoPrint cookiecutter template](https://github.com/OctoPrint/cookiecutter-octoprint-plugin): `setup.py` (licence), `MANIFEST.in`, `babel.cfg`, `.editorconfig`, `Taskfile.yml`, `translations/`, `extras/octoptz.md` (plugin repository listing) and GitHub issue forms.
- The minimum OctoPrint version is now stated as 2.0, the only version tested (2.0.2).
- `main` only holds the latest release; development happens on `develop`.
- Removed code that nothing used (an unused frame generator, MediaMTX API helpers, write-only attributes) and the unused `max_bandwidth_kbps` setting, which had no control and no effect.
- The setup wizard explains exactly what *Install MediaMTX* does (official release from github.com over HTTPS, SHA-256 checked, one file in OctoPrint's data folder, no administrator rights) and how to install it yourself instead. It also states that OctoPTZ never runs `sudo` or installs system packages.

## [0.1.1] — 2026-12-04

First run on real hardware: a Raspberry Pi 4 with OctoPi and a Logitech C920.

### Fixed

- The OctoPTZ tab no longer shows "Failed to fetch" under the video when OctoPrint is opened from another computer. While media services only listen on the OctoPrint host (the default), the tab goes straight to MJPEG instead of trying WebRTC it can't reach. Other WebRTC failures now say so plainly.
- FFmpeg's repeated "deprecated pixel format" warning from MJPEG cameras no longer fills the worker log in Diagnostics, so real errors stay visible.

### Changed

- The status API reports `local_only`.
- README, compatibility and performance docs record the Raspberry Pi 4 results.

## [0.1.0] — 2026-11-30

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
