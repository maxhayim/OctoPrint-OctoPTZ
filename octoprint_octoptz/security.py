"""Credential masking, URL validation, rate limiting and redaction."""

import copy
import ipaddress
import re
import secrets
import socket
import threading
import time
import urllib.parse
from typing import Any, Dict, Iterable, Optional

SECRET_KEYS = {"password", "token", "api_key", "secret", "stream_password", "read_password",
               "publish_password"}
MASK = "__octoptz_secret__"

VIDEO_SCHEMES = {
    "rtsp": {"rtsp", "rtsps"},
    "rtmp": {"rtmp", "rtmps"},
    "srt": {"srt"},
    "mjpeg": {"http", "https"},
    "http": {"http", "https"},
    "jpeg": {"http", "https"},
    "hls": {"http", "https"},
    "webrtc": {"http", "https"},  # WHEP endpoint
}


class ValidationError(ValueError):
    pass


def is_secret_key(key: str) -> bool:
    k = key.lower()
    return k in SECRET_KEYS or k.endswith(("_password", "_token", "_secret"))


def mask_secrets(data: Any) -> Any:
    """Copy of ``data`` with every secret value replaced by MASK (if set)."""
    if isinstance(data, dict):
        return {k: (MASK if is_secret_key(k) and v else mask_secrets(v)) for k, v in data.items()}
    if isinstance(data, list):
        return [mask_secrets(v) for v in data]
    return data


def strip_secrets(data: Any) -> Any:
    """Copy of ``data`` with secrets removed entirely (for exports/diagnostics)."""
    if isinstance(data, dict):
        return {k: strip_secrets(v) for k, v in data.items() if not is_secret_key(k)}
    if isinstance(data, list):
        return [strip_secrets(v) for v in data]
    return data


def restore_secrets(new: Any, old: Any) -> Any:
    """Replace MASK placeholders in ``new`` with the stored values in ``old``.

    Lists of dicts are matched by their ``id`` key, so reordering cameras in
    the UI does not swap their passwords.
    """
    if isinstance(new, dict):
        old = old if isinstance(old, dict) else {}
        out = {}
        for k, v in new.items():
            if v == MASK:
                if k in old:
                    out[k] = old[k]
                # a mask with no stored value is dropped
            else:
                out[k] = restore_secrets(v, old.get(k))
        return out
    if isinstance(new, list):
        old_list = old if isinstance(old, list) else []
        by_id = {o.get("id"): o for o in old_list if isinstance(o, dict) and o.get("id")}
        out = []
        for i, item in enumerate(new):
            if isinstance(item, dict) and item.get("id") in by_id:
                ref = by_id[item["id"]]
            elif isinstance(item, dict) and item.get("id"):
                ref = None  # a new entry never inherits another entry's secrets
            else:
                ref = old_list[i] if i < len(old_list) else None
            out.append(restore_secrets(item, ref))
        return out
    return new


URL_CREDENTIALS_RE = re.compile(r"(?P<scheme>[a-z][a-z0-9+.\-]*://)[^/@\s]+@", re.I)
QUERY_SECRET_RE = re.compile(r"(?i)\b(password|passwd|pwd|token|api|api_key|key|auth|sig|"
                             r"signature)=([^&\s\"']+)")


def redact(text: str, extra: Iterable[str] = ()) -> str:
    """Remove credentials from free text (logs, error messages, reports)."""
    if not text:
        return text
    text = URL_CREDENTIALS_RE.sub(r"\g<scheme>***@", str(text))
    text = QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}=***", text)
    for secret in extra:
        if secret and len(str(secret)) >= 3:
            text = text.replace(str(secret), "***")
    return text


def collect_secrets(data: Any) -> list:
    found = []
    if isinstance(data, dict):
        for k, v in data.items():
            if is_secret_key(k) and isinstance(v, str) and v:
                found.append(v)
            else:
                found.extend(collect_secrets(v))
    elif isinstance(data, list):
        for v in data:
            found.extend(collect_secrets(v))
    return found


BLOCKED_NETWORKS = [
    ipaddress.ip_network("169.254.0.0/16"),  # link-local incl. cloud metadata
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
]


def _check_host(host: str, resolve: bool) -> None:
    if not host:
        raise ValidationError("URL has no host")
    if host.startswith("-") or any(c in host for c in " \t\r\n\0"):
        raise ValidationError("Invalid host")
    addrs = []
    try:
        addrs = [ipaddress.ip_address(host.strip("[]"))]
    except ValueError:
        if resolve:
            try:
                addrs = [ipaddress.ip_address(info[4][0].split("%")[0])
                         for info in socket.getaddrinfo(host, None)]
            except (socket.gaierror, ValueError, UnicodeError):
                addrs = []  # unresolvable now; the connection attempt will fail later
    for addr in addrs:
        for net in BLOCKED_NETWORKS:
            if addr.version == net.version and addr in net:
                raise ValidationError(f"Address {addr} is not allowed for cameras")


def validate_media_url(url: str, kind: str, resolve: bool = False) -> str:
    """Validate a user-supplied camera/stream URL before it reaches FFmpeg,
    MediaMTX or ``requests``. LAN addresses and localhost are allowed (that is
    where cameras live); link-local/metadata and multicast are not."""
    if not isinstance(url, str) or not url.strip():
        raise ValidationError("URL is empty")
    url = url.strip()
    if len(url) > 2048 or any(ord(c) < 0x20 for c in url) or url.startswith("-"):
        raise ValidationError("URL contains invalid characters")
    parsed = urllib.parse.urlsplit(url)
    allowed = VIDEO_SCHEMES.get(kind)
    if allowed is None:
        raise ValidationError(f"Unknown stream type '{kind}'")
    if parsed.scheme.lower() not in allowed:
        raise ValidationError(f"{kind} URLs must use {', '.join(sorted(allowed))}")
    _check_host(parsed.hostname or "", resolve)
    return url


PATH_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,47}$")


def validate_path_name(name: str) -> str:
    if not isinstance(name, str) or not PATH_NAME_RE.match(name):
        raise ValidationError("Camera ids use lowercase letters, digits, - and _ (max 48)")
    return name


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")[:40]
    return slug or "camera"


def generate_secret(nbytes: int = 18) -> str:
    return secrets.token_urlsafe(nbytes)


class RateLimiter:
    """Token bucket per key. ``allow`` never blocks."""

    def __init__(self, rate: float, burst: int, clock=time.monotonic):
        self.rate = float(rate)
        self.burst = int(burst)
        self._clock = clock
        self._buckets: Dict[Any, list] = {}
        self._lock = threading.Lock()

    def allow(self, key: Any, cost: float = 1.0) -> bool:
        now = self._clock()
        with self._lock:
            tokens, last = self._buckets.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens >= cost:
                self._buckets[key] = [tokens - cost, now]
                return True
            self._buckets[key] = [tokens, now]
            return False


def deep_merge(base: Dict, override: Optional[Dict]) -> Dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out
