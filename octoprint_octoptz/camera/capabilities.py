"""Camera capability model.

A capability is only reported as available when a driver has positively
detected it (or the user explicitly declared it for a driver that cannot
probe). Anything not detected is unsupported and hidden in the UI.
"""

from dataclasses import asdict, dataclass, field, fields
from typing import Dict, List, Optional

ZOOM_NONE = "none"
ZOOM_OPTICAL = "optical"
ZOOM_DIGITAL = "digital"  # camera-provided digital zoom, never shown as optical
ZOOM_UNSPECIFIED = "unspecified"  # camera zooms but does not say how
ZOOM_KINDS = (ZOOM_NONE, ZOOM_OPTICAL, ZOOM_DIGITAL, ZOOM_UNSPECIFIED)


@dataclass
class Range:
    minimum: float
    maximum: float

    def clamp(self, value: float) -> float:
        return max(self.minimum, min(self.maximum, value))

    def to_dict(self):
        return {"min": self.minimum, "max": self.maximum}


@dataclass
class Capabilities:
    pan: bool = False
    tilt: bool = False
    zoom: str = ZOOM_NONE
    absolute: bool = False
    relative: bool = False
    continuous: bool = False
    speed_control: bool = False
    position_feedback: bool = False
    presets: bool = False  # native presets stored on the camera
    audio: bool = False
    multiple_streams: bool = False
    pan_range: Optional[Range] = None
    tilt_range: Optional[Range] = None
    zoom_range: Optional[Range] = None
    notes: List[str] = field(default_factory=list)

    @property
    def can_move(self) -> bool:
        return (self.pan or self.tilt) and (
            self.absolute or self.relative or self.continuous
        )

    @property
    def has_zoom(self) -> bool:
        return self.zoom != ZOOM_NONE

    @property
    def software_presets(self) -> bool:
        """Software presets need absolute moves plus position feedback.

        Without both, recalling a stored position is not reliable, so we do
        not offer it.
        """
        return self.absolute and self.position_feedback

    def to_dict(self) -> Dict:
        data = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if isinstance(value, Range):
                value = value.to_dict()
            data[f.name] = value
        data["can_move"] = self.can_move
        data["has_zoom"] = self.has_zoom
        data["software_presets"] = self.software_presets
        return data

    @classmethod
    def from_dict(cls, data: Dict) -> "Capabilities":
        kwargs = {}
        names = {f.name for f in fields(cls)}
        for key, value in (data or {}).items():
            if key not in names:
                continue
            if key.endswith("_range") and isinstance(value, dict):
                value = Range(float(value["min"]), float(value["max"]))
            kwargs[key] = value
        caps = cls(**kwargs)
        if caps.zoom not in ZOOM_KINDS:
            caps.zoom = ZOOM_NONE
        return caps

    def merge_declared(self, declared: Dict) -> "Capabilities":
        """Apply user-declared capabilities for drivers that cannot probe.

        Declared values may only add capabilities the driver itself says it
        *could* support (``self``) — they can never turn on something the
        protocol cannot do.
        """
        out = Capabilities(**asdict(self))
        out.pan_range, out.tilt_range, out.zoom_range = (
            self.pan_range,
            self.tilt_range,
            self.zoom_range,
        )
        for key in ("pan", "tilt", "absolute", "relative", "continuous",
                    "speed_control", "position_feedback", "presets", "audio"):
            if key in declared:
                out_value = bool(declared[key]) and getattr(self, key)
                setattr(out, key, out_value)
        if "zoom" in declared and self.zoom != ZOOM_NONE:
            wanted = declared["zoom"]
            # A protocol that cannot tell optical from digital may be told by
            # the user; a protocol that knows cannot be overridden.
            if wanted == ZOOM_NONE or wanted == self.zoom or (
                    self.zoom == ZOOM_UNSPECIFIED and wanted in ZOOM_KINDS):
                out.zoom = wanted
        return out


class CapabilityError(Exception):
    """Raised when an operation needs a capability the camera lacks."""

    def __init__(self, capability: str, camera: str = ""):
        self.capability = capability
        self.camera = camera
        where = f" on camera '{camera}'" if camera else ""
        super().__init__(f"Capability '{capability}' is not supported{where}")
