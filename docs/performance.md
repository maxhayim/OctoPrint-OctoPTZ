# Performance

## Profiles

| Profile | Encode (USB/MJPEG/JPEG sources) | Frame tap (MJPEG, snapshots, tracking) | Meant for |
|---|---|---|---|
| Low resource | 10 fps, 1000 kbit/s, x264 `ultrafast` | 5 fps, 960 px | Raspberry Pi 3, Zero 2 W |
| Balanced | 15 fps, 2000 kbit/s, x264 `veryfast` | 10 fps, 1280 px | Raspberry Pi 4/5 |
| High performance | 30 fps, 4000 kbit/s, x264 `veryfast` | 15 fps, 1920 px | x86 or a desktop-class ARM machine |

Passthrough sources (RTSP, RTMP, SRT, HLS, WebRTC, push) are never re-encoded, so the profile only affects their frame tap.

## What costs CPU

| Work | Cost | When it runs |
|---|---|---|
| MediaMTX relaying | very low | always while streaming is on |
| H.264 encode | high in software, low with a hardware encoder | USB, MJPEG, HTTP and JPEG cameras only |
| Frame tap decode | medium | only while something needs JPEG frames (MJPEG viewer, snapshot, tracking, OctoPrint webcam); stops when idle |
| Vision worker | low to medium | only while tracking; downscaled greyscale, 2–10 fps |
| `-opus` / `-video` variants | low (no video re-encode) | only while someone is watching them |

Hardware encoders, in order of preference: `h264_v4l2m2m` (Raspberry Pi 4 and earlier), `h264_vaapi`, `h264_qsv`, `h264_nvenc`, `h264_videotoolbox` (macOS), `h264_rkmpp` (Rockchip). After those come `libx264` and `libopenh264`. **The Raspberry Pi 5 has no H.264 encoder**, so USB cameras on a Pi 5 are encoded in software. Use a camera that outputs H.264 itself (input format "H.264 (passthrough)") or the Low profile.

## Protecting the print

- All media and vision processes run at `nice +10` in their own process groups.
- The resource guard watches system CPU and memory:
  - above **Slow down tracking above** it lowers the tracking frame rate;
  - above **Pause tracking above** it suspends tracking. Video keeps running.
- The vision worker has a memory limit (Linux) and handles one frame at a time.
- The G-code hook only does arithmetic. It never blocks or does I/O.

## Measurements

### Raspberry Pi 4

Raspberry Pi 4 Model B Rev 1.5 (4 GB), OctoPi 1.1.0 64-bit, OctoPrint 2.0.2, Python 3.11.2, FFmpeg 5.1.6, MediaMTX v1.21.4, default profile, printer connected and idle. One Logitech C920 fed from OctoPi's own webcam stream (MJPEG), no PTZ, tracking off (OpenCV not installed).

| Measure | Result |
|---|---|
| Encoder chosen | `h264_v4l2m2m` (hardware) |
| H.264 bitrate at 640×480 | 0.85–0.88 Mbit/s |
| MJPEG out through OctoPrint | 52 frames in 5 s ≈ 10.4 fps |
| Snapshot | 640×480 JPEG, ~26 KB; the first took ~5.8 s because the frame tap starts on demand |
| Whole-system CPU (OctoPrint, all its plugins, MediaMTX, FFmpeg) | 12.7–15.5% |
| Memory | 13.8% |
| Throttling | none (`0x0`) |

Not measured yet: tracking on a Pi, a Pi 5 (software encoding), several cameras at once.

### Development machine

In the OctoPrint end-to-end test on Apple silicon (macOS), one 640×360 15 fps test stream with Follow Printhead tracking at 4 fps added no visible delay to a virtual-printer job (the job finished normally).

Please share results in an issue: model, profile, camera type, CPU % for OctoPrint, MediaMTX, FFmpeg and the vision worker.
