"""Camera ingestion: decides, per camera, how video gets into MediaMTX.

* Pull of RTSP/RTSPS, RTMP/RTMPS, SRT, HLS/LL-HLS and WebRTC (WHEP):
  MediaMTX pulls the source itself — passthrough, no decoding.
* Push (camera or encoder sends RTSP, RTMP/RTMPS, SRT or WebRTC/WHIP to
  OctoPTZ): the MediaMTX path waits for a publisher.
* USB/UVC, MJPEG, HTTP video and JPEG snapshot polling: an FFmpeg process
  (supervised by OctoPTZ) converts to H.264 and publishes over RTSP.

All FFmpeg command lines are argument lists — nothing is ever passed to a
shell — and every URL has been validated before it gets here.
"""

import shutil
import subprocess
import sys
import urllib.parse
from typing import Dict, List, Optional, Tuple

from ..security import ValidationError, validate_media_url

PULL_TYPES = {"rtsp", "rtmp", "srt", "hls", "webrtc"}
FFMPEG_TYPES = {"usb", "mjpeg", "http", "jpeg"}
PUSH_TYPES = {"push"}  # any protocol, the camera connects to us
INPUT_TYPES = PULL_TYPES | FFMPEG_TYPES | PUSH_TYPES

HW_ENCODER_PREFERENCE = ["h264_v4l2m2m", "h264_vaapi", "h264_qsv", "h264_nvenc",
                         "h264_videotoolbox", "h264_rkmpp", "libx264", "libopenh264"]


def mediamtx_source(video: Dict) -> Optional[str]:
    """Return the MediaMTX ``source`` for pull/push types, None for FFmpeg types."""
    kind = video.get("type")
    if kind in PUSH_TYPES:
        return "publisher"
    if kind not in PULL_TYPES:
        return None
    url = validate_media_url(video.get("url", ""), kind)
    url = _with_credentials(url, video.get("username"), video.get("password"))
    if kind == "webrtc":
        # MediaMTX expects whep:// / wheps:// for WebRTC pulls.
        scheme, rest = url.split("://", 1)
        url = ("wheps://" if scheme == "https" else "whep://") + rest
    return url


def _with_credentials(url: str, user: Optional[str], password: Optional[str]) -> str:
    if not user:
        return url
    parts = urllib.parse.urlsplit(url)
    if parts.username:  # already embedded by the user
        return url
    netloc = (f"{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(password or '', safe='')}"
              f"@{parts.netloc}")
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def detect_encoders(ffmpeg: str) -> List[str]:
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    found = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] in HW_ENCODER_PREFERENCE:
            found.append(parts[1])
    return found


def choose_encoder(available: List[str], wanted: str = "auto") -> str:
    if wanted and wanted != "auto":
        if wanted not in available and wanted != "copy":
            raise ValidationError(f"Encoder {wanted} is not available in this FFmpeg build")
        return wanted
    for enc in HW_ENCODER_PREFERENCE:
        if enc in available:
            return enc
    raise ValidationError("FFmpeg has no H.264 encoder")


def encoder_args(encoder: str, video: Dict, profile: Dict) -> List[str]:
    if encoder == "copy":
        return ["-c:v", "copy"]
    fps = int(video.get("fps") or profile.get("fps", 15))
    bitrate = int(video.get("bitrate_kbps") or profile.get("bitrate_kbps", 2000))
    gop = max(1, fps)  # 1 s keyframe interval keeps WebRTC/LL-HLS joins fast
    args = ["-c:v", encoder, "-b:v", f"{bitrate}k", "-maxrate", f"{bitrate}k",
            "-bufsize", f"{bitrate * 2}k", "-g", str(gop)]
    if encoder == "libx264":
        args += ["-preset", profile.get("x264_preset", "veryfast"), "-tune", "zerolatency",
                 "-profile:v", "baseline", "-pix_fmt", "yuv420p"]
    elif encoder == "h264_v4l2m2m":
        args += ["-pix_fmt", "yuv420p"]
    elif encoder == "h264_vaapi":
        args = ["-vf", "format=nv12,hwupload"] + args
    elif encoder == "h264_videotoolbox":
        args += ["-realtime", "1", "-pix_fmt", "yuv420p"]
    return args


def scale_filter(video: Dict) -> List[str]:
    w, h = video.get("out_width"), video.get("out_height")
    if w and h:
        return ["-vf", f"scale={int(w)}:{int(h)}"]
    return []


def audio_args(audio: Dict) -> List[str]:
    if not audio.get("enabled", True):
        return ["-an"]
    codec = audio.get("codec", "aac")
    if codec == "copy":
        return ["-c:a", "copy"]
    bitrate = int(audio.get("bitrate_kbps", 96))
    if codec == "opus":
        return ["-c:a", "libopus", "-b:a", f"{bitrate}k", "-ar", "48000"]
    return ["-c:a", "aac", "-b:a", f"{bitrate}k", "-ar", "48000"]


def build_ffmpeg_ingest(ffmpeg: str, cam: Dict, publish_url: str, encoder: str,
                        profile: Dict) -> Tuple[List[str], Dict[str, str]]:
    """Return (argv, extra_env) for an FFmpeg ingest process."""
    video = cam.get("video", {})
    audio = cam.get("audio", {})
    kind = video.get("type")
    argv = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin"]
    env: Dict[str, str] = {}
    has_audio_input = False

    if kind == "usb":
        device = video.get("device", "/dev/video0")
        if not device.startswith("/dev/") or ".." in device:
            raise ValidationError("USB device must be a /dev path")
        fmt = "avfoundation" if sys.platform == "darwin" else "v4l2"
        argv += ["-f", fmt, "-thread_queue_size", "64"]
        if video.get("input_format"):
            argv += ["-input_format", str(video["input_format"])]
        if video.get("width") and video.get("height"):
            argv += ["-video_size", f"{int(video['width'])}x{int(video['height'])}"]
        if video.get("fps"):
            argv += ["-framerate", str(int(video["fps"]))]
        argv += ["-i", device]
        adev = audio.get("device")
        if audio.get("enabled") and adev:
            if not all(c.isalnum() or c in ":,._-" for c in adev):
                raise ValidationError("Invalid audio device name")
            argv += ["-f", "alsa", "-thread_queue_size", "256", "-i", adev]
            has_audio_input = True
    elif kind in ("mjpeg", "http"):
        url = validate_media_url(video.get("url", ""), kind)
        url = _with_credentials(url, video.get("username"), video.get("password"))
        argv += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                 "-rw_timeout", "10000000"]
        if kind == "mjpeg":
            argv += ["-use_wallclock_as_timestamps", "1"]
        argv += ["-i", url]
        has_audio_input = kind == "http" and audio.get("enabled", True)
    elif kind == "jpeg":
        validate_media_url(video.get("url", ""), "jpeg")
        interval = max(0.1, float(video.get("poll_interval", 1.0)))
        # Frames come from the snapshot poller worker on stdin (see
        # workers/snapshot_ingest.py); the URL and credentials go in the
        # environment, not argv.
        argv += ["-f", "image2pipe", "-c:v", "mjpeg", "-framerate", f"{1.0 / interval:.4f}",
                 "-use_wallclock_as_timestamps", "1", "-i", "pipe:0"]
        env = {"OCTOPTZ_SNAPSHOT_URL": video["url"],
               "OCTOPTZ_SNAPSHOT_INTERVAL": str(interval),
               "OCTOPTZ_SNAPSHOT_USER": video.get("username") or "",
               "OCTOPTZ_SNAPSHOT_PASSWORD": video.get("password") or "",
               "OCTOPTZ_SNAPSHOT_AUTH": video.get("auth", "basic")}
    else:
        raise ValidationError(f"Input type {kind} is not ingested through FFmpeg")

    argv += scale_filter(video) if encoder != "copy" else []
    argv += encoder_args(encoder, video, profile)
    argv += audio_args(audio) if has_audio_input else ["-an"]
    argv += ["-f", "rtsp", "-rtsp_transport", "tcp", publish_url]
    return argv, env


def find_binary(name: str, configured: Optional[str] = None, extra_dirs: List[str] = ()) -> Optional[str]:
    import os

    if configured:
        return configured if os.path.isfile(configured) and os.access(configured, os.X_OK) else None
    for d in extra_dirs:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which(name)
