# Wyze Cam Pan

Wyze cameras have no local PTZ or video API. OctoPTZ drives them through [Docker Wyze Bridge](https://github.com/mrlt8/docker-wyze-bridge), a separate open-source project that you run yourself.

> **Status:** 🧪 the driver is unit-tested against the bridge's documented API. It has not been tested with a real Wyze Cam Pan yet.

## What you need

- Docker Wyze Bridge running on any machine on your network. The machine needs Docker; OctoPrint's host does not.
- Your Wyze account. The bridge logs in to Wyze's cloud once to get the camera's credentials. Video and PTZ then go to the camera on your LAN.
- The bridge's API key (`WB_API`), shown in the bridge's web UI.

## Set up in OctoPTZ

1. **Video:** type `rtsp`, URL `rtsp://<bridge-host>:8554/<camera-name>`. The bridge also offers WebRTC and HLS; any of them works.
2. **PTZ control:** driver *Wyze Cam Pan via Docker Wyze Bridge*:
   - host `<bridge-host>:5000`
   - camera name as the bridge shows it in URI form (e.g. `pan-cam`)
   - API key
3. Press **Test → PTZ movement**.

## What works

| Feature | Supported | How |
|---|---|---|
| Pan 0–350°, tilt 0–40° | ✔ | `ptz_position` (absolute) and `rotary_degree` (relative) |
| Position feedback | ✔ | `GET ptz_position` |
| Continuous movement / hold-to-move | ✗ | Wyze moves in discrete steps. The pad sends small relative moves instead |
| Zoom | ✗ | the camera has no zoom |
| Native presets | ✗ | OctoPTZ stores presets itself, because the camera has absolute moves and reports its position |
| Microphone on/off | ✗ | |

Moves are slow (around one second each), so set **Max moves per second** to 0.5–1 and use a larger dead zone for tracking.
