"""Driver registry. Third-party code can register additional drivers with
``register_driver`` (see docs/developer/drivers.md)."""

from typing import Dict, Type

from .base import DriverError, Position, PTZDriver
from .http import AmcrestDriver, GenericHttpDriver, ReolinkDriver
from .mqtt import MqttDriver
from .onvif import OnvifDriver
from .simulated import SimulatedDriver
from .uvc import UvcDriver
from .visca import ViscaDriver
from .wyze import WyzeBridgeDriver


class NoControlDriver(PTZDriver):
    """For video-only cameras: every movement raises a capability error."""

    key = "none"
    name = "No PTZ control (video only)"

    def _do_connect(self):
        from ..capabilities import Capabilities

        return Capabilities()


DRIVERS: Dict[str, Type[PTZDriver]] = {}


def register_driver(cls: Type[PTZDriver]) -> None:
    if not issubclass(cls, PTZDriver):
        raise TypeError("Drivers must subclass PTZDriver")
    DRIVERS[cls.key] = cls


for _cls in (NoControlDriver, OnvifDriver, UvcDriver, ViscaDriver, GenericHttpDriver,
             AmcrestDriver, ReolinkDriver, MqttDriver, WyzeBridgeDriver, SimulatedDriver):
    register_driver(_cls)


def describe_drivers():
    return [
        {"key": cls.key, "name": cls.name, "schema": cls.config_schema,
         "needs_declared_capabilities": cls.needs_declared_capabilities}
        for cls in DRIVERS.values()
    ]


__all__ = ["DRIVERS", "DriverError", "Position", "PTZDriver", "register_driver",
           "describe_drivers"]
