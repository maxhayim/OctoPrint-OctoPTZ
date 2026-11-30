"""MQTT PTZ driver.

Publishes PTZ commands to user-defined topics with templated payloads, e.g.
for Tasmota/ESPHome pan-tilt heads, Home Assistant scripts, or Docker Wyze
Bridge's MQTT interface (``wyzebridge/<cam>/rotary_degree/set``).
Position feedback is read from an optional state topic carrying JSON.

Capabilities must be declared because MQTT gives no way to probe them.
"""

import json
import threading
from typing import Dict, Optional

from ..capabilities import ZOOM_UNSPECIFIED, Capabilities
from .base import DriverError, Position, PTZDriver
from .http import render_template


class MqttDriver(PTZDriver):
    key = "mqtt"
    name = "MQTT"
    needs_declared_capabilities = True
    config_schema = {
        "broker": {"type": "string", "label": "Broker host", "default": "localhost"},
        "port": {"type": "number", "label": "Broker port", "default": 1883},
        "tls": {"type": "boolean", "label": "Use TLS", "default": False},
        "username": {"type": "string", "label": "Username"},
        "password": {"type": "string", "label": "Password", "secret": True},
        "templates": {"type": "templates", "label": "Topic/payload templates"},
        "state_topic": {"type": "string", "label": "Position state topic (JSON)"},
    }

    def __init__(self, camera_id, config, logger=None, client=None):
        super().__init__(camera_id, config, logger)
        self._client = client
        self._state: Dict = {}
        self._state_event = threading.Event()

    def _template(self, action) -> Optional[Dict]:
        return (self.config.get("templates") or {}).get(action)

    def _do_connect(self) -> Capabilities:
        if self._client is None:
            try:
                import paho.mqtt.client as mqtt
            except ImportError as exc:
                raise DriverError("paho-mqtt is not installed") from exc
            try:
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                     client_id=f"octoptz-{self.camera_id}")
            except AttributeError:  # paho-mqtt < 2.0
                client = mqtt.Client(client_id=f"octoptz-{self.camera_id}")
            if self.config.get("username"):
                client.username_pw_set(self.config["username"], self.config.get("password"))
            if self.config.get("tls"):
                client.tls_set()
            client.on_message = self._on_message
            try:
                client.connect(self.config.get("broker", "localhost"),
                               int(self.config.get("port", 1883)), keepalive=30)
            except OSError as exc:
                raise DriverError(f"MQTT connect failed: {exc.__class__.__name__}") from exc
            client.loop_start()
            self._client = client
        if self.config.get("state_topic"):
            self._client.subscribe(self.config["state_topic"])
        has = lambda a: self._template(a) is not None  # noqa: E731
        return Capabilities(
            pan=has("continuous") or has("absolute") or has("relative"),
            tilt=has("continuous") or has("absolute") or has("relative"),
            zoom=ZOOM_UNSPECIFIED, absolute=has("absolute"), relative=has("relative"),
            continuous=has("continuous"), speed_control=True,
            position_feedback=bool(self.config.get("state_topic")),
            presets=has("goto_preset"))

    def _do_disconnect(self):
        if self._client is not None:
            try:
                self._client.loop_stop()
                self._client.disconnect()
            finally:
                self._client = None

    def _on_message(self, _client, _userdata, msg):
        try:
            self._state = json.loads(msg.payload.decode("utf-8"))
            self._state_event.set()
        except (ValueError, UnicodeDecodeError):
            self.logger.debug("Ignoring non-JSON MQTT state message")

    def _publish(self, action: str, **values):
        tpl = self._template(action)
        if not tpl or not tpl.get("topic"):
            raise DriverError(f"No MQTT template configured for '{action}'")
        topic = tpl["topic"]
        if any(ch in topic for ch in "+#\0"):
            raise DriverError("MQTT command topics may not contain wildcards")
        payload = render_template(tpl.get("payload", ""), values, url_encode=False)
        info = self._client.publish(topic, payload, qos=int(tpl.get("qos", 0)))
        if getattr(info, "rc", 0) != 0:
            raise DriverError(f"MQTT publish failed (rc={info.rc})")

    def _dirs(self, pan=0.0, tilt=0.0, zoom=0.0):
        sign = lambda v: (v > 0) - (v < 0)  # noqa: E731
        return {"pan_dir": sign(pan), "tilt_dir": sign(tilt), "zoom_dir": sign(zoom)}

    def _do_move_continuous(self, pan, tilt, zoom):
        speed = max(abs(pan), abs(tilt), abs(zoom))
        self._publish("continuous", pan=pan, tilt=tilt, zoom=zoom, speed=speed,
                      speed_int=int(round(speed * 100)), **self._dirs(pan, tilt, zoom))

    def _do_stop(self):
        self._publish("stop")

    def _do_move_absolute(self, pan, tilt, zoom, speed):
        self._publish("absolute", pan=pan if pan is not None else "",
                      tilt=tilt if tilt is not None else "", zoom=zoom if zoom is not None else "",
                      speed=speed, speed_int=int(round(speed * 100)))

    def _do_move_relative(self, pan, tilt, zoom, speed):
        self._publish("relative", pan=pan, tilt=tilt, zoom=zoom, speed=speed,
                      speed_int=int(round(speed * 100)), **self._dirs(pan, tilt, zoom))

    def _do_get_position(self) -> Position:
        if not self._state and not self._state_event.wait(2.0):
            raise DriverError("No position received on the state topic")
        s = self._state
        try:
            return Position(float(s["pan"]) if "pan" in s else None,
                            float(s["tilt"]) if "tilt" in s else None,
                            float(s["zoom"]) if "zoom" in s else None)
        except (TypeError, ValueError) as exc:
            raise DriverError("State topic JSON needs numeric pan/tilt/zoom") from exc

    def _do_list_presets(self):
        return []

    def _do_goto_preset(self, token):
        self._publish("goto_preset", preset=token)
