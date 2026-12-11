# Security Policy – OctoPTZ

OctoPTZ runs inside OctoPrint, controls motorised cameras, and serves video on network ports. A weakness could expose a live view of someone's home or workshop, or let a stranger move their camera. Please take security reports seriously, and report privately.

---

## Reporting a Vulnerability

- **Do not open a public issue.**
- Use GitHub's **Private Vulnerability Reporting** (Security tab → *Report a vulnerability*).
- Include:
  - a description of the issue and its impact
  - steps to reproduce
  - the affected version(s)
  - logs or a Diagnostics report (secrets are removed automatically; check anyway)

Please allow reasonable time for a fix before disclosing publicly.

---

## Supported Versions

Security fixes go into the latest release. Older versions may not receive patches.

---

## Security Model

### Network exposure

- MediaMTX's media ports (RTSP, RTMP, SRT, WebRTC, HLS) bind to **127.0.0.1** by default. LAN access is an explicit choice under Settings → OctoPTZ → Security.
- The MediaMTX control API always binds to 127.0.0.1 and needs the internal password.
- The MediaMTX auth callback (`/plugin/octoptz/media_auth`) only answers requests from localhost.
- **Never expose OctoPrint or the media ports directly to the internet.** Use a VPN (WireGuard, Tailscale) or OctoPrint's recommended remote-access options.

### Authentication

- Everything served by OctoPrint uses OctoPrint's own users and the seven `PLUGIN_OCTOPTZ_*` permissions. Changes from a logged-in browser require OctoPrint's CSRF token.
- Media ports need one of:
  - the viewer password,
  - a stream token (stored only as a SHA-256 hash; revocable; can be limited to certain cameras),
  - a short-lived HMAC session token minted for the logged-in user.

  The *open read* mode turns this check off and is labelled as such in the UI.
- Publishing into OctoPTZ needs the separate publisher password.

### Secrets

- Camera passwords, API keys, stream keys and internal credentials are masked in the settings API, left out of configuration exports unless explicitly requested, and removed from logs and diagnostic reports.
- The MediaMTX config file (which contains the internal password) is written with mode 0600.
- **Known limitation:** for cameras ingested through FFmpeg from an authenticated URL, the URL with its credentials is in FFmpeg's command line, which other local users can see with `ps`. JPEG-polling sources pass credentials through the environment instead.

### Input handling

- Camera URLs are checked against an allow-list of schemes per input type. Link-local and cloud-metadata addresses, multicast, control characters and option-like values are refused.
- HTTP PTZ templates may only address paths on the configured camera host. Redirects are not followed, and only a fixed set of template fields is allowed.
- Device paths, preset tokens, camera ids and audio device names are validated. OctoPTZ starts its own processes with argument lists, never through a shell. The on-demand video variants are an exception: MediaMTX runs their FFmpeg command string through `/bin/sh`, so OctoPTZ quotes every value in it, and the only values are the FFmpeg path, a camera id (lowercase letters, digits, `-` and `_`) and a generated password (URL-safe characters).
- Recording downloads are confined to the recordings folder (path traversal is refused).

### Processes

- MediaMTX, FFmpeg and the vision worker run as the OctoPrint user (never root), at lower priority, in their own process groups. The vision worker has a memory limit.
- MediaMTX is downloaded only on request, from the official GitHub release, and its SHA-256 is checked against the release's checksum file.

---

## Privacy

Cameras may record people. Respect local laws about recording audio and video, especially audio. OctoPTZ never sends video, telemetry or usage data anywhere you haven't configured yourself.
