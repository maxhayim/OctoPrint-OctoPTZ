"""Output catalogue: which URLs a camera is available at, and how to use
them in OBS Studio, VLC, Home Assistant, Frigate and other clients."""

import urllib.parse
from typing import Dict, List, Optional

from .mediamtx import DEFAULT_PORTS


def _host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def build_outputs(cam_id: str, streaming: Dict, host: str, octoprint_base: str,
                  creds: Optional[Dict] = None, token: Optional[str] = None,
                  reveal: bool = False) -> List[Dict]:
    """List of {protocol, label, url, variant, notes} for one camera.

    ``creds`` = {"user", "password"} for MediaMTX protocols; when ``reveal``
    is False the password is shown as ``<password>``.
    """
    ports = {**DEFAULT_PORTS, **(streaming.get("ports") or {})}
    proto = streaming.get("protocols") or {}
    h = _host(host)
    user = (creds or {}).get("user", "viewer")
    pw = (creds or {}).get("password", "") if reveal else "<password>"
    open_read = (streaming.get("auth") or {}).get("mode") == "open_read"
    userinfo = "" if open_read else f"{urllib.parse.quote(user)}:{urllib.parse.quote(pw, safe='<>')}@"
    tok = token if reveal and token else "<stream-token>"
    tq = "" if open_read else f"?token={tok}"
    base = octoprint_base.rstrip("/")
    out: List[Dict] = []

    def add(protocol, label, url, variant="main", notes=""):
        out.append({"protocol": protocol, "label": label, "url": url, "variant": variant,
                    "notes": notes})

    if proto.get("rtsp", True):
        add("rtsp", "RTSP", f"rtsp://{userinfo}{h}:{ports['rtsp']}/{cam_id}")
        add("rtsp", "RTSP (video only)", f"rtsp://{userinfo}{h}:{ports['rtsp']}/{cam_id}-video",
            "video", "Same picture without audio")
    if proto.get("rtsps"):
        add("rtsps", "RTSPS", f"rtsps://{userinfo}{h}:{ports['rtsps']}/{cam_id}")
    if proto.get("rtmp", True):
        q = "" if open_read else f"?user={urllib.parse.quote(user)}&pass={pw}"
        add("rtmp", "RTMP", f"rtmp://{h}:{ports['rtmp']}/{cam_id}{q}")
    if proto.get("rtmps"):
        q = "" if open_read else f"?user={urllib.parse.quote(user)}&pass={pw}"
        add("rtmps", "RTMPS", f"rtmps://{h}:{ports['rtmps']}/{cam_id}{q}")
    if proto.get("srt", True):
        sid = f"read:{cam_id}" if open_read else f"read:{cam_id}:{user}:{pw}"
        add("srt", "SRT", f"srt://{h}:{ports['srt']}?streamid={sid}")
    if proto.get("webrtc", True):
        scheme = "https" if proto.get("https_media") else "http"
        add("webrtc", "WebRTC page", f"{scheme}://{h}:{ports['webrtc']}/{cam_id}",
            notes="MediaMTX player page; add ?controls=false for a clean view")
        add("whep", "WebRTC WHEP endpoint", f"{scheme}://{h}:{ports['webrtc']}/{cam_id}/whep",
            notes="For WHEP clients; audio needs Opus — use the -opus variant if the camera sends AAC")
        add("whep", "WebRTC WHEP (Opus audio)",
            f"{scheme}://{h}:{ports['webrtc']}/{cam_id}-opus/whep", "opus")
    if proto.get("hls", True):
        scheme = "https" if proto.get("https_media") else "http"
        label = "LL-HLS" if streaming.get("hls_variant", "lowLatency") == "lowLatency" else "HLS"
        add("hls", label, f"{scheme}://{h}:{ports['hls']}/{cam_id}/index.m3u8",
            notes="Low-latency HLS playlists also play in regular HLS players")
    if proto.get("hls_classic"):
        add("hls", "HLS (MPEG-TS, legacy players)", f"{base}/stream/{cam_id}/hls/index.m3u8{tq}")
    if proto.get("mjpeg", True):
        add("mjpeg", "MJPEG", f"{base}/stream/{cam_id}/mjpeg{tq}")
    if proto.get("snapshot", True):
        add("snapshot", "JPEG snapshot", f"{base}/stream/{cam_id}/snapshot.jpg{tq}")
    if proto.get("http_ts", True):
        add("http", "HTTP video (MPEG-TS)", f"{base}/stream/{cam_id}/live.ts{tq}")
    add("player", "Clean player page (OBS Browser Source)", f"{base}/player/{cam_id}{tq}",
        notes="Video only, no interface elements")
    add("rtmp_push", "Publish into OctoPTZ (RTMP)",
        f"rtmp://{h}:{ports['rtmp']}/{cam_id}?user=publisher&pass=<publish-password>",
        "push", "Only for cameras whose video source is set to 'Camera pushes to OctoPTZ'")
    return out


CLIENT_GUIDES = {
    "obs": {
        "name": "OBS Studio",
        "steps": [
            "Lowest latency: Sources → + → Media Source, untick 'Local File', paste the RTSP or SRT URL, "
            "tick 'Restart playback when source becomes active'.",
            "No-plugin alternative: Sources → + → Browser, paste the 'Clean player page' URL, size 1920×1080.",
            "Audio comes with the stream; pick the '(video only)' URL if OBS should not get camera audio.",
            "OBS receives exactly what the camera sees, including every physical OctoPTZ movement.",
        ],
        "protocols": ["rtsp", "srt", "player", "rtmp"],
    },
    "vlc": {"name": "VLC", "steps": ["Media → Open Network Stream → paste the RTSP, SRT, HLS or "
                                     "HTTP video URL."], "protocols": ["rtsp", "srt", "hls", "http"]},
    "browser": {"name": "Web browsers", "steps": ["Open the WebRTC page or the clean player page."],
                "protocols": ["webrtc", "player"]},
    "home_assistant": {"name": "Home Assistant", "steps": [
        "Settings → Devices → Add integration → Generic Camera.",
        "Stream source: the RTSP URL. Still image: the JPEG snapshot URL."],
        "protocols": ["rtsp", "snapshot"]},
    "frigate": {"name": "Frigate", "steps": [
        "cameras: printer: ffmpeg: inputs: - path: <RTSP URL>  roles: [detect, record]",
        "Frigate's own motion tracking must stay off for this camera; OctoPTZ moves it."],
        "protocols": ["rtsp"]},
    "octoprint": {"name": "Other OctoPrint instances", "steps": [
        "Classic Webcam settings: Stream URL = the MJPEG URL, Snapshot URL = the JPEG snapshot URL."],
        "protocols": ["mjpeg", "snapshot"]},
    "mainsail_fluidd": {"name": "Mainsail / Fluidd", "steps": [
        "Settings → Webcams → Add: service 'WebRTC (MediaMTX)' with the WebRTC page URL, or "
        "'MJPEG-Streamer' with the MJPEG and snapshot URLs."],
        "protocols": ["webrtc", "mjpeg", "snapshot"]},
    "youtube_twitch": {"name": "YouTube Live / Twitch", "steps": [
        "Camera settings → Outputs → Publish to: add rtmp://a.rtmp.youtube.com/live2 or "
        "rtmp://live.twitch.tv/app with your stream key. MediaMTX forwards the stream as-is."],
        "protocols": ["forward"]},
    "rtsp": {"name": "Generic RTSP clients", "steps": ["Use the RTSP URL (TCP or UDP)."],
             "protocols": ["rtsp"]},
    "webrtc": {"name": "Generic WebRTC clients", "steps": ["Use the WHEP endpoint."],
               "protocols": ["whep"]},
    "hls": {"name": "Generic HLS clients", "steps": ["Use the HLS playlist URL."],
            "protocols": ["hls"]},
}
