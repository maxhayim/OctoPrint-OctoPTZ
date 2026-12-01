# Writing a PTZ driver

A driver is one class that subclasses `octoprint_octoptz.camera.drivers.base.PTZDriver`. It translates OctoPTZ's normalised commands into a camera protocol.

## Coordinates

| Value | Range | Meaning |
|---|---|---|
| pan, tilt (absolute) | −1…1 | full mechanical range; +pan right, +tilt up |
| zoom (absolute) | 0…1 | 0 = widest |
| continuous pan/tilt/zoom | −1…1 | fraction of the maximum speed |
| relative pan/tilt | −2…2 | fraction of the full range (2 = from one end to the other) |
| speed | 0…1 | |

Calibration (inversion, bounds, home, overview) is applied by the camera manager before your driver is called. A driver never needs to know about the user's setup.

## Skeleton

```python
from octoprint_octoptz.camera.capabilities import Capabilities, ZOOM_OPTICAL
from octoprint_octoptz.camera.drivers.base import DriverError, Position, PTZDriver


class AcmeDriver(PTZDriver):
    key = "acme"                      # stored in camera configs
    name = "ACME PTZ API"             # shown in the UI
    config_schema = {                 # the settings form is generated from this
        "host": {"type": "string", "label": "Camera host"},
        "password": {"type": "string", "label": "Password", "secret": True},
        "port": {"type": "number", "label": "Port", "default": 80},
    }
    needs_declared_capabilities = False   # True only if the protocol can't report them

    def _do_connect(self) -> Capabilities:
        info = self._query_camera()       # ask the camera; raise DriverError on failure
        return Capabilities(pan=True, tilt=True, zoom=ZOOM_OPTICAL if info.zoom else "none",
                            absolute=True, continuous=True, position_feedback=True)

    def _do_move_continuous(self, pan, tilt, zoom): ...
    def _do_stop(self): ...
    def _do_move_absolute(self, pan, tilt, zoom, speed): ...   # None = leave that axis
    def _do_get_position(self) -> Position: ...
```

Only override the `_do_*` hooks your protocol supports. Anything left out raises `CapabilityError`, and the UI hides that control. The public methods (`move_absolute` and the rest) check capabilities, clamp values and take the driver lock before calling your hook.

## Rules

- **Report facts.** Set a capability only when the protocol confirms it. If the protocol can't say whether zoom is optical or digital, use `ZOOM_UNSPECIFIED`.
- **Never fake movement.** Don't crop or scale the picture to imitate pan, tilt or zoom.
- **Be quick and bounded.** Use timeouts of about 3 seconds or less on every network call. Driver calls run on the camera's command thread, never on OctoPrint's printer thread, but a hanging driver still blocks that camera.
- **Raise `DriverError`** with a short, user-readable message, and never include credentials in it.
- **Validate everything that reaches a URL, a shell or a file path.** Use argument lists, not shell strings.
- `secret: True` fields are masked in the settings API, left out of exports and removed from logs automatically.

## Registering

Built-in drivers are listed in `camera/drivers/__init__.py`. A third-party plugin can add one at startup:

```python
from octoprint_octoptz.camera.drivers import register_driver
register_driver(AcmeDriver)
```

## Testing

- Pure encoders and parsers (bytes in, bytes out) are the most valuable tests. See `tests/test_drivers.py` for VISCA and ONVIF.
- For HTTP drivers, pass a fake `session=`. For MQTT, pass a fake `client=` (see `tests/test_units_more.py`).
- Add the camera to `docs/compatibility.md` as 🧪 until someone tests it on hardware.
