"""Find cameras and microphones: V4L2 USB devices, ONVIF devices on the LAN
(WS-Discovery multicast, local subnet only) and ALSA capture devices."""

import re
import shutil
import subprocess
from typing import Dict, List

from .drivers.onvif import ws_discovery
from .drivers.uvc import list_devices

ARECORD_RE = re.compile(r"^card (\d+): ([^\[]+)\[([^\]]+)\], device (\d+): ([^\[]+)\[([^\]]+)\]")


def list_audio_devices() -> List[Dict]:
    if not shutil.which("arecord"):
        return []
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    devices = []
    for line in out.splitlines():
        m = ARECORD_RE.match(line.strip())
        if m:
            devices.append({"device": f"hw:{m.group(1)},{m.group(4)}",
                            "name": f"{m.group(3).strip()} — {m.group(6).strip()}"})
    return devices


def discover(network: bool = True) -> Dict:
    result = {"usb": list_devices(), "audio": list_audio_devices(), "onvif": [],
              "notes": []}
    if not shutil.which("v4l2-ctl"):
        result["notes"].append("v4l2-ctl not found: install v4l-utils to list USB cameras")
    if network:
        try:
            result["onvif"] = ws_discovery(timeout=2.5)
        except OSError as exc:
            result["notes"].append(f"ONVIF discovery failed: {exc}")
    return result
