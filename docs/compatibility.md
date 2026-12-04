# Camera compatibility

**Status key**

| Status | Meaning |
|---|---|
| ✅ verified | Tested with the physical camera by a maintainer or a reporter, with firmware and the working features recorded |
| 🟡 expected | The driver follows the camera's published protocol; not yet tested on hardware |
| 🧪 simulated | Covered only by the simulated head and unit tests on protocol bytes |
| ❌ not supported | Known not to work, with the reason |

> **No motorised PTZ camera is ✅ verified yet.** The only verified camera is a plain webcam (video only). Every PTZ entry below is 🟡 or 🧪. Please send a [camera report](https://github.com/maxhayim/OctoPrint-OctoPTZ/issues/new?template=camera_report.md) to move a camera up.

## Verified

| Camera | Host | OctoPTZ | Video in | Control | Result |
|---|---|---|---|---|---|
| Logitech C920 (USB webcam, no motors) | Raspberry Pi 4 Model B, OctoPi 1.1.0, OctoPrint 2.0.2 | 0.1.0 | OctoPi's webcam MJPEG stream | none (video only) | ✅ H.264 via `h264_v4l2m2m`, MJPEG ~10 fps, snapshots, OctoPrint webcam in the Control tab. PTZ not applicable. |

## By protocol

| Driver | Tested with | Pan/Tilt | Zoom | Absolute | Position | Presets | Status |
|---|---|---|---|---|---|---|---|
| ONVIF | unit tests (WS-Security known vector, SOAP parsing) | ✔ | reported, type unknown | if camera supports | if camera supports | native | 🧪 |
| USB UVC/V4L2 | unit tests (`v4l2-ctl` output parsing) | ✔ | reported, type unknown | if camera supports | ✔ when absolute | software | 🧪 |
| VISCA serial/TCP/UDP/Sony IP | unit tests (exact command bytes, reply parsing) | ✔ | optical | ✔ | ✔ | native | 🧪 |
| Generic HTTP/REST | unit tests (template rendering, host lock) | declared | declared | declared | via JSON field | via templates | 🧪 |
| Amcrest/Dahua | unit tests (status parsing) | ✔ | reported, type unknown | ✔ | ✔ | native | 🧪 |
| Reolink | unit tests (login, PtzCtrl, presets, error codes) | ✔ | reported, type unknown | — | — | native | 🧪 |
| MQTT | unit tests (fake client: templates, wildcards refused, state topic) | declared | declared | declared | via state topic | via templates | 🧪 |
| Wyze via Docker Wyze Bridge | unit tests (fake bridge: position, absolute, relative) | ✔ | none | ✔ | ✔ | software | 🧪 |
| Simulated | full end-to-end in OctoPrint | ✔ | ✔ | ✔ | ✔ | ✔ | testing only |

## PTZ camera models (all 🟡 expected)

| Camera | Video | Control driver | Notes |
|---|---|---|---|
| OBSBOT Tiny / Tiny 2 / Meet (USB) | USB | UVC | UVC pan/tilt/zoom controls |
| Logitech PTZ Pro 2, Rally | USB | UVC | |
| AVer, PTZOptics, Sony SRG/BRC, Lumens, BirdDog, Marshall | RTSP | VISCA over IP (TCP/UDP) or ONVIF | Sony units: use the "Sony VISCA-over-IP" framing |
| Any ONVIF Profile S PTZ camera (Hikvision, Axis, Tapo C2xx, Annke, …) | RTSP | ONVIF | Tapo: enable the camera account in the Tapo app |
| Amcrest / Dahua PTZ | RTSP | Amcrest | |
| Reolink E1 / E1 Zoom / RLC-823A | RTSP | Reolink | |
| Wyze Cam Pan v1/v2/v3 | RTSP (from the bridge) | Wyze | needs Docker Wyze Bridge, see [cameras/wyze.md](cameras/wyze.md) |
| DIY servo heads (ESPHome, Tasmota) | any | MQTT or HTTP | see [cameras/http-mqtt.md](cameras/http-mqtt.md) |
| Plain webcams (no motors) | USB / any | none | video, streaming, snapshots and timelapse only; ✅ Logitech C920 verified (above) |

## Reporting

A camera moves to ✅ when a report includes:

- the model and firmware
- the driver and its settings (no passwords)
- which of these worked: pan, tilt, zoom, absolute, relative, continuous, position, presets
- what tracking looked like after calibration
- a Diagnostics report (secrets are removed automatically)
