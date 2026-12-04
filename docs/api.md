# REST API

All endpoints are under `/plugin/octoptz/`. Authenticate the way OctoPrint itself does:

- an API key (`X-Api-Key` header), or
- a logged-in browser session, which must send the `X-CSRF-Token` header on POST and DELETE.

Bodies are JSON. Errors come back as `{"error": "…"}` with status 400, 403 or 404.

## Permissions

| Permission | Allows |
|---|---|
| `PLUGIN_OCTOPTZ_VIEW` | status, live view, snapshot, MJPEG/MPEG-TS/HLS through OctoPrint, player page |
| `PLUGIN_OCTOPTZ_CONTROL` | move the camera, click-to-centre, presets |
| `PLUGIN_OCTOPTZ_TRACKING` | change tracking mode, resume after a manual override |
| `PLUGIN_OCTOPTZ_STREAMS` | see output URLs with credentials, stream tokens |
| `PLUGIN_OCTOPTZ_RECORDINGS` | start/stop recording, snapshots to disk, list/download/delete recordings |
| `PLUGIN_OCTOPTZ_CAMERAS` | discovery, camera tests, calibration, driver list |
| `PLUGIN_OCTOPTZ_ADMIN` | diagnostics, MediaMTX install/restart, credential rotation, config import/export |

Admins have all of them. Give viewers and operators only what they need under Settings → Access Control.

## Endpoints

| Method | Path | Permission | Body / query | Result |
|---|---|---|---|---|
| GET | `status` | VIEW | | cameras (capabilities, position, tracking, stream health), printer telemetry, media engine, `local_only` (media services listen only on the OctoPrint host) |
| POST | `cameras/<id>/ptz` | CONTROL | `{"op": "continuous"\|"stop"\|"absolute"\|"relative"\|"home"\|"overview", "pan", "tilt", "zoom", "speed"}` | `{"ok": true}` |
| POST | `cameras/<id>/click` | CONTROL | `{"x": 0…1, "y": 0…1}` | centres the camera on that point |
| GET | `cameras/<id>/position` | VIEW | | `{"pan", "tilt", "zoom"}` (needs position feedback) |
| POST | `cameras/<id>/presets` | CONTROL | `{"action": "goto"\|"save"\|"delete"\|"rename"\|"assign", "name", "new_name", "event"}` | presets |
| POST | `cameras/<id>/tracking` | TRACKING | `{"mode": "off"\|"follow_print"\|"follow_layer"\|"follow_printhead"\|"custom"\|"manual"\|"overview", "target": [x, y, w, h]}` | tracking status |
| POST | `cameras/<id>/resume` | TRACKING | | ends a manual override |
| POST | `cameras/<id>/recording` | RECORDINGS | `{"enabled": bool}` | |
| POST | `cameras/<id>/snapshot` | RECORDINGS | | saves a JPEG, returns its path |
| POST | `cameras/<id>/microphone` | CONTROL | `{"enabled": bool}` | only where the camera's protocol supports it |
| GET | `cameras/<id>/outputs` | VIEW (STREAMS for `?reveal=1`) | `reveal=1` | output URLs and client guides |
| POST | `cameras/<id>/test` | CAMERAS | `{"what": "video"\|"audio"\|"ptz"}` | test result |
| POST | `cameras/<id>/calibrate` | CAMERAS | `{"step": …}` | see the calibration wizard |
| POST | `session_token` | VIEW | | short-lived token for WebRTC in the browser |
| GET/POST | `tokens` | STREAMS | POST `{"name", "cameras": []}` | the new token is returned **once** |
| DELETE | `tokens/<token_id>` | STREAMS | | revokes |
| POST | `credentials/rotate` | ADMIN | `{"which": "read_password"\|"publish_password"}` | |
| GET | `drivers` | CAMERAS | | driver list with config schemas |
| GET | `discover` | CAMERAS | `network=0` skips the ONVIF network search | USB, ONVIF and audio devices |
| GET | `recordings` | RECORDINGS | `camera=` | file list and storage use |
| GET/DELETE | `recordings/file` | RECORDINGS | `path=` | download or delete |
| GET | `diagnostics` | ADMIN | | dependencies, workers, encoders |
| GET | `diagnostics/report` | ADMIN | | downloadable report, secrets removed |
| POST | `media/install` | ADMIN | | downloads MediaMTX and verifies its SHA-256 |
| POST | `media/restart` | ADMIN | | |
| GET | `config/export` | ADMIN | `secrets=1` to include credentials | |
| POST | `config/import` | ADMIN | an export | |
| GET | `player/<id>` | VIEW or `?token=` | `muted=0` | clean player page |

## Streams served by OctoPrint

| Path | Content |
|---|---|
| `stream/<id>/mjpeg` | `multipart/x-mixed-replace` MJPEG |
| `stream/<id>/snapshot.jpg` | latest JPEG |
| `stream/<id>/live.ts` | MPEG-TS over HTTP |
| `stream/<id>/hls/index.m3u8` | legacy MPEG-TS HLS (when enabled) |

Each one accepts an OctoPrint session or API key with VIEW, or `?token=<stream token>`.

## Socket messages

OctoPTZ sends plugin messages (`onDataUpdaterPluginMessage`, plugin `octoptz`) shaped `{"type": …, "data": {…}}`, where type is one of:

| Type | Sent when |
|---|---|
| `connected` | a camera (re)connects and its capabilities are known |
| `override` | a manual command pauses tracking, or tracking resumes |
| `event` | OctoPrint reported a print event OctoPTZ reacts to (`{"event": name}`) |
| `progress` | print progress changed (`{"progress": percent}`) |
| `error` | a camera command failed (`{"camera", "op", "error"}`) |
