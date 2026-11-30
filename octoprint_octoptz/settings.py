"""Settings defaults, camera schema, validation, migration, import/export."""

import copy
from typing import Dict, List

from .camera.drivers import DRIVERS
from .security import (ValidationError, deep_merge, generate_secret, strip_secrets,
                       validate_media_url, validate_path_name)
from .streaming.ingestion import FFMPEG_TYPES, INPUT_TYPES, PULL_TYPES
from .streaming.mediamtx import DEFAULT_PORTS

SETTINGS_VERSION = 1

TRACKING_DEFAULTS = {
    "sensitivity": 0.6, "pan_speed": 0.5, "tilt_speed": 0.5, "zoom_speed": 0.3,
    "smoothing": 0.5, "dead_zone": 0.12, "min_move": 0.01, "max_move_hz": 1.0,
    "cooldown": 1.0, "confidence_threshold": 0.45, "auto_zoom": False, "target_size": 0.45,
    "zoom_tolerance": 0.15, "pan_gain": 0.25, "tilt_gain": 0.25, "lost_timeout": 3.0,
    "fps": 4, "max_latency_ms": 1500, "target_loss": "hold", "reduce": 2,
    "resume_policy": "delay", "override_seconds": 15, "roi": None, "exclusions": [],
}

DEFAULTS = {
    "cameras": [],
    "primary_camera": "",
    "streaming": {
        "enabled": True,
        "mediamtx_path": "",
        "ffmpeg_path": "",
        "bind_address": "127.0.0.1",
        "public_host": "",
        "ports": dict(DEFAULT_PORTS),
        "protocols": {"rtsp": True, "rtsps": False, "rtmp": True, "rtmps": False, "srt": True,
                      "webrtc": True, "hls": True, "hls_classic": False, "mjpeg": True,
                      "snapshot": True, "http_ts": True, "https_media": False},
        "hls_variant": "lowLatency",
        "auth": {"mode": "credentials", "internal_password": "", "read_user": "viewer",
                 "read_password": "", "publish_user": "publisher", "publish_password": "",
                 "session_secret": "", "tokens": []},
        "tls": {"cert": "", "key": ""},
        "webrtc_additional_hosts": [],
        "ice_servers": [],
        "encoder": "auto",
        "performance_profile": "balanced",
        "custom_profile": {},
        "max_http_viewers": 4,
        "max_bandwidth_kbps": 0,
        "recording": {"path": "", "segment": "30m", "retention": "7d",
                      "max_storage_gb": 20},
        "log_level": "warn",
    },
    "tracking_defaults": dict(TRACKING_DEFAULTS),
    "performance": {"max_cpu_percent": 80, "suspend_cpu_percent": 95,
                    "max_memory_percent": 90, "vision_memory_mb": 512},
    "events": {
        "PrintStarted": [{"action": "start_tracking", "mode": "follow_print"}],
        "PrintDone": [{"action": "overview"}],
        "PrintFailed": [{"action": "stop_tracking"}],
        "PrintCancelled": [{"action": "stop_tracking"}],
        "PrintPaused": [],
        "PrintResumed": [],
        "Connected": [],
        "Disconnected": [],
        "Error": [{"action": "stop_tracking"}],
    },
    "audio": {"playback_muted_default": True},
    "timelapse": {"camera": "", "preset": "", "settle_seconds": 1.5},
    "webcam": {"provide": True},
    "logging": {"level": "INFO"},
    "ui": {"keyboard": True, "show_overlay": True, "player": "auto"},
    "rate_limits": {"ptz_per_second": 15, "ptz_burst": 30, "api_per_second": 5, "api_burst": 20},
}

CAMERA_TEMPLATE = {
    "id": "",
    "name": "",
    "enabled": True,
    "video": {"type": "rtsp", "url": "", "username": "", "password": "", "device": "",
              "input_format": "", "width": 0, "height": 0, "fps": 0, "poll_interval": 1.0,
              "rtsp_transport": "", "out_width": 0, "out_height": 0, "bitrate_kbps": 0},
    "audio": {"enabled": False, "codec": "aac", "bitrate_kbps": 96, "device": "",
              "source": "stream"},
    "control": {"driver": "none", "declared_capabilities": {}},
    "calibration": {"invert_pan": False, "invert_tilt": False, "pan_min": -1.0, "pan_max": 1.0,
                    "tilt_min": -1.0, "tilt_max": 1.0, "zoom_max": 1.0, "overview": None,
                    "home": None, "flip_h": False, "flip_v": False, "rotate90": False,
                    "printer_model": None},
    "presets": [],
    "tracking": {},
    "outputs": {"record": False, "forward": [], "always_available": True, "mjpeg_fps": 0,
                "mjpeg_width": 0, "jpeg_quality": 5, "webcam": True},
}

RESERVED_SUFFIXES = ("-video", "-opus", "-overlay")


def fill_secrets(settings: Dict) -> bool:
    """Generate missing internal secrets. Returns True if anything changed."""
    auth = settings.setdefault("streaming", {}).setdefault("auth", {})
    changed = False
    for key in ("internal_password", "read_password", "publish_password", "session_secret"):
        if not auth.get(key):
            auth[key] = generate_secret()
            changed = True
    return changed


def normalise_camera(cam: Dict) -> Dict:
    out = deep_merge(CAMERA_TEMPLATE, cam)
    out["id"] = validate_path_name(out["id"])
    if out["id"].endswith(RESERVED_SUFFIXES):
        raise ValidationError("Camera ids may not end in -video, -opus or -overlay")
    out["name"] = str(out.get("name") or out["id"])[:64]
    return out


def validate_camera(cam: Dict) -> List[str]:
    """Return a list of human-readable problems (empty = valid)."""
    problems = []
    try:
        cam = normalise_camera(cam)
    except ValidationError as exc:
        return [str(exc)]
    video = cam["video"]
    kind = video.get("type")
    if kind not in INPUT_TYPES:
        problems.append(f"Unknown video type '{kind}'")
    elif kind in PULL_TYPES or kind in ("mjpeg", "http", "jpeg"):
        try:
            validate_media_url(video.get("url", ""), kind)
        except ValidationError as exc:
            problems.append(f"Video URL: {exc}")
    elif kind == "usb" and not str(video.get("device", "")).startswith("/dev/"):
        problems.append("USB cameras need a /dev/video… device")
    driver = cam["control"].get("driver", "none")
    if driver not in DRIVERS:
        problems.append(f"Unknown PTZ driver '{driver}'")
    if kind in FFMPEG_TYPES and video.get("poll_interval") and float(video["poll_interval"]) < 0.1:
        problems.append("Snapshot polling interval must be at least 0.1 s")
    return problems


def camera_tracking(settings: Dict, cam: Dict) -> Dict:
    return deep_merge(settings.get("tracking_defaults") or TRACKING_DEFAULTS, cam.get("tracking"))


def export_config(settings: Dict, include_secrets: bool = False) -> Dict:
    data = copy.deepcopy(settings)
    data.pop("_config_version", None)
    if not include_secrets:
        data = strip_secrets(data)
        auth = (data.get("streaming") or {}).get("auth") or {}
        auth.pop("tokens", None)
    return {"octoptz_export": 1, "settings_version": SETTINGS_VERSION, "settings": data}


def import_config(current: Dict, payload: Dict) -> Dict:
    if not isinstance(payload, dict) or payload.get("octoptz_export") != 1:
        raise ValidationError("Not an OctoPTZ configuration export")
    incoming = payload.get("settings") or {}
    merged = deep_merge(current, incoming)
    # Secrets that the export left out keep their current values.
    cur_auth = (current.get("streaming") or {}).get("auth") or {}
    auth = merged.setdefault("streaming", {}).setdefault("auth", {})
    for k, v in cur_auth.items():
        auth.setdefault(k, v)
    old_cams = {c["id"]: c for c in current.get("cameras") or [] if c.get("id")}
    cams = []
    for cam in merged.get("cameras") or []:
        cam = deep_merge(old_cams.get(cam.get("id"), {}), cam)
        problems = validate_camera(cam)
        if problems:
            raise ValidationError(f"Camera {cam.get('id')}: {'; '.join(problems)}")
        cams.append(normalise_camera(cam))
    merged["cameras"] = cams
    return merged
