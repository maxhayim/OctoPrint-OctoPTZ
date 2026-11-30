"""VISCA PTZ driver: serial (RS-232/RS-422 or USB-serial), raw TCP/UDP and
Sony VISCA-over-IP (UDP 52381 with the 8-byte payload header).

Byte sequences follow the Sony VISCA command set used by Sony EVI/SRG,
PTZOptics, OBSBOT (VISCA-capable models), Lumens, Marshall and others.
Mechanical ranges differ per model, so they are configurable and verified
by the calibration wizard.
"""

import socket
import struct
import threading
import time
from typing import Dict, List, Optional

from ..capabilities import ZOOM_OPTICAL, Capabilities, Range
from .base import DriverError, Position, PTZDriver

PAN_SPEED_MAX = 0x18
TILT_SPEED_MAX = 0x14
ZOOM_SPEED_MAX = 0x07

SONY_IP_COMMAND = 0x0100
SONY_IP_INQUIRY = 0x0110
SONY_IP_CONTROL = 0x0200


# -- pure encoders (unit-tested) -------------------------------------------------

def _nibbles16(value: int) -> bytes:
    value &= 0xFFFF
    return bytes([(value >> 12) & 0xF, (value >> 8) & 0xF, (value >> 4) & 0xF, value & 0xF])


def _from_nibbles(data: bytes) -> int:
    value = 0
    for b in data:
        value = (value << 4) | (b & 0xF)
    return value


def _signed16(value: int) -> int:
    return value - 0x10000 if value & 0x8000 else value


def header(address: int) -> int:
    if not 1 <= address <= 7:
        raise ValueError("VISCA address must be 1-7")
    return 0x80 | address


def cmd_pan_tilt_drive(address: int, pan_dir: int, tilt_dir: int,
                       pan_speed: int, tilt_speed: int) -> bytes:
    """pan_dir/tilt_dir: -1, 0, +1. +pan = right, +tilt = up."""
    pan_speed = max(1, min(PAN_SPEED_MAX, pan_speed))
    tilt_speed = max(1, min(TILT_SPEED_MAX, tilt_speed))
    y = {-1: 0x01, 1: 0x02, 0: 0x03}[pan_dir]
    z = {1: 0x01, -1: 0x02, 0: 0x03}[tilt_dir]
    return bytes([header(address), 0x01, 0x06, 0x01, pan_speed, tilt_speed, y, z, 0xFF])


def cmd_pan_tilt_stop(address: int) -> bytes:
    return cmd_pan_tilt_drive(address, 0, 0, 1, 1)


def cmd_pan_tilt_absolute(address: int, pan: int, tilt: int,
                          pan_speed: int, tilt_speed: int) -> bytes:
    pan_speed = max(1, min(PAN_SPEED_MAX, pan_speed))
    tilt_speed = max(1, min(TILT_SPEED_MAX, tilt_speed))
    return (bytes([header(address), 0x01, 0x06, 0x02, pan_speed, tilt_speed])
            + _nibbles16(pan) + _nibbles16(tilt) + b"\xff")


def cmd_pan_tilt_relative(address: int, pan: int, tilt: int,
                          pan_speed: int, tilt_speed: int) -> bytes:
    pan_speed = max(1, min(PAN_SPEED_MAX, pan_speed))
    tilt_speed = max(1, min(TILT_SPEED_MAX, tilt_speed))
    return (bytes([header(address), 0x01, 0x06, 0x03, pan_speed, tilt_speed])
            + _nibbles16(pan) + _nibbles16(tilt) + b"\xff")


def cmd_home(address: int) -> bytes:
    return bytes([header(address), 0x01, 0x06, 0x04, 0xFF])


def cmd_zoom_stop(address: int) -> bytes:
    return bytes([header(address), 0x01, 0x04, 0x07, 0x00, 0xFF])


def cmd_zoom_drive(address: int, direction: int, speed: int) -> bytes:
    """direction +1 = tele (in), -1 = wide (out)."""
    if direction == 0:
        return cmd_zoom_stop(address)
    speed = max(0, min(ZOOM_SPEED_MAX, speed))
    code = (0x20 if direction > 0 else 0x30) | speed
    return bytes([header(address), 0x01, 0x04, 0x07, code, 0xFF])


def cmd_zoom_direct(address: int, position: int) -> bytes:
    return bytes([header(address), 0x01, 0x04, 0x47]) + _nibbles16(position) + b"\xff"


def cmd_preset(address: int, action: str, number: int) -> bytes:
    op = {"reset": 0x00, "set": 0x01, "recall": 0x02}[action]
    if not 0 <= number <= 0xFF:
        raise ValueError("preset number out of range")
    return bytes([header(address), 0x01, 0x04, 0x3F, op, number, 0xFF])


def inq_pan_tilt_position(address: int) -> bytes:
    return bytes([header(address), 0x09, 0x06, 0x12, 0xFF])


def inq_zoom_position(address: int) -> bytes:
    return bytes([header(address), 0x09, 0x04, 0x47, 0xFF])


def parse_pan_tilt_reply(reply: bytes):
    # y0 50 0w 0w 0w 0w 0z 0z 0z 0z FF
    if len(reply) != 11 or reply[1] != 0x50:
        raise DriverError(f"Unexpected pan/tilt inquiry reply {reply.hex()}")
    return _signed16(_from_nibbles(reply[2:6])), _signed16(_from_nibbles(reply[6:10]))


def parse_zoom_reply(reply: bytes) -> int:
    if len(reply) != 7 or reply[1] != 0x50:
        raise DriverError(f"Unexpected zoom inquiry reply {reply.hex()}")
    return _from_nibbles(reply[2:6])


def classify_reply(reply: bytes) -> str:
    if len(reply) < 3:
        return "invalid"
    kind = reply[1] & 0xF0
    if kind == 0x40:
        return "ack"
    if kind == 0x50:
        return "completion"
    if kind == 0x60:
        return "error"
    return "unknown"


VISCA_ERRORS = {0x01: "message length error", 0x02: "syntax error",
                0x03: "command buffer full", 0x04: "command cancelled",
                0x05: "no socket", 0x41: "command not executable"}


def sony_ip_wrap(payload: bytes, payload_type: int, sequence: int) -> bytes:
    return struct.pack(">HHI", payload_type, len(payload), sequence & 0xFFFFFFFF) + payload


def sony_ip_unwrap(packet: bytes) -> bytes:
    if len(packet) < 8:
        raise DriverError("Short VISCA-over-IP packet")
    _ptype, length, _seq = struct.unpack(">HHI", packet[:8])
    return packet[8:8 + length]


# -- transports ---------------------------------------------------------------------

class Transport:
    def send(self, payload: bytes, inquiry: bool = False) -> None:
        raise NotImplementedError

    def read_packet(self, timeout: float) -> bytes:
        raise NotImplementedError

    def close(self) -> None:
        pass


class SerialTransport(Transport):
    def __init__(self, port: str, baudrate: int = 9600):
        import serial  # pyserial

        self._serial = serial.Serial(port, baudrate=baudrate, timeout=0.05)

    def send(self, payload, inquiry=False):
        self._serial.write(payload)

    def read_packet(self, timeout):
        deadline = time.monotonic() + timeout
        buf = bytearray()
        while time.monotonic() < deadline:
            chunk = self._serial.read(1)
            if not chunk:
                continue
            buf += chunk
            if chunk == b"\xff":
                return bytes(buf)
        raise DriverError("VISCA serial reply timed out")

    def close(self):
        self._serial.close()


class TcpTransport(Transport):
    def __init__(self, host: str, port: int, timeout: float = 2.0):
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._buf = bytearray()

    def send(self, payload, inquiry=False):
        self._sock.sendall(payload)

    def read_packet(self, timeout):
        self._sock.settimeout(timeout)
        while b"\xff" not in self._buf:
            try:
                chunk = self._sock.recv(64)
            except socket.timeout:
                raise DriverError("VISCA TCP reply timed out")
            if not chunk:
                raise DriverError("VISCA TCP connection closed")
            self._buf += chunk
        end = self._buf.index(b"\xff") + 1
        packet, self._buf = bytes(self._buf[:end]), self._buf[end:]
        return packet

    def close(self):
        self._sock.close()


class UdpTransport(Transport):
    """Raw VISCA over UDP, or Sony VISCA-over-IP when ``sony_header`` is set."""

    def __init__(self, host: str, port: int, sony_header: bool):
        self._addr = (host, port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sony = sony_header
        self._seq = 0
        if sony_header:
            # Reset the camera's sequence counter.
            self._sock.sendto(sony_ip_wrap(b"\x01", SONY_IP_CONTROL, 0), self._addr)

    def send(self, payload, inquiry=False):
        if self._sony:
            self._seq += 1
            payload = sony_ip_wrap(payload, SONY_IP_INQUIRY if inquiry else SONY_IP_COMMAND,
                                   self._seq)
        self._sock.sendto(payload, self._addr)

    def read_packet(self, timeout):
        self._sock.settimeout(timeout)
        while True:
            try:
                data, addr = self._sock.recvfrom(128)
            except socket.timeout:
                raise DriverError("VISCA UDP reply timed out")
            if addr[0] != self._addr[0]:
                continue
            if self._sony:
                ptype = struct.unpack(">H", data[:2])[0] if len(data) >= 2 else 0
                if ptype == SONY_IP_CONTROL or ptype == 0x0201:
                    continue  # control reply (sequence reset ack)
                data = sony_ip_unwrap(data)
            return data

    def close(self):
        self._sock.close()


# -- driver ----------------------------------------------------------------------------

class ViscaDriver(PTZDriver):
    key = "visca"
    name = "VISCA (serial, USB-serial, TCP, UDP, Sony VISCA-over-IP)"
    config_schema = {
        "transport": {"type": "select", "label": "Transport",
                      "options": ["serial", "tcp", "udp", "sony_ip"], "default": "serial"},
        "serial_port": {"type": "string", "label": "Serial device", "default": "/dev/ttyUSB0"},
        "baudrate": {"type": "number", "label": "Baud rate", "default": 9600},
        "host": {"type": "string", "label": "Camera host"},
        "port": {"type": "number", "label": "Port (5678 raw TCP, 52381 Sony IP)", "default": 52381},
        "address": {"type": "number", "label": "VISCA address (1-7)", "default": 1},
        "pan_min": {"type": "number", "label": "Pan minimum (camera units)", "default": -2448},
        "pan_max": {"type": "number", "label": "Pan maximum", "default": 2448},
        "tilt_min": {"type": "number", "label": "Tilt minimum", "default": -432},
        "tilt_max": {"type": "number", "label": "Tilt maximum", "default": 1296},
        "zoom_max": {"type": "number", "label": "Zoom maximum (0 = no zoom)", "default": 16384},
        "has_presets": {"type": "boolean", "label": "Camera supports VISCA presets", "default": True},
    }

    reply_timeout = 1.0

    def __init__(self, camera_id, config, logger=None, transport: Optional[Transport] = None):
        super().__init__(camera_id, config, logger)
        self._transport = transport
        self._io_lock = threading.Lock()

    @property
    def address(self) -> int:
        return int(self.config.get("address", 1))

    def _cfg(self, key):
        return float(self.config.get(key, self.config_schema[key]["default"]))

    def _open_transport(self) -> Transport:
        kind = self.config.get("transport", "serial")
        if kind == "serial":
            return SerialTransport(self.config.get("serial_port", "/dev/ttyUSB0"),
                                   int(self.config.get("baudrate", 9600)))
        host = self.config.get("host")
        if not host:
            raise DriverError("VISCA host is not configured")
        port = int(self.config.get("port", 52381 if kind == "sony_ip" else 5678))
        if kind == "tcp":
            return TcpTransport(host, port)
        return UdpTransport(host, port, sony_header=(kind == "sony_ip"))

    def _exchange(self, payload: bytes, inquiry: bool = False) -> bytes:
        """Send a command and return the completion/inquiry reply."""
        with self._io_lock:
            self._transport.send(payload, inquiry=inquiry)
            deadline = time.monotonic() + self.reply_timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DriverError("VISCA reply timed out")
                reply = self._transport.read_packet(remaining)
                kind = classify_reply(reply)
                if kind == "error":
                    code = reply[2] if len(reply) > 2 else 0
                    raise DriverError(f"VISCA error: {VISCA_ERRORS.get(code, hex(code))}")
                if kind == "ack" and not inquiry:
                    return reply  # do not block on motion completion
                if kind == "completion":
                    return reply

    # -- range mapping
    def _to_units(self, value: float, low: float, high: float) -> int:
        return int(round(low + (value + 1.0) / 2.0 * (high - low)))

    def _from_units(self, units: int, low: float, high: float) -> float:
        if high == low:
            return 0.0
        return (units - low) / (high - low) * 2.0 - 1.0

    def _do_connect(self) -> Capabilities:
        if self._transport is None:
            self._transport = self._open_transport()
        zoom_max = self._cfg("zoom_max")
        caps = Capabilities(
            pan=True, tilt=True, zoom=ZOOM_OPTICAL if zoom_max > 0 else "none",
            absolute=True, relative=True, continuous=True, speed_control=True,
            presets=bool(self.config.get("has_presets", True)),
            pan_range=Range(self._cfg("pan_min"), self._cfg("pan_max")),
            tilt_range=Range(self._cfg("tilt_min"), self._cfg("tilt_max")),
            zoom_range=Range(0, zoom_max) if zoom_max > 0 else None,
        )
        # Position inquiry tells us whether feedback works on this model.
        try:
            parse_pan_tilt_reply(self._exchange(inq_pan_tilt_position(self.address), True))
            caps.position_feedback = True
        except DriverError as exc:
            caps.notes.append(f"Position inquiry unavailable: {exc}")
        return caps

    def _do_disconnect(self):
        if self._transport:
            self._transport.close()
            self._transport = None

    def _speeds(self, speed: float):
        return (max(1, round(speed * PAN_SPEED_MAX)), max(1, round(speed * TILT_SPEED_MAX)))

    def _do_move_absolute(self, pan, tilt, zoom, speed):
        if pan is not None or tilt is not None:
            if pan is None or tilt is None:
                current = self._do_get_position()
                pan = current.pan if pan is None else pan
                tilt = current.tilt if tilt is None else tilt
            ps, ts = self._speeds(speed)
            self._exchange(cmd_pan_tilt_absolute(
                self.address,
                self._to_units(pan, self._cfg("pan_min"), self._cfg("pan_max")),
                self._to_units(tilt, self._cfg("tilt_min"), self._cfg("tilt_max")), ps, ts))
        if zoom is not None:
            self._exchange(cmd_zoom_direct(self.address, int(round(zoom * self._cfg("zoom_max")))))

    def _do_move_relative(self, pan, tilt, zoom, speed):
        if pan or tilt:
            ps, ts = self._speeds(speed)
            pan_units = int(round(pan / 2.0 * (self._cfg("pan_max") - self._cfg("pan_min"))))
            tilt_units = int(round(tilt / 2.0 * (self._cfg("tilt_max") - self._cfg("tilt_min"))))
            self._exchange(cmd_pan_tilt_relative(self.address, pan_units, tilt_units, ps, ts))
        if zoom:
            current = self._query_zoom()
            target = max(0.0, min(1.0, current + zoom))
            self._exchange(cmd_zoom_direct(self.address, int(round(target * self._cfg("zoom_max")))))

    def _do_move_continuous(self, pan, tilt, zoom):
        sign = lambda v: (v > 0) - (v < 0)  # noqa: E731
        if pan or tilt:
            self._exchange(cmd_pan_tilt_drive(
                self.address, sign(pan), sign(tilt),
                max(1, round(abs(pan) * PAN_SPEED_MAX)), max(1, round(abs(tilt) * TILT_SPEED_MAX))))
        else:
            self._exchange(cmd_pan_tilt_stop(self.address))
        if self.capabilities.has_zoom:
            self._exchange(cmd_zoom_drive(self.address, sign(zoom),
                                          round(abs(zoom) * ZOOM_SPEED_MAX)))

    def _do_stop(self):
        self._exchange(cmd_pan_tilt_stop(self.address))
        if self.capabilities.has_zoom:
            self._exchange(cmd_zoom_stop(self.address))

    def _query_zoom(self) -> float:
        zoom_max = self._cfg("zoom_max")
        if zoom_max <= 0:
            return 0.0
        return parse_zoom_reply(self._exchange(inq_zoom_position(self.address), True)) / zoom_max

    def _do_get_position(self) -> Position:
        pan, tilt = parse_pan_tilt_reply(
            self._exchange(inq_pan_tilt_position(self.address), True))
        zoom = self._query_zoom() if self.capabilities.has_zoom else None
        return Position(self._from_units(pan, self._cfg("pan_min"), self._cfg("pan_max")),
                        self._from_units(tilt, self._cfg("tilt_min"), self._cfg("tilt_max")),
                        zoom)

    # VISCA has no preset listing; OctoPTZ keeps names, the camera keeps positions.
    def _do_list_presets(self) -> List[Dict]:
        return []

    def _do_goto_preset(self, token):
        self._exchange(cmd_preset(self.address, "recall", int(token)))

    def _do_set_preset(self, name, token):
        number = int(token) if token is not None else 0
        self._exchange(cmd_preset(self.address, "set", number))
        return str(number)

    def _do_remove_preset(self, token):
        self._exchange(cmd_preset(self.address, "reset", int(token)))

    def home(self):
        self._exchange(cmd_home(self.address))
