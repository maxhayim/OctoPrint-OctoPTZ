"""MediaMTX integration: config generation, binary install, API client.

MediaMTX (MIT licence, single static binary for linux amd64/arm64/armv7/
armv6) provides RTSP/RTSPS, RTMP/RTMPS, SRT, WebRTC (WHIP/WHEP), HLS and
LL-HLS in and out, recording, forwarding and an HTTP auth callback.
OctoPTZ generates its config and runs it as a supervised child process.
"""

import hashlib
import io
import os
import platform
import shlex
import tarfile
from typing import Dict, List, Optional

import requests
import yaml

from ..security import redact
from .ingestion import FFMPEG_TYPES, mediamtx_source

MEDIAMTX_VERSION = "v1.21.4"
RELEASE_BASE = "https://github.com/bluenviron/mediamtx/releases/download"

DEFAULT_PORTS = {"rtsp": 8554, "rtsps": 8322, "rtmp": 1935, "rtmps": 1936, "hls": 8888,
                 "webrtc": 8889, "webrtc_udp": 8189, "srt": 8890, "api": 9997}


def platform_asset(version: str = MEDIAMTX_VERSION, machine: Optional[str] = None,
                   system: Optional[str] = None) -> str:
    machine = (machine or platform.machine()).lower()
    system = (system or platform.system()).lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64",
            "armv7l": "armv7", "armv6l": "armv6"}.get(machine)
    if system not in ("linux", "darwin") or arch is None:
        raise RuntimeError(f"No MediaMTX build for {system}/{machine}")
    return f"mediamtx_{version}_{system}_{arch}.tar.gz"


def install_mediamtx(dest_dir: str, version: str = MEDIAMTX_VERSION,
                     session: Optional[requests.Session] = None) -> str:
    """Download the official release, verify its SHA-256 against the
    release's checksums file and extract the binary into ``dest_dir``.
    Runs only when an administrator asks for it; never needs root. Network problems
    (offline, GitHub unreachable) become a RuntimeError with a readable message."""
    try:
        return _download_mediamtx(dest_dir, version, session or requests.Session())
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not download MediaMTX {version} from github.com ({type(exc).__name__}). "
                           "Check this computer's internet connection, or install MediaMTX yourself "
                           "and set its path under Settings → OctoPTZ → Streaming Inputs.") from exc


def _download_mediamtx(dest_dir: str, version: str, s: requests.Session) -> str:
    asset = platform_asset(version)
    sums = s.get(f"{RELEASE_BASE}/{version}/checksums.sha256", timeout=30)
    sums.raise_for_status()
    expected = None
    for line in sums.text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == asset:
            expected = parts[0].lower()
    if not expected:
        raise RuntimeError(f"{asset} is not listed in the release checksums")
    r = s.get(f"{RELEASE_BASE}/{version}/{asset}", timeout=120)
    r.raise_for_status()
    digest = hashlib.sha256(r.content).hexdigest()
    if digest != expected:
        raise RuntimeError("MediaMTX download failed checksum verification")
    os.makedirs(dest_dir, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz") as tar:
        member = tar.getmember("mediamtx")
        if not member.isfile():
            raise RuntimeError("Unexpected archive layout")
        data = tar.extractfile(member).read()
    target = os.path.join(dest_dir, "mediamtx")
    tmp = target + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o755)
    os.replace(tmp, target)
    return target


def record_options(rec: Dict, root: str) -> Dict:
    """MediaMTX path options for fMP4 recording with time-based retention."""
    return {"recordPath": os.path.join(root, "%path", "%Y-%m-%d_%H-%M-%S-%f"),
            "recordFormat": "fmp4",
            "recordSegmentDuration": rec.get("segment", "30m"),
            "recordDeleteAfter": rec.get("retention", "7d")}


def _as_list(value) -> List[str]:
    """Accept a list or a comma/space separated string from the settings form."""
    if not value:
        return []
    if isinstance(value, str):
        value = value.replace(",", " ").split()
    return [str(v).strip() for v in value if str(v).strip()]


def _addr(bind: str, port: int) -> str:
    if ":" in bind and not bind.startswith("["):
        bind = f"[{bind}]"
    return f"{bind}:{int(port)}"


def build_config(streaming: Dict, cameras: List[Dict], auth_url: str, ffmpeg: Optional[str],
                 data_dir: str) -> Dict:
    """Pure function: OctoPTZ settings → MediaMTX config dict."""
    ports = {**DEFAULT_PORTS, **(streaming.get("ports") or {})}
    bind = streaming.get("bind_address") or "127.0.0.1"
    proto = streaming.get("protocols") or {}
    auth = streaming.get("auth") or {}
    tls = streaming.get("tls") or {}
    have_tls = bool(tls.get("cert") and tls.get("key"))
    internal = auth.get("internal_password", "")
    cfg: Dict = {
        "logLevel": streaming.get("log_level", "warn"),
        "logDestinations": ["stdout"],
        "readTimeout": "10s",
        "writeTimeout": "10s",
        "authMethod": "http",
        "authHTTPAddress": auth_url,
        "authHTTPExclude": [],
        "api": True,
        "apiAddress": _addr("127.0.0.1", ports["api"]),
        "metrics": False,
        "pprof": False,
        "playback": False,
        "rtsp": bool(proto.get("rtsp", True)),
        "rtspAddress": _addr(bind, ports["rtsp"]),
        "rtspTransports": ["tcp", "udp"],
        "rtspEncryption": "optional" if have_tls and proto.get("rtsps") else "no",
        "rtspsAddress": _addr(bind, ports["rtsps"]),
        "rtmp": bool(proto.get("rtmp", True)),
        "rtmpAddress": _addr(bind, ports["rtmp"]),
        "rtmpEncryption": "optional" if have_tls and proto.get("rtmps") else "no",
        "rtmpsAddress": _addr(bind, ports["rtmps"]),
        "hls": bool(proto.get("hls", True)),
        "hlsAddress": _addr(bind, ports["hls"]),
        "hlsVariant": streaming.get("hls_variant", "lowLatency"),
        "hlsAllowOrigins": ["*"],
        "hlsAlwaysRemux": False,
        "webrtc": bool(proto.get("webrtc", True)),
        "webrtcAddress": _addr(bind, ports["webrtc"]),
        "webrtcLocalUDPAddress": _addr(bind, ports["webrtc_udp"]),
        "webrtcAllowOrigins": ["*"],
        "webrtcAdditionalHosts": _as_list(streaming.get("webrtc_additional_hosts")),
        "srt": bool(proto.get("srt", True)),
        "srtAddress": _addr(bind, ports["srt"]),
        "moq": False,
        "paths": {},
    }
    ice = _as_list(streaming.get("ice_servers"))
    if ice:
        cfg["webrtcICEServers2"] = [{"url": u} for u in ice]
    if have_tls:
        for key in ("rtsp", "rtmp", "hls", "webrtc"):
            cfg[f"{key}ServerKey"] = tls["key"]
            cfg[f"{key}ServerCert"] = tls["cert"]
        cfg["hlsEncryption"] = bool(proto.get("https_media"))
        cfg["webrtcEncryption"] = bool(proto.get("https_media"))
    if bind in ("127.0.0.1", "::1"):
        # Local-only mode: WebRTC must still offer a reachable candidate to
        # the browser on this machine only.
        cfg["webrtcIPsFromInterfaces"] = False
        cfg["webrtcAdditionalHosts"] = ["127.0.0.1"]

    rec = streaming.get("recording") or {}
    record_root = rec.get("path") or os.path.join(data_dir, "recordings")
    internal_rtsp = f"rtsp://octoptz:{internal}@127.0.0.1:{int(ports['rtsp'])}"
    ff = shlex.quote(ffmpeg) if ffmpeg else None

    for cam in cameras:
        if not cam.get("enabled", True):
            continue
        cid = cam["id"]
        video = cam.get("video") or {}
        outputs = cam.get("outputs") or {}
        path: Dict = {}
        source = mediamtx_source(video)
        if source:
            path["source"] = source
            if video.get("type") == "rtsp" and video.get("rtsp_transport"):
                path["rtspTransport"] = video["rtsp_transport"]
        else:
            path["source"] = "publisher"
        if video.get("type") in FFMPEG_TYPES and outputs.get("always_available", True):
            # Our own ingest has known tracks, so MediaMTX can keep the
            # output alive with an offline segment while it reconnects.
            tracks = [{"codec": "H264"}]
            path["alwaysAvailable"] = True
            path["alwaysAvailableTracks"] = tracks
            path["alwaysAvailableRecorded"] = False
        if outputs.get("record"):
            path["record"] = True
            path.update(record_options(rec, record_root))
        forwards = [f for f in outputs.get("forward") or [] if f.get("enabled") and f.get("url")]
        if forwards:
            path["forward"] = [{"dest": _forward_dest(f)} for f in forwards if f.get("audio", True)]
        cfg["paths"][cid] = path

        if ff:
            # MediaMTX runs these command strings through /bin/sh, so every
            # value is quoted (ids and secrets are also restricted to safe characters).
            src = shlex.quote(f"{internal_rtsp}/{cid}")
            dst = shlex.quote(f"{internal_rtsp}/") + '"$MTX_PATH"'
            # On-demand variants: remux only (no video transcode), started
            # by MediaMTX when the first reader arrives, stopped after.
            cfg["paths"][f"{cid}-video"] = {
                "source": "publisher",
                "runOnDemand": (f"{ff} -hide_banner -loglevel error -rtsp_transport tcp "
                                f"-i {src} -map 0:v -c:v copy -an "
                                f"-f rtsp -rtsp_transport tcp {dst}"),
                "runOnDemandRestart": True,
            }
            cfg["paths"][f"{cid}-opus"] = {
                "source": "publisher",
                "runOnDemand": (f"{ff} -hide_banner -loglevel error -rtsp_transport tcp "
                                f"-i {src} -map 0:v -map 0:a? -c:v copy "
                                f"-c:a libopus -b:a 96k -ar 48000 "
                                f"-f rtsp -rtsp_transport tcp {dst}"),
                "runOnDemandRestart": True,
            }
            video_only_forwards = [f for f in forwards if not f.get("audio", True)]
            if video_only_forwards:
                cfg["paths"][f"{cid}-video"]["forward"] = [
                    {"dest": _forward_dest(f)} for f in video_only_forwards]
                # forwarding needs the variant running all the time
                cfg["paths"][f"{cid}-video"]["runOnInit"] = \
                    cfg["paths"][f"{cid}-video"].pop("runOnDemand")
                cfg["paths"][f"{cid}-video"]["runOnInitRestart"] = True
                del cfg["paths"][f"{cid}-video"]["runOnDemandRestart"]
        cfg["paths"][f"{cid}-overlay"] = {"source": "publisher"}
    return cfg


def _forward_dest(f: Dict) -> str:
    url = f["url"].strip()
    key = f.get("stream_key")
    if key and url.startswith(("rtmp://", "rtmps://")):
        return f"{url.rstrip('/')}#{key}"
    return url


def write_config(cfg: Dict, path: str):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        yaml.safe_dump(cfg, f, sort_keys=False)
    os.replace(tmp, path)


class MediaMTXApi:
    def __init__(self, port: int, password: str, timeout: float = 2.0):
        self.base = f"http://127.0.0.1:{int(port)}/v3"
        self.auth = ("octoptz", password)
        self.timeout = timeout
        self._session = requests.Session()

    def _get(self, path: str):
        r = self._session.get(self.base + path, auth=self.auth, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def paths(self) -> Dict[str, Dict]:
        items = self._get("/paths/list?itemsPerPage=1000").get("items", [])
        return {p["name"]: p for p in items}

    def patch_path(self, name: str, changes: Dict):
        r = self._session.patch(f"{self.base}/config/paths/patch/{name}", json=changes,
                                auth=self.auth, timeout=self.timeout)
        if r.status_code >= 400:
            raise RuntimeError(redact(f"MediaMTX rejected path change: {r.text[:200]}"))
