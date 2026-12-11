<p align="center">
  <img src="assets/logo.svg" alt="OctoPTZ Logo" width="200"/>
</p>

<p align="center">
  <strong>Follow. Control. Stream.</strong>
</p>

<p align="center">
  <a href="https://octoprint.org/">
    <img src="https://img.shields.io/badge/OctoPrint-2.0%2B-blue" alt="OctoPrint Version">
  </a>
  <a href="https://www.python.org/">
    <img src="https://img.shields.io/badge/Python-3.9%2B-blue" alt="Python Version">
  </a>
  <a href="https://www.gnu.org/licenses/agpl-3.0.html">
    <img src="https://img.shields.io/badge/License-AGPL--3.0-green" alt="License">
  </a>
  <img src="https://img.shields.io/badge/Platform-Linux%20%7C%20OctoPi%20%7C%20macOS-lightgrey" alt="Platform">
</p>

<h1>OctoPTZ</h1>

<p>OctoPTZ is a native OctoPrint plugin for pan-tilt-zoom (PTZ) cameras. It moves a real motorised camera to follow your print, gives you manual PTZ controls and presets inside OctoPrint, and serves the camera's video to OctoPrint, OBS, VLC, Home Assistant, YouTube and other apps over many streaming protocols.</p>

<p>Everything is one plugin installed through OctoPrint's Plugin Manager. There's no separate app, no companion plugin, no Docker and no second login: OctoPTZ uses OctoPrint's own users and permissions.</p>

<p>Video and PTZ control are set up separately. A camera can send its video over RTSP while it is steered over VISCA, HTTP or MQTT, or the other way round.</p>

> [!IMPORTANT]
> **Hardware status:** OctoPTZ runs on a real Raspberry Pi 4 (OctoPi 1.1.0, OctoPrint 2.0.2) with a Logitech C920 webcam and a real printer: video, snapshots, MJPEG and the OctoPrint webcam integration work there (see <a href="#tested-on">Tested On</a>). **Motorised pan/tilt/zoom has not been tried on a physical PTZ camera yet.** The PTZ drivers follow the published protocols and pass their tests against a simulated head, but every PTZ model in the <a href="docs/compatibility.md">compatibility matrix</a> is still *expected*, not *verified*. If you try one, please <a href="https://github.com/maxhayim/OctoPrint-OctoPTZ/issues/new?template=camera_report.md">report it</a>.

> [!NOTE]
> **AI involvement:** OctoPTZ was developed with Claude (Anthropic) from my own specification. It is listed as `ai-developed`. I maintain it and test it on my own hardware.

<h2>Screenshots</h2>

<p>Taken on a Raspberry Pi 4 running OctoPi 1.1.0 and OctoPrint 2.0.2.</p>

<p align="center">
  <img src="assets/screenshots/tab-pi4.png" alt="The OctoPTZ tab on a Raspberry Pi 4 with a Logitech C920: live MJPEG view, stream outputs and status" width="600"/>
</p>
<p align="center"><em>The OctoPTZ tab with a Logitech C920 (a plain webcam, so no PTZ controls): live view, stream outputs and status. The Pi's address is blurred.</em></p>

<p align="center">
  <img src="assets/screenshots/diagnostics-pi4.png" alt="OctoPTZ diagnostics on a Raspberry Pi 4: OctoPrint 2.0.2, FFmpeg 5.1.6, MediaMTX v1.21.4, hardware encoder h264_v4l2m2m" width="700"/>
</p>
<p align="center"><em>Diagnostics on the Pi: hardware H.264 encoder found, and the one-line command to install OpenCV for tracking</em></p>

<p align="center">
  <img src="assets/screenshots/settings-general.png" alt="OctoPTZ settings, General section, with all 16 setting sections listed" width="700"/>
</p>
<p align="center"><em>Settings: all 16 sections live inside OctoPrint's own settings dialog</em></p>

<h2>Signal Flow Overview</h2>

<pre>
  Camera video in                          OctoPTZ (inside OctoPrint)                       Video out
  ───────────────                ┌──────────────────────────────────────────┐        ─────────────────────
  USB / UVC ──────┐              │                                          │   ┌──▶ OctoPTZ tab (WebRTC)
  MJPEG / HTTP ───┤  FFmpeg ──▶  │     MediaMTX media engine (subprocess)   │───┼──▶ RTSP / RTSPS
  JPEG snapshots ─┘  (encode)    │                                          │   ├──▶ RTMP / RTMPS
  RTSP / RTMP ────┐              │   frame tap ──▶ MJPEG, snapshots,        │   ├──▶ SRT
  SRT / HLS ──────┤  (passthru)  │                 OctoPrint webcam,        │   ├──▶ WebRTC (WHEP)
  WebRTC (WHEP) ──┤ ──────────▶  │                 timelapse                │   ├──▶ HLS / LL-HLS
  Push (publish) ─┘              │        │                                 │   ├──▶ MJPEG / snapshot
                                 │        ▼                                 │   ├──▶ HTTP video (MPEG-TS)
                                 │   vision worker (subprocess, OpenCV)     │   └──▶ YouTube / Twitch
                                 │        │  target box                     │
                                 │        ▼                                 │
  Printer G-code / events ─────▶ │   tracking controller ──▶ camera manager │
                                 └────────────────────────────┬─────────────┘
                                                              │  PTZ commands
                                         ┌────────────────────┴─────────────────────────┐
                                         ONVIF · UVC/V4L2 · VISCA · HTTP/REST · Amcrest
                                         · Reolink · MQTT · Wyze (via Docker Wyze Bridge)
</pre>

<h2>Features</h2>

<ul>
  <li><strong>Physical PTZ control.</strong> Drivers for ONVIF, USB UVC/V4L2, VISCA (serial, USB-serial, TCP, UDP and Sony VISCA-over-IP), generic HTTP/REST, Amcrest/Dahua, Reolink, MQTT and Wyze Cam Pan (via Docker Wyze Bridge). OctoPTZ detects what a camera can do and hides controls it doesn't support. It never fakes pan, tilt or zoom by cropping the picture.</li>
  <li><strong>Automatic tracking.</strong> Modes are Follow Print, Follow Layer, Follow Printhead, Custom Target (draw a box), Manual and Overview. Dead zone, smoothing, hysteresis, rate limits, a cooldown and oscillation damping keep the movement calm. Under load OctoPTZ slows tracking down first and then pauses it, so printing always comes first.</li>
  <li><strong>Manual control.</strong> A hold-to-move pad, keyboard shortcuts and click-to-centre. If the browser disappears, a dead-man timer stops the camera. Manual moves override tracking, which then resumes on the policy you choose.</li>
  <li><strong>Presets.</strong> OctoPTZ uses the camera's own presets where it has them, or stores positions itself for cameras with absolute positioning and position feedback. Presets can be recalled on print events and before each timelapse frame.</li>
  <li><strong>Streaming gateway.</strong> One camera input is offered as RTSP(S), RTMP(S), SRT, WebRTC (WHEP), HLS/LL-HLS, legacy HLS, MJPEG, JPEG snapshots and HTTP MPEG-TS. Every camera also gets a <code>-video</code> variant with no audio, and AAC cameras get an <code>-opus</code> variant for WebRTC. Streams can be pushed to YouTube, Twitch or any RTMP/SRT server.</li>
  <li><strong>Audio, three separate switches:</strong> playback in your browser, audio in the redistributed streams (globally, per camera and per publish target), and the camera's own microphone where its protocol allows it.</li>
  <li><strong>OctoPrint integration.</strong> OctoPTZ cameras show up as OctoPrint webcams (Control tab, snapshots, timelapse). It adds seven permissions, reacts to print events, and has a settings dialog with 16 sections and a first-run wizard.</li>
  <li><strong>Recording.</strong> Continuous or event-triggered fragmented-MP4 recording with segmenting, retention and a storage limit; JPEG snapshots; downloads from the tab.</li>
  <li><strong>Calibration wizard</strong> for orientation, movement direction (measured automatically from two test moves), safe bounds, overview and home, and an optional printer↔camera model.</li>
  <li><strong>Security.</strong> Media ports bind to localhost by default. Stream access needs a viewer password, a revocable token or an OctoPrint session. Credentials are masked in the settings API, left out of exports unless you ask, and removed from logs and diagnostics.</li>
  <li><strong>Diagnostics.</strong> Checks for dependencies and hardware encoders, per-worker status, a downloadable report with secrets removed, and one-click installation of MediaMTX (the SHA-256 is verified).</li>
  <li><strong>Extensible.</strong> A new camera protocol is one small Python class: see <a href="docs/developer/drivers.md">Writing a driver</a>.</li>
</ul>

<h2>Requirements</h2>

<ul>
  <li>OctoPrint 2.0 or newer (developed and tested on 2.0.2; older versions are untested), Python 3.9+.</li>
  <li><strong>FFmpeg</strong> — already on OctoPi; otherwise <code>sudo apt install ffmpeg</code>.</li>
  <li><strong>MediaMTX</strong> — the <em>Install MediaMTX</em> button in Settings → OctoPTZ downloads the official release for your machine into the plugin's data folder. No root needed.</li>
  <li><strong>OpenCV</strong> (optional, for tracking): <code>pip install "OctoPrint-OctoPTZ[tracking]"</code> in OctoPrint's virtualenv. Diagnostics shows the exact command.</li>
  <li>USB cameras: <code>v4l-utils</code> (for UVC PTZ) and <code>alsa-utils</code> (to list microphones).</li>
</ul>

<p>Rough sizing: a Raspberry Pi 4 handles one camera with tracking on the <em>Balanced</em> profile. Passthrough sources (RTSP, RTMP, SRT, HLS, WebRTC) cost almost no CPU. USB, MJPEG and JPEG sources have to be encoded to H.264, which the Pi 4 does in hardware but the <strong>Pi 5 does in software</strong> (it has no H.264 encoder). These figures are estimates; see <a href="docs/performance.md">Performance</a>.</p>

<h2>Installation and Setup</h2>

<ol>
  <li>In OctoPrint open <strong>Settings → Plugin Manager → Get More… → … from URL</strong> and enter:
    <pre>https://github.com/maxhayim/OctoPrint-OctoPTZ/archive/main.zip</pre>
    or, from a shell inside OctoPrint's virtualenv:
    <pre>pip install "https://github.com/maxhayim/OctoPrint-OctoPTZ/archive/main.zip"</pre>
  </li>
  <li>Restart OctoPrint. The setup wizard checks FFmpeg, offers to install MediaMTX and can discover USB and ONVIF cameras.</li>
  <li>Add or edit cameras under <strong>Settings → OctoPTZ → Cameras</strong>: pick a video source and a PTZ driver, press <em>Test</em>, then <em>Save</em>.</li>
  <li>Run <strong>Calibration</strong> once per camera (direction, bounds, overview).</li>
  <li>Open the <strong>OctoPTZ</strong> tab.</li>
</ol>

<h2>Usage</h2>

<ul>
  <li><strong>OctoPTZ tab:</strong> live view (WebRTC, falls back to MJPEG), the PTZ pad, zoom, tracking mode, presets, snapshot and record buttons, stream health and the list of output URLs with copy buttons and client instructions.</li>
  <li><strong>Keyboard</strong> (when the tab has focus): arrows or WASD to pan and tilt, <kbd>+</kbd>/<kbd>-</kbd> to zoom, <kbd>Space</kbd> to stop, <kbd>H</kbd> home, <kbd>O</kbd> overview, <kbd>T</kbd> to toggle tracking, <kbd>1</kbd>–<kbd>9</kbd> for presets.</li>
  <li><strong>Click-to-centre:</strong> click anywhere on the picture and the camera centres on it (needs calibrated direction).</li>
  <li><strong>Print events:</strong> by default tracking starts when a print starts and the camera returns to overview when it ends. Change this under Settings → OctoPTZ → Print Events.</li>
</ul>

<h2>Using the Stream Elsewhere</h2>

<p>Each camera gets URLs like these (the tab shows the real ones):</p>

<table>
  <tr><th>Client</th><th>Use</th></tr>
  <tr><td>OBS</td><td>Media Source → <code>rtsp://viewer:…@octopi:8554/&lt;camera&gt;</code>, or SRT for lower latency over Wi-Fi</td></tr>
  <tr><td>OBS Browser Source</td><td><code>http://octopi/plugin/octoptz/player/&lt;camera&gt;?token=…</code> (a clean player page)</td></tr>
  <tr><td>VLC</td><td>Open Network Stream → the RTSP URL</td></tr>
  <tr><td>Home Assistant / Frigate</td><td>The RTSP URL (generic camera / go2rtc / Frigate input)</td></tr>
  <tr><td>Another OctoPrint, Mainsail, Fluidd</td><td>MJPEG <code>…/plugin/octoptz/stream/&lt;camera&gt;/mjpeg?token=…</code>, snapshot <code>…/snapshot.jpg?token=…</code></td></tr>
  <tr><td>YouTube / Twitch</td><td>Add a publish target in the camera's settings (RTMP URL + stream key)</td></tr>
</table>

<p>Media ports bind to <code>127.0.0.1</code> until you choose <em>LAN</em> under Settings → OctoPTZ → Security. Full list: <a href="docs/protocols.md">Protocol matrix</a>.</p>

<h2>How It Works</h2>

<p>OctoPTZ keeps all heavy work out of OctoPrint's process. MediaMTX and FFmpeg run as supervised, lower-priority subprocesses. Vision runs in its own worker process, and OpenCV is never imported into OctoPrint. Endless streams (MJPEG, MPEG-TS) are native Tornado handlers, so OctoPrint's web server never buffers them. MediaMTX asks OctoPTZ, over localhost, whether each viewer or publisher may connect. See <a href="docs/ARCHITECTURE.md">Architecture</a> and the <a href="docs/adr">decision records</a>.</p>

<h2>Testing</h2>

<pre>
python -m venv .venv &amp;&amp; . .venv/bin/activate
pip install -e ".[develop,tracking]"
pytest -q                 # 83 tests; integration tests need ffmpeg + mediamtx on PATH
pytest -q -m "not integration"
</pre>

<p>The integration tests start real MediaMTX and FFmpeg, and one test runs a full OctoPrint server with the virtual printer. In that test a simulated PTZ head follows a live test-pattern stream while a G-code file prints to completion.</p>

<h2 id="tested-on">Tested On</h2>

<table>
  <tr><th>Setup</th><th>What was checked</th><th>Result</th></tr>
  <tr><td>Raspberry Pi 4 Model B (4 GB), OctoPi 1.1.0 (64-bit), OctoPrint 2.0.2, Python 3.11, FFmpeg 5.1.6, MediaMTX v1.21.4, real Marlin printer</td>
      <td>Logitech C920 through OctoPi's webcam stream (MJPEG in), no PTZ driver</td>
      <td>✅ Installs from the release URL and loads. H.264 encoding uses the Pi's hardware encoder (<code>h264_v4l2m2m</code>), about 0.85–0.9 Mbit/s at 640×480. MJPEG out runs at about 10 fps, snapshots return 640×480 JPEGs, and the camera is OctoPrint's webcam in the Control tab. Whole-system CPU stayed at 13–16%, memory at 14%, no throttling.</td></tr>
  <tr><td>macOS (Apple silicon) and GitHub Actions (Ubuntu 24.04)</td>
      <td>Full test suite: a real OctoPrint server, MediaMTX and FFmpeg with a simulated PTZ head</td>
      <td>✅ All 83 tests pass</td></tr>
</table>

<p>Not tried on real hardware yet: a motorised PTZ camera, tracking with OpenCV on the Pi, WebRTC from another device (needs <em>LAN</em> access), and publishing to YouTube or Twitch.</p>

<h2>Known Limitations</h2>

<ul>
  <li>Motorised PTZ has not been tried on a physical PTZ camera yet (see the hardware status note above).</li>
  <li>ONVIF and UVC don't say whether zoom is optical or digital, so OctoPTZ shows "zoom" without guessing.</li>
  <li>Wyze Cam Pan needs <a href="https://github.com/mrlt8/docker-wyze-bridge">Docker Wyze Bridge</a> running somewhere on your network (with your Wyze account). OctoPTZ itself has no Docker requirement.</li>
  <li>If OctoPrint is served over HTTPS, WebRTC needs <em>HTTPS for WebRTC/HLS</em> and a certificate. Otherwise the tab falls back to MJPEG.</li>
  <li>Bed-slinger printers move the bed, not the head, in Y; the printer↔camera model only uses X and Z for them.</li>
  <li>Camera passwords for FFmpeg-ingested sources appear in FFmpeg's command line, visible to other local users via <code>ps</code>. JPEG-polling sources avoid this.</li>
  <li>Windows hosts are not supported (no OctoPi equivalent; process supervision uses POSIX sessions).</li>
</ul>

<h2>License</h2>

<p>OctoPTZ is licensed under the <a href="LICENSE">GNU Affero General Public License v3.0 or later</a>, the same licence as OctoPrint. MediaMTX (MIT) and FFmpeg (LGPL/GPL) are separate programs that OctoPTZ runs and does not bundle.</p>

<h2>Contributing</h2>

<p>See <a href="CONTRIBUTING.md">CONTRIBUTING.md</a>. Camera reports are the most useful contribution right now. The <a href="https://github.com/maxhayim/OctoPrint-OctoPTZ/issues/new?template=camera_report.md">camera report template</a> asks for exactly what's needed to move a model from <em>expected</em> to <em>verified</em>.</p>

<h2>Acknowledgments</h2>

<ul>
  <li><a href="https://octoprint.org/">OctoPrint</a> by Gina Häußge and contributors</li>
  <li><a href="https://github.com/bluenviron/mediamtx">MediaMTX</a> by bluenviron</li>
  <li><a href="https://ffmpeg.org/">FFmpeg</a> and <a href="https://opencv.org/">OpenCV</a></li>
  <li><a href="https://github.com/mrlt8/docker-wyze-bridge">Docker Wyze Bridge</a> for the Wyze PTZ API</li>
</ul>
