# Protocol matrix

Ports are defaults and can be changed in Settings → OctoPTZ → Streaming outputs. Media ports bind to `127.0.0.1` until LAN access is enabled under Security.

## Inputs

| Input | `video.type` | Path into OctoPTZ | Re-encoded? | Tested |
|---|---|---|---|---|
| USB/UVC camera | `usb` | FFmpeg (V4L2) → H.264 → MediaMTX | yes (H.264 passthrough possible) | code path only; no USB camera on the test host |
| MJPEG over HTTP | `mjpeg` | FFmpeg → H.264 | yes | unit (FFmpeg command) |
| HTTP video (any FFmpeg-readable URL) | `http` | FFmpeg → H.264 | yes | unit (FFmpeg command) |
| JPEG snapshot URL | `jpeg` | snapshot worker → FFmpeg → H.264 | yes | unit (FFmpeg command; credentials kept out of argv) |
| RTSP / RTSPS | `rtsp` | MediaMTX pulls | no | config unit-tested |
| RTMP / RTMPS | `rtmp` | MediaMTX pulls | no | config unit-tested |
| SRT | `srt` | MediaMTX pulls | no | config unit-tested |
| HLS / LL-HLS | `hls` | MediaMTX pulls | no | config unit-tested |
| WebRTC (WHEP source) | `webrtc` | MediaMTX pulls (`whep://`/`wheps://`) | no | config unit-tested |
| Push: RTSP, RTMP, SRT, WebRTC WHIP | `push` | camera/encoder publishes as user `publisher` | no | **end-to-end** (RTSP publish in the integration and OctoPrint tests) |

## Outputs

| Output | URL shape | Default port | Served by | Tested end-to-end |
|---|---|---|---|---|
| RTSP | `rtsp://host:8554/<cam>` | 8554 | MediaMTX | ✔ read with FFmpeg |
| RTSPS | `rtsps://host:8322/<cam>` | 8322 | MediaMTX (needs a certificate) | config only |
| RTMP | `rtmp://host:1935/<cam>` | 1935 | MediaMTX | config only |
| RTMPS | `rtmps://host:1936/<cam>` | 1936 | MediaMTX (needs a certificate) | config only |
| SRT | `srt://host:8890?streamid=read:<cam>` | 8890 | MediaMTX | config only |
| WebRTC (WHEP) | `http://host:8889/<cam>/whep` | 8889 (+8189/udp) | MediaMTX | config only; browser playback not automated |
| HLS / LL-HLS | `http://host:8888/<cam>/index.m3u8` | 8888 | MediaMTX | config only |
| Legacy HLS (MPEG-TS) | `/plugin/octoptz/stream/<cam>/hls/index.m3u8` | OctoPrint | FFmpeg + Tornado | not yet tested |
| MJPEG | `/plugin/octoptz/stream/<cam>/mjpeg` | OctoPrint | frame tap + Tornado | ✔ through real OctoPrint |
| JPEG snapshot | `/plugin/octoptz/stream/<cam>/snapshot.jpg` | OctoPrint | frame tap + Tornado | ✔ through real OctoPrint |
| HTTP video (MPEG-TS) | `/plugin/octoptz/stream/<cam>/live.ts` | OctoPrint | FFmpeg + Tornado | ✔ through real OctoPrint |
| Player page | `/plugin/octoptz/player/<cam>` | OctoPrint | WebRTC with MJPEG fallback | ✔ page renders |
| Video-only variant | any of the above with `<cam>-video` | | MediaMTX on demand | ✔ read with FFmpeg |
| Opus-audio variant | `<cam>-opus` | | MediaMTX on demand (AAC → Opus) | config only |
| Publish to YouTube/Twitch/RTMP/SRT | target URL + key | | MediaMTX `forward` | config only (no external service contacted in tests) |

"Config only" means the generated MediaMTX configuration is unit-tested and MediaMTX accepted it at start-up in the integration test, but no client read that protocol during automated tests.
