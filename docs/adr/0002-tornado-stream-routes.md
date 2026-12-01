# ADR 0002 — Endless HTTP streams as Tornado handlers

**Status:** accepted (0.1.0)

## Context

OctoPrint serves plugin blueprints through Flask inside Tornado's `WSGIContainer` (`octoprint.server.util.tornado.WsgiInputContainer`). That container collects the complete WSGI response before writing it. A Flask generator for `multipart/x-mixed-replace` MJPEG, or for an MPEG-TS stream, never ends, so the browser would never receive a byte. It would also tie up a WSGI worker thread for good.

## Decision

Register the stream endpoints through the `octoprint.server.http.routes` hook as native Tornado `RequestHandler`s, mounted under `/plugin/octoptz/stream/…`:

- `/stream/<cam>/mjpeg` subscribes to the frame tap and writes parts asynchronously
- `/stream/<cam>/snapshot.jpg` returns the latest tap frame, or waits for the first one
- `/stream/<cam>/live.ts` runs an FFmpeg remux as a `tornado.process.Subprocess` and streams its stdout
- `/stream/<cam>/hls/<file>` serves legacy MPEG-TS HLS segments

Access is checked with OctoPrint's `access_validation_factory` and the `PLUGIN_OCTOPTZ_VIEW` permission. A `?token=` stream token is accepted for clients that can't log in. Everything else (control, settings, diagnostics) stays in the Flask blueprint, with OctoPrint's CSRF protection.

## Consequences

- Streams flow without buffering. The end-to-end test checks that three MJPEG parts and MPEG-TS sync bytes arrive through a real OctoPrint server.
- Viewer limits apply per handler (`max_http_viewers`).
