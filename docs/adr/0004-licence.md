# ADR 0004 — AGPL-3.0-or-later

**Status:** accepted (0.1.0)

## Context

OctoPrint is AGPLv3. OctoPrint plugins run in OctoPrint's process and import its modules. The plugin ecosystem generally uses AGPL-compatible licences, and OctoPrint's plugin repository expects one.

## Decision

License OctoPTZ under **AGPL-3.0-or-later**.

## Dependencies

| Component | Licence | How it is used |
|---|---|---|
| OctoPrint | AGPL-3.0 | host application |
| requests, pyserial, psutil | Apache-2.0 / BSD / BSD | Python dependencies |
| paho-mqtt | EPL-2.0 / EDL-1.0 | Python dependency (the EDL is BSD-style and GPL-compatible) |
| opencv-python-headless, numpy | Apache-2.0 / BSD | optional extra (`[tracking]`) |
| MediaMTX | MIT | separate program, downloaded on request, not bundled |
| FFmpeg | LGPL-2.1+ / GPL | separate program from the OS, not bundled |
