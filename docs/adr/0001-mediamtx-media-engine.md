# ADR 0001 — MediaMTX as the media engine

**Status:** accepted (0.1.0)

## Context

The spec asks for input from and output to RTSP, RTMP/RTMPS, SRT, WebRTC (WHIP/WHEP), HLS and LL-HLS, plus MJPEG, snapshots and HTTP video. No protocol may be silently dropped. Writing these in Python inside OctoPrint is not realistic, and would put heavy media work in the printer's process.

## Options considered

| Option | Protocols | Licence | Notes |
|---|---|---|---|
| **MediaMTX** v1.21.4 | RTSP(S), RTMP(S), SRT, WebRTC WHIP/WHEP, HLS/LL-HLS, recording, forwarding | MIT | single static binary for every Pi/x86 architecture; HTTP auth callback; config hot-reload; control API |
| go2rtc v1.10.0 | RTSP, WebRTC, MSE, HLS (not LL-HLS), RTMP in, limited SRT | MIT | very good for WebRTC from cameras; weaker on outbound RTMP/SRT and recording |
| GStreamer pipelines | everything, in principle | LGPL | heavy dependencies, hard to install through Plugin Manager, pipeline per protocol |
| FFmpeg only | most protocols, but one process per output | LGPL/GPL | no serving: it can push, but cannot act as an RTSP/WebRTC/HLS server |

## Decision

Use **MediaMTX** for protocol serving, forwarding and recording. Use **FFmpeg** only where encoding or decoding is needed (USB/MJPEG/JPEG ingest, the JPEG frame tap, MPEG-TS over HTTP, legacy HLS).

MediaMTX is not bundled: the official release is downloaded on request and its SHA-256 is verified against the release's `checksums.sha256`. That keeps the wheel small and avoids redistributing binaries.

## Consequences

- One extra binary to install, which the wizard and Diagnostics handle.
- MediaMTX's HTTP auth callback lets OctoPTZ keep all authorisation decisions in one place (`streaming/access.py`).
- Config changes are written to a file that MediaMTX hot-reloads, so cameras that didn't change aren't interrupted.
- The MediaMTX version is pinned (`MEDIAMTX_VERSION`). Upgrades go through a release that runs the integration tests.
