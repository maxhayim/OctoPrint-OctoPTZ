"""OctoPTZ OctoPrint plugin implementation."""

import copy
import json
import logging
import os
import platform
import threading
import time

import flask
import octoprint.plugin
from flask_babel import gettext
from octoprint.access import ADMIN_GROUP, USER_GROUP
from octoprint.access.permissions import Permissions
from octoprint.events import Events
from octoprint.util import RepeatedTimer

from . import __version__
from .automation import ACTIONS, EVENTS, Automation
from .camera.capabilities import CapabilityError
from .camera.drivers import DriverError, describe_drivers
from .camera.manager import CameraManager
from .recording.store import RecordingStore
from .security import (RateLimiter, ValidationError, collect_secrets, mask_secrets, redact,
                       restore_secrets, slugify, validate_path_name)
from .settings import (CAMERA_TEMPLATE, DEFAULTS, SETTINGS_VERSION, camera_tracking,
                       export_config, fill_secrets, import_config, normalise_camera,
                       validate_camera)
from .streaming.access import AccessPolicy, mint_session_token, new_stream_token
from .streaming.media_engine import MediaEngine
from .streaming.redistribution import CLIENT_GUIDES, build_outputs
from .tracking.calibration import WIZARD_STEPS, PrinterCameraModel, gain_from_shift
from .tracking.engine import MODES, TrackingEngine
from .tracking.telemetry import PrinterTelemetry
from .workers.supervisor import Supervisor

PERMS = [
    ("VIEW", "View cameras", "View OctoPTZ camera video and status", [USER_GROUP]),
    ("CONTROL", "Control camera movement", "Move cameras manually and recall presets", [USER_GROUP]),
    ("TRACKING", "Manage tracking", "Start, stop and configure automatic tracking", [USER_GROUP]),
    ("CAMERAS", "Manage cameras", "Add, edit, test and calibrate cameras", [ADMIN_GROUP]),
    ("STREAMS", "Manage stream outputs", "See stream credentials, manage outputs and tokens",
     [ADMIN_GROUP]),
    ("RECORDINGS", "Manage recordings", "Record, download and delete recordings and snapshots",
     [USER_GROUP]),
    ("ADMIN", "OctoPTZ administration", "Diagnostics, media engine installation, import/export",
     [ADMIN_GROUP]),
]


def _perm(key):
    return getattr(Permissions, f"PLUGIN_OCTOPTZ_{key}")


def _error(message, status=400, **extra):
    return flask.make_response(flask.jsonify(error=message, **extra), status)


class OctoPTZPlugin(
    octoprint.plugin.StartupPlugin,
    octoprint.plugin.ShutdownPlugin,
    octoprint.plugin.SettingsPlugin,
    octoprint.plugin.AssetPlugin,
    octoprint.plugin.TemplatePlugin,
    octoprint.plugin.BlueprintPlugin,
    octoprint.plugin.EventHandlerPlugin,
    octoprint.plugin.ProgressPlugin,
    octoprint.plugin.WebcamProviderPlugin,
    octoprint.plugin.WizardPlugin,
):
    def __init__(self):
        self.supervisor = None
        self.cameras = None
        self.media = None
        self.tracking = None
        self.automation = None
        self.telemetry = PrinterTelemetry()
        self.access = None
        self.recordings = None
        self._storage_timer = None
        self._port = 5000
        self._timelapse_capture = False
        self._hook_printing = False
        self._ptz_limiter = None
        self._api_limiter = None
        self._started = threading.Event()
        self._recent_errors = []

    # ------------------------------------------------------------------ lifecycle
    def initialize(self):
        level = self._settings.get(["logging", "level"]) or "INFO"
        self._logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
        handler = _ErrorCollector(self._recent_errors)
        self._logger.addHandler(handler)
        data = self.get_plugin_data_folder()
        self.supervisor = Supervisor(os.path.join(data, "children.json"), self._logger)
        self.supervisor.reap_orphans()
        self.cameras = CameraManager(self._notify, self._logger.getChild("cameras"))
        self.media = MediaEngine(data, self._logger.getChild("media"), self.supervisor)
        rec_root = self._settings.get(["streaming", "recording", "path"]) or os.path.join(data, "recordings")
        self.recordings = RecordingStore(rec_root)
        limits = self._settings.get(["rate_limits"]) or {}
        self._ptz_limiter = RateLimiter(limits.get("ptz_per_second", 15), limits.get("ptz_burst", 30))
        self._api_limiter = RateLimiter(limits.get("api_per_second", 5), limits.get("api_burst", 20))

    def on_startup(self, host, port):
        self._port = int(port or 5000)

    def on_after_startup(self):
        settings = self._all_settings()
        if fill_secrets(settings):
            self._settings.set(["streaming", "auth"], settings["streaming"]["auth"])
            self._settings.save()
        self.access = AccessPolicy(settings["streaming"])
        self.automation = Automation(self._action_handlers(), self._camera_ids,
                                     lambda: self._settings.get(["primary_camera"]) or "",
                                     self._logger.getChild("automation"))
        self.automation.update(settings.get("events"))
        cams = self._camera_configs(settings)
        self.cameras.load(cams)
        self.tracking = TrackingEngine(self.cameras, self.media.tap, self.supervisor,
                                       self.telemetry, self._notify,
                                       self._logger.getChild("tracking"),
                                       settings.get("performance") or {})
        # Media start may download nothing and must never delay OctoPrint's startup.
        threading.Thread(target=self._start_media, args=(settings, cams), daemon=True,
                         name="octoptz-media-start").start()
        threading.Thread(target=self._position_poller, daemon=True,
                         name="octoptz-position").start()
        self._storage_timer = RepeatedTimer(600, self._enforce_storage_limit, run_first=True, daemon=True)
        self._storage_timer.start()
        self._started.set()
        self._logger.info("OctoPTZ %s started with %d camera(s)", __version__, len(cams))

    def _start_media(self, settings, cams):
        try:
            self.media.configure(settings["streaming"], cams, self._auth_url())
            self.media.start()
        except Exception:  # noqa: BLE001
            self._logger.exception("Media engine failed to start")

    def on_shutdown(self):
        if self._storage_timer:
            self._storage_timer.cancel()
        for comp in (self.tracking, self.cameras):
            try:
                if comp:
                    comp.shutdown()
            except Exception:  # noqa: BLE001
                self._logger.exception("Shutdown error")
        if self.automation:
            self.automation.stop()
        if self.media:
            self.media.stop()
        if self.supervisor:
            self.supervisor.stop_all()

    def _auth_url(self):
        return f"http://127.0.0.1:{self._port}/plugin/octoptz/media_auth"

    def _enforce_storage_limit(self):
        """Settings → Recording → Storage limit: delete the oldest recordings above it.
        (Time-based retention is done by MediaMTX's recordDeleteAfter.)"""
        rec = self._settings.get(["streaming", "recording"]) or {}
        try:
            limit_gb = float(rec.get("max_storage_gb") or 0)
        except (TypeError, ValueError):
            return
        if not self.recordings or limit_gb <= 0:
            return
        try:
            removed = self.recordings.enforce_limit(int(limit_gb * 1024 ** 3))
        except OSError as exc:
            self._logger.warning("Could not enforce the recording storage limit: %s", exc)
            return
        if removed:
            self._logger.info("Recordings above %s GB: removed the %d oldest file(s)", limit_gb, removed)

    def _position_poller(self):
        """Keeps last known positions fresh for status and soft limits."""
        while True:
            time.sleep(2.0)
            if not self.cameras:
                continue
            for cam in self.cameras.all():
                if cam.connected and cam.capabilities.position_feedback:
                    try:
                        cam.submit("position", {}, "event")
                    except Exception:  # noqa: BLE001
                        pass

    # ------------------------------------------------------------------ settings
    def get_settings_defaults(self):
        return copy.deepcopy(DEFAULTS)

    def get_settings_version(self):
        return SETTINGS_VERSION

    def get_settings_restricted_paths(self):
        return {"admin": [["streaming"], ["cameras"], ["performance"], ["logging"]],
                "user": [["events"], ["tracking_defaults"], ["primary_camera"], ["timelapse"]]}

    def on_settings_load(self):
        data = octoprint.plugin.SettingsPlugin.on_settings_load(self)
        return mask_secrets(data)

    def on_settings_save(self, data):
        current = self._all_settings()
        data = restore_secrets(data, current)
        if "cameras" in data:
            cams, seen = [], set()
            for cam in data["cameras"] or []:
                if not cam.get("id"):
                    cam["id"] = self._unique_id(cam.get("name") or "camera", seen)
                problems = validate_camera(cam)
                if problems:
                    self._logger.warning("Rejected camera %s: %s", cam.get("id"), "; ".join(problems))
                    raise ValidationError(f"Camera {cam.get('id')}: {'; '.join(problems)}")
                cam = normalise_camera(cam)
                if cam["id"] in seen:
                    raise ValidationError(f"Duplicate camera id {cam['id']}")
                seen.add(cam["id"])
                cams.append(cam)
            data["cameras"] = cams
        result = octoprint.plugin.SettingsPlugin.on_settings_save(self, data)
        self._apply_settings()
        return result

    def _unique_id(self, name, seen):
        base = slugify(name)
        existing = set(self._camera_ids()) | set(seen)
        cid, n = base, 2
        while cid in existing:
            cid = f"{base}-{n}"
            n += 1
        return cid

    def _apply_settings(self):
        settings = self._all_settings()
        level = (settings.get("logging") or {}).get("level", "INFO")
        self._logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
        if self.access:
            self.access.update(settings["streaming"])
        if self.automation:
            self.automation.update(settings.get("events"))
        rec_root = settings["streaming"].get("recording", {}).get("path") or \
            os.path.join(self.get_plugin_data_folder(), "recordings")
        self.recordings.set_root(rec_root)
        cams = self._camera_configs(settings)
        self.cameras.load(cams)
        if self.tracking:
            self.tracking.resources.update(settings.get("performance") or {})
            self.tracking.reload()
        threading.Thread(target=self.media.reload, args=(settings["streaming"], cams,
                                                         self._auth_url()), daemon=True).start()

    def _all_settings(self):
        data = self._settings.get([], merged=True, asdict=True) or {}
        return copy.deepcopy(data)

    def _camera_configs(self, settings=None):
        settings = settings or self._all_settings()
        out = []
        for cam in settings.get("cameras") or []:
            try:
                cam = normalise_camera(cam)
            except ValidationError:
                continue
            cam["tracking"] = camera_tracking(settings, cam)
            out.append(cam)
        return out

    def _camera_ids(self):
        return [c["id"] for c in self._settings.get(["cameras"]) or [] if c.get("id")]

    def _camera_config(self, cam_id):
        for c in self._settings.get(["cameras"]) or []:
            if c.get("id") == cam_id:
                return copy.deepcopy(c)
        return None

    def _save_camera_field(self, cam_id, path, value):
        cams = copy.deepcopy(self._settings.get(["cameras"]) or [])
        for c in cams:
            if c.get("id") == cam_id:
                node = c
                for key in path[:-1]:
                    node = node.setdefault(key, {})
                node[path[-1]] = value
                break
        else:
            raise KeyError(cam_id)
        self._settings.set(["cameras"], cams)
        self._settings.save()

    # ------------------------------------------------------------------ permissions
    def get_additional_permissions(self, *args, **kwargs):
        return [{"key": key, "name": name, "description": gettext(desc),
                 "default_groups": groups, "roles": [key.lower()]}
                for key, name, desc, groups in PERMS]

    # ------------------------------------------------------------------ assets & templates
    def get_assets(self):
        return {"js": ["js/octoptz_whep.js", "js/octoptz.js", "js/octoptz_settings.js",
                       "js/octoptz_webcam.js"],
                "css": ["css/octoptz.css"]}

    def get_template_configs(self):
        return [
            {"type": "tab", "name": "OctoPTZ", "template": "octoptz_tab.jinja2",
             "custom_bindings": True},
            {"type": "settings", "name": "OctoPTZ", "template": "octoptz_settings.jinja2",
             "custom_bindings": True},
            {"type": "webcam", "name": "OctoPTZ", "template": "octoptz_webcam.jinja2",
             "custom_bindings": True},
            {"type": "wizard", "name": "OctoPTZ", "template": "octoptz_wizard.jinja2",
             "custom_bindings": True},
        ]

    def is_template_autoescaped(self):
        return True

    def get_template_vars(self):
        from .streaming.mediamtx import MEDIAMTX_VERSION

        return {"version": __version__, "modes": MODES, "actions": ACTIONS, "events": EVENTS,
                "wizard_steps": WIZARD_STEPS, "mediamtx_version": MEDIAMTX_VERSION,
                "mediamtx_dir": os.path.join(self.get_plugin_data_folder(), "bin")}

    # Wizard: shown until the media engine and at least one camera exist.
    def is_wizard_required(self):
        return not self._settings.get(["cameras"])

    def get_wizard_version(self):
        return 1

    # ------------------------------------------------------------------ webcam provider
    def get_webcam_configurations(self):
        from octoprint.schema.webcam import Webcam, WebcamCompatibility

        if not self._settings.get_boolean(["webcam", "provide"]):
            return []
        out = []
        for cam in self._settings.get(["cameras"]) or []:
            if not cam.get("enabled", True) or not (cam.get("outputs") or {}).get("webcam", True):
                continue
            cid = cam["id"]
            cal = cam.get("calibration") or {}
            base = f"/plugin/octoptz/stream/{cid}"
            out.append(Webcam(
                name=f"octoptz_{cid}", displayName=f"OctoPTZ: {cam.get('name') or cid}",
                canSnapshot=True, snapshotDisplay=f"{base}/snapshot.jpg",
                flipH=bool(cal.get("flip_h")), flipV=bool(cal.get("flip_v")),
                rotate90=bool(cal.get("rotate90")),
                compat=WebcamCompatibility(stream=f"{base}/mjpeg", snapshot=f"{base}/snapshot.jpg"),
                extras={"octoptz_camera": cid}))
        return out

    def take_webcam_snapshot(self, webcamName):
        from octoprint.webcams import WebcamNotAbleToTakeSnapshotException

        cid = webcamName[len("octoptz_"):] if webcamName.startswith("octoptz_") else webcamName
        if self.media is None or cid not in self.media.taps:
            raise WebcamNotAbleToTakeSnapshotException(webcamName)
        if self._timelapse_capture:
            self._timelapse_capture = False
            self._timelapse_position(cid)
        frame = self.media.snapshot(cid, timeout=8.0)
        if not frame:
            raise WebcamNotAbleToTakeSnapshotException(webcamName)
        return iter([frame])

    def _timelapse_position(self, cid):
        """Optional dedicated timelapse preset: move, settle, then capture."""
        tl = self._settings.get(["timelapse"]) or {}
        if not tl.get("preset") or (tl.get("camera") and tl["camera"] != cid):
            return
        cfg = self._camera_config(cid) or {}
        preset = next((p for p in cfg.get("presets") or [] if p.get("name") == tl["preset"]), None)
        if not preset:
            return
        try:
            cam = self.cameras.get(cid)
            cam.call("goto_preset", {"preset": preset}, "event", timeout=5)
            time.sleep(float(tl.get("settle_seconds", 1.5)))
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("Timelapse preset failed: %s", exc)

    # ------------------------------------------------------------------ events
    def on_event(self, event, payload):
        if event == Events.POSITION_UPDATE:
            self.telemetry.on_position_update(payload or {})
            return
        if event == Events.CAPTURE_START:
            self._timelapse_capture = True
            return
        if event in (Events.PRINT_DONE, Events.PRINT_FAILED, Events.PRINT_CANCELLED):
            self.telemetry.printing = False
        if event in EVENTS and self.automation:
            self.automation.on_event(event)
            self._notify("event", {"event": event})

    def on_print_progress(self, storage, path, progress):
        self._notify("progress", {"progress": progress})

    def gcode_sent_hook(self, comm_instance, phase, cmd, cmd_type, gcode, *args, **kwargs):
        # Runs on the printer communication thread: a tiny parse, nothing else.
        try:
            # Detect the start of a job here, in order with the G-code stream;
            # the PrintStarted event arrives later, after the first moves.
            is_printing = getattr(comm_instance, "isPrinting", None)
            printing = bool(is_printing()) if callable(is_printing) else False
            if printing and not self._hook_printing:
                self.telemetry.reset()
                self.telemetry.printing = True
            self._hook_printing = printing
            if gcode:
                self.telemetry.on_gcode_sent(cmd)
        except Exception:  # noqa: BLE001 — never disturb printing
            pass

    def _action_handlers(self):
        def start_tracking(cid, a):
            self.tracking.set_mode(cid, a.get("mode") or "follow_print")

        def stop_tracking(cid, a):
            self.tracking.set_mode(cid, "off")

        def goto_preset(cid, a):
            cfg = self._camera_config(cid) or {}
            preset = next((p for p in cfg.get("presets") or [] if p.get("name") == a.get("preset")), None)
            if not preset:
                raise ValueError(f"No preset named {a.get('preset')}")
            self.cameras.get(cid).call("goto_preset", {"preset": preset}, "event")

        def overview(cid, a):
            self.tracking.set_mode(cid, "overview")

        def start_recording(cid, a):
            self.media.set_recording(cid, True)

        def stop_recording(cid, a):
            self.media.set_recording(cid, False)

        def snapshot(cid, a):
            frame = self.media.snapshot(cid)
            if frame:
                self.recordings.save_snapshot(cid, frame)

        def set_output(enabled):
            def handler(cid, a):
                cfg = self._camera_config(cid) or {}
                fwd = (cfg.get("outputs") or {}).get("forward") or []
                for f in fwd:
                    if f.get("name") == a.get("target"):
                        f["enabled"] = enabled
                self._save_camera_field(cid, ["outputs", "forward"], fwd)
                self._apply_settings()
            return handler

        return {"start_tracking": start_tracking, "stop_tracking": stop_tracking,
                "set_mode": start_tracking, "goto_preset": goto_preset, "overview": overview,
                "start_recording": start_recording, "stop_recording": stop_recording,
                "snapshot": snapshot, "enable_output": set_output(True),
                "disable_output": set_output(False)}

    # ------------------------------------------------------------------ messaging
    def _notify(self, kind, data):
        try:
            self._plugin_manager.send_plugin_message(self._identifier, {"type": kind, "data": data})
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ access helpers
    def stream_access_ok(self, tornado_request, cam_id, token):
        if self.access and token and self.access.check_token(token, cam_id):
            return True
        if self.access and self.access.mode == "open_read":
            return True
        try:
            from octoprint.server import app
            from octoprint.server.util.flask import permission_validator
            from octoprint.server.util.tornado import access_validation_factory

            access_validation_factory(app, permission_validator, _perm("VIEW"))(tornado_request)
            return True
        except Exception:  # noqa: BLE001 — any failure means no access
            return False

    def _require(self, key):
        if not _perm(key).can():
            flask.abort(403)

    def _limit(self, limiter):
        user = getattr(flask_login_current_user(), "get_id", lambda: None)() or flask.request.remote_addr
        if not limiter.allow(user):
            flask.abort(429)

    def _cam(self, cam_id):
        try:
            validate_path_name(cam_id)
            return self.cameras.get(cam_id)
        except (KeyError, ValidationError):
            flask.abort(404)

    def _json(self):
        data = flask.request.get_json(silent=True)
        if not isinstance(data, dict):
            flask.abort(400, description="Expected a JSON object")
        return data

    def _run(self, fn):
        try:
            return fn()
        except CapabilityError as exc:
            return _error(str(exc), 409, capability=exc.capability)
        except (ValidationError, ValueError, KeyError) as exc:
            return _error(str(exc), 400)
        except (DriverError, RuntimeError) as exc:
            return _error(redact(str(exc)), 502)

    # ------------------------------------------------------------------ blueprint
    def is_blueprint_protected(self):
        return False  # per-endpoint permission checks below; media_auth is localhost-only

    def is_blueprint_csrf_protected(self):
        return True

    @octoprint.plugin.BlueprintPlugin.route("/media_auth", methods=["POST"])
    @octoprint.plugin.BlueprintPlugin.csrf_exempt()
    def media_auth(self):
        # Called by MediaMTX for every connection. Localhost only.
        if flask.request.remote_addr not in ("127.0.0.1", "::1"):
            flask.abort(403)
        body = flask.request.get_json(silent=True) or {}
        if self.access and self.access.check_mediamtx(body):
            return "", 200
        return "", 401

    @octoprint.plugin.BlueprintPlugin.route("/status", methods=["GET"])
    def api_status(self):
        self._require("VIEW")
        media = self.media.stats() if self.media else {}
        cams = []
        for cam in self.cameras.all():
            st = cam.status()
            st["stream"] = media.get(cam.id)
            st["tracking"] = self.tracking.tracker(cam.id).status() if self.tracking else None
            cfg = self._camera_config(cam.id) or {}
            st["presets"] = [{k: p.get(k) for k in ("name", "event")} for p in cfg.get("presets") or []]
            st["audio"] = {"enabled": (cfg.get("audio") or {}).get("enabled", False),
                           "codec": (cfg.get("audio") or {}).get("codec", "aac")}
            st["video_type"] = (cfg.get("video") or {}).get("type")
            st["calibration"] = {k: (cfg.get("calibration") or {}).get(k) for k in
                                 ("flip_h", "flip_v", "rotate90", "overview")}
            cams.append(st)
        try:
            import psutil

            system = {"cpu": psutil.cpu_percent(None), "memory": psutil.virtual_memory().percent}
        except ImportError:
            system = {}
        return flask.jsonify(
            version=__version__, cameras=cams,
            primary=self._settings.get(["primary_camera"]) or (cams[0]["id"] if cams else ""),
            printer={"state": self._printer.get_state_string(),
                     "telemetry": self.telemetry.snapshot()},
            system=system,
            resources=self.tracking.resources.status() if self.tracking else None,
            media={"problems": self.media.problems if self.media else [],
                   "running": bool(self.supervisor.get("mediamtx"))},
            webrtc_port=(self._settings.get(["streaming", "ports"]) or {}).get("webrtc", 8889),
            protocols=self._settings.get(["streaming", "protocols"]),
            local_only=(self._settings.get(["streaming", "bind_address"]) or "127.0.0.1") in ("127.0.0.1", "::1"))

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/ptz", methods=["POST"])
    def api_ptz(self, cam_id):
        self._require("CONTROL")
        self._limit(self._ptz_limiter)
        cam = self._cam(cam_id)
        data = self._json()
        op = data.get("op")
        allowed = {"continuous", "stop", "absolute", "relative", "home", "overview"}
        if op not in allowed:
            return _error("op must be one of " + ", ".join(sorted(allowed)))
        args = {}
        for k in ("pan", "tilt", "zoom", "speed"):
            if data.get(k) is not None:
                try:
                    args[k] = max(-2.0, min(2.0, float(data[k])))
                except (TypeError, ValueError):
                    return _error(f"{k} must be a number")
        if op == "continuous":
            args.setdefault("pan", 0.0)
            args.setdefault("tilt", 0.0)
            args.setdefault("zoom", 0.0)
            args["deadman"] = 1.5
        if op == "stop":
            cam.submit("stop", {}, "manual")
            return flask.jsonify(ok=True)
        if op in ("continuous",):
            cam.submit(op, args, "manual")  # fire-and-forget keeps hold-to-move responsive
            return flask.jsonify(ok=True)
        return self._run(lambda: (cam.call(op, args, "manual"), flask.jsonify(ok=True))[1])

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/click", methods=["POST"])
    def api_click(self, cam_id):
        """Click-to-center: point in the image (0…1) → relative move."""
        self._require("CONTROL")
        self._limit(self._ptz_limiter)
        cam = self._cam(cam_id)
        data = self._json()
        try:
            x, y = float(data["x"]), float(data["y"])
        except (KeyError, TypeError, ValueError):
            return _error("x and y (0…1) required")
        tr = camera_tracking(self._all_settings(), self._camera_config(cam_id) or {})
        dx, dy = (x - 0.5) * 2, (0.5 - y) * 2
        args = {"pan": dx * float(tr.get("pan_gain", 0.25)),
                "tilt": dy * float(tr.get("tilt_gain", 0.25)), "speed": 0.8}
        return self._run(lambda: (cam.call("relative", args, "manual"), flask.jsonify(ok=True))[1])

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/position", methods=["GET"])
    def api_position(self, cam_id):
        self._require("VIEW")
        cam = self._cam(cam_id)
        return self._run(lambda: flask.jsonify(cam.call("position", {}, "event")))

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/presets", methods=["POST"])
    def api_presets(self, cam_id):
        self._require("CONTROL")
        cam = self._cam(cam_id)
        data = self._json()
        action = data.get("action")
        name = str(data.get("name") or "").strip()[:48]
        cfg = self._camera_config(cam_id) or {}
        presets = cfg.get("presets") or []

        def do():
            if action == "goto":
                preset = next((p for p in presets if p.get("name") == name), None)
                if not preset:
                    raise KeyError(f"No preset named {name}")
                cam.call("goto_preset", {"preset": preset}, "manual")
            elif action == "save":
                if not name:
                    raise ValueError("Preset name required")
                existing = next((p for p in presets if p.get("name") == name), None)
                native = existing.get("native_token") if existing else None
                if native is None and cam.capabilities.presets:
                    used = {str(p.get("native_token")) for p in presets}
                    native = next(str(i) for i in range(1, 250) if str(i) not in used)
                saved = cam.call("save_preset", {"name": name, "native_token": native}, "manual")
                if existing:
                    existing.update(saved)
                else:
                    presets.append(saved)
                self._save_camera_field(cam_id, ["presets"], presets)
            elif action == "delete":
                preset = next((p for p in presets if p.get("name") == name), None)
                if preset and preset.get("native_token") is not None and cam.capabilities.presets:
                    try:
                        cam.driver.remove_preset(preset["native_token"])
                    except (CapabilityError, DriverError):
                        pass
                self._save_camera_field(cam_id, ["presets"],
                                        [p for p in presets if p.get("name") != name])
            elif action == "rename":
                new = str(data.get("new_name") or "").strip()[:48]
                if not new:
                    raise ValueError("New name required")
                for p in presets:
                    if p.get("name") == name:
                        p["name"] = new
                self._save_camera_field(cam_id, ["presets"], presets)
            elif action == "assign":
                for p in presets:
                    if p.get("name") == name:
                        p["event"] = data.get("event") or ""
                self._save_camera_field(cam_id, ["presets"], presets)
                rules = self._settings.get(["events"]) or {}
                self.automation.update(rules)
            else:
                raise ValueError("action must be goto, save, delete, rename or assign")
            return flask.jsonify(ok=True, presets=self._camera_config(cam_id).get("presets"))

        return self._run(do)

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/tracking", methods=["POST"])
    def api_tracking(self, cam_id):
        self._require("TRACKING")
        self._cam(cam_id)
        data = self._json()
        mode = data.get("mode")
        target = data.get("target")
        if target is not None:
            try:
                target = [max(0.0, min(1.0, float(v))) for v in target][:4]
                if len(target) != 4 or target[2] < 0.01 or target[3] < 0.01:
                    raise ValueError
            except (TypeError, ValueError):
                return _error("target must be [x, y, w, h] in 0…1")
        return self._run(lambda: flask.jsonify(self.tracking.set_mode(cam_id, mode, target)))

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/resume", methods=["POST"])
    def api_resume(self, cam_id):
        self._require("TRACKING")
        self._cam(cam_id).resume_automatic()
        return flask.jsonify(ok=True)

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/recording", methods=["POST"])
    def api_recording(self, cam_id):
        self._require("RECORDINGS")
        self._cam(cam_id)
        enabled = bool(self._json().get("enabled"))
        return self._run(lambda: (self.media.set_recording(cam_id, enabled),
                                  flask.jsonify(ok=True, recording=enabled))[1])

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/snapshot", methods=["POST"])
    def api_snapshot(self, cam_id):
        self._require("RECORDINGS")
        self._cam(cam_id)

        def do():
            frame = self.media.snapshot(cam_id)
            if not frame:
                raise RuntimeError("No frame available from the camera")
            return flask.jsonify(ok=True, path=self.recordings.save_snapshot(cam_id, frame))

        return self._run(do)

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/microphone", methods=["POST"])
    def api_microphone(self, cam_id):
        self._require("CAMERAS")
        cam = self._cam(cam_id)
        enabled = bool(self._json().get("enabled"))
        return self._run(lambda: (cam.call("microphone", {"enabled": enabled}, "manual"),
                                  flask.jsonify(ok=True))[1])

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/outputs", methods=["GET"])
    def api_outputs(self, cam_id):
        self._require("VIEW")
        self._cam(cam_id)
        reveal = flask.request.args.get("reveal") == "1"
        if reveal:
            self._require("STREAMS")
        streaming = self._settings.get(["streaming"], merged=True, asdict=True)
        host = streaming.get("public_host") or flask.request.host.rsplit(":", 1)[0].strip("[]")
        base = flask.request.url_root.rstrip("/") + "/plugin/octoptz"
        auth = streaming.get("auth") or {}
        creds = {"user": auth.get("read_user", "viewer"), "password": auth.get("read_password", "")}
        outputs = build_outputs(cam_id, streaming, host, base, creds,
                                token=flask.request.args.get("token"), reveal=reveal)
        bind = streaming.get("bind_address") or "127.0.0.1"
        return flask.jsonify(outputs=outputs, guides=CLIENT_GUIDES,
                             local_only=bind in ("127.0.0.1", "::1"))

    @octoprint.plugin.BlueprintPlugin.route("/session_token", methods=["POST"])
    def api_session_token(self):
        self._require("VIEW")
        user = flask_login_current_user()
        name = user.get_id() if user else "user"
        secret = self._settings.get(["streaming", "auth", "session_secret"]) or ""
        return flask.jsonify(token=mint_session_token(secret, name, [], ttl=3600), ttl=3600)

    @octoprint.plugin.BlueprintPlugin.route("/tokens", methods=["GET", "POST"])
    def api_tokens(self):
        self._require("STREAMS")
        tokens = self._settings.get(["streaming", "auth", "tokens"]) or []
        if flask.request.method == "GET":
            return flask.jsonify(tokens=[{k: t[k] for k in ("id", "name", "cameras", "created")}
                                         for t in tokens])
        data = self._json()
        name = str(data.get("name") or "Stream token")[:48]
        cams = [c for c in data.get("cameras") or [] if c in self._camera_ids()]
        token, record = new_stream_token(name, cams)
        tokens.append(record)
        self._settings.set(["streaming", "auth", "tokens"], tokens)
        self._settings.save()
        self.access.update(self._settings.get(["streaming"], merged=True, asdict=True))
        return flask.jsonify(token=token, id=record["id"],
                             note="Copy this token now; OctoPTZ stores only its hash.")

    @octoprint.plugin.BlueprintPlugin.route("/tokens/<token_id>", methods=["DELETE"])
    def api_token_delete(self, token_id):
        self._require("STREAMS")
        tokens = [t for t in self._settings.get(["streaming", "auth", "tokens"]) or []
                  if t.get("id") != token_id]
        self._settings.set(["streaming", "auth", "tokens"], tokens)
        self._settings.save()
        self.access.update(self._settings.get(["streaming"], merged=True, asdict=True))
        return flask.jsonify(ok=True)

    @octoprint.plugin.BlueprintPlugin.route("/credentials/rotate", methods=["POST"])
    def api_rotate(self):
        self._require("STREAMS")
        which = self._json().get("which")
        if which not in ("read_password", "publish_password"):
            return _error("which must be read_password or publish_password")
        from .security import generate_secret

        self._settings.set(["streaming", "auth", which], generate_secret())
        self._settings.save()
        self._apply_settings()
        return flask.jsonify(ok=True)

    @octoprint.plugin.BlueprintPlugin.route("/drivers", methods=["GET"])
    def api_drivers(self):
        self._require("CAMERAS")
        return flask.jsonify(drivers=describe_drivers(), camera_template=CAMERA_TEMPLATE)

    @octoprint.plugin.BlueprintPlugin.route("/discover", methods=["GET"])
    def api_discover(self):
        self._require("CAMERAS")
        self._limit(self._api_limiter)
        from .camera.discovery import discover

        return flask.jsonify(discover(network=flask.request.args.get("network", "1") == "1"))

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/test", methods=["POST"])
    def api_test(self, cam_id):
        self._require("CAMERAS")
        self._limit(self._api_limiter)
        what = self._json().get("what")
        cam = self._cam(cam_id)

        def do():
            if what == "video":
                frame = self.media.snapshot(cam_id, timeout=10)
                stats = self.media.stats().get(cam_id)
                return flask.jsonify(ok=bool(frame), stream=stats,
                                     message="Video OK" if frame else "No video frame within 10 s")
            if what == "audio":
                stats = self.media.stats().get(cam_id) or {}
                tracks = [t for t in stats.get("tracks") or [] if t and t.upper() not in
                          ("H264", "H265", "VP8", "VP9", "AV1", "MJPEG")]
                return flask.jsonify(ok=bool(tracks), tracks=stats.get("tracks"),
                                     message=("Audio track: " + ", ".join(tracks)) if tracks
                                     else "No audio track in the stream")
            if what == "ptz":
                caps = cam.call("connect", {}, "event")
                result = {"capabilities": caps, "steps": []}
                if cam.capabilities.relative or cam.capabilities.continuous:
                    if cam.capabilities.relative:
                        cam.call("relative", {"pan": 0.03}, "manual")
                        time.sleep(1.0)
                        cam.call("relative", {"pan": -0.03}, "manual")
                    else:
                        cam.call("continuous", {"pan": 0.3, "deadman": 0.6}, "manual")
                        time.sleep(0.5)
                        cam.call("stop", {}, "manual")
                    result["steps"].append("Small pan right and back sent — did the camera move?")
                return flask.jsonify(ok=True, **result)
            raise ValueError("what must be video, audio or ptz")

        return self._run(do)

    @octoprint.plugin.BlueprintPlugin.route("/cameras/<cam_id>/calibrate", methods=["POST"])
    def api_calibrate(self, cam_id):
        self._require("CAMERAS")
        cam = self._cam(cam_id)
        data = self._json()
        step = data.get("step")
        cfg = self._camera_config(cam_id) or {}
        cal = cfg.get("calibration") or {}

        def do():
            if step == "save":
                allowed = {"invert_pan", "invert_tilt", "pan_min", "pan_max", "tilt_min",
                           "tilt_max", "zoom_max", "flip_h", "flip_v", "rotate90"}
                for k, v in (data.get("values") or {}).items():
                    if k in allowed:
                        cal[k] = v
            elif step in ("overview", "home", "bound_min", "bound_max"):
                pos = cam.call("position", {}, "manual") if cam.capabilities.position_feedback else None
                if step in ("overview", "home"):
                    if pos is None and not cam.capabilities.presets:
                        raise CapabilityError("position_feedback", cam_id)
                    if pos is None:
                        native = "250" if step == "overview" else "251"
                        cam.call("save_preset", {"name": step, "native_token": native}, "manual")
                        pos = {"native_preset": native}
                    cal[step] = pos
                else:
                    if pos is None:
                        raise CapabilityError("position_feedback", cam_id)
                    suffix = "min" if step == "bound_min" else "max"
                    cal[f"pan_{suffix}"], cal[f"tilt_{suffix}"] = pos["pan"], pos["tilt"]
            elif step == "area":
                tracking = cfg.get("tracking") or {}
                tracking["roi"] = data.get("roi")
                tracking["exclusions"] = data.get("exclusions") or []
                self._save_camera_field(cam_id, ["tracking"], tracking)
            elif step == "direction":
                return flask.jsonify(self._measure_direction(cam, cam_id, cfg))
            elif step == "printer_point":
                if not cam.capabilities.position_feedback:
                    raise CapabilityError("position_feedback", cam_id)
                pos = cam.call("position", {}, "manual")
                tel = self.telemetry.snapshot()
                p = tel["reported_position"] or tel["sent_position"]
                model = PrinterCameraModel.from_dict(cal.get("printer_model"))
                model.architecture = data.get("architecture") or model.architecture
                model.add_point(float(p["x"]), float(p["y"]), float(p["z"]), pos["pan"], pos["tilt"])
                try:
                    model.fit()
                except ValueError:
                    pass
                cal["printer_model"] = model.to_dict()
            elif step == "printer_reset":
                cal["printer_model"] = None
            else:
                raise ValueError("unknown calibration step")
            if step != "area":
                self._save_camera_field(cam_id, ["calibration"], cal)
            self._apply_settings()
            return flask.jsonify(ok=True, calibration=cal)

        return self._run(do)

    def _measure_direction(self, cam, cam_id, cfg):
        """Small test moves; phase-correlate frames to learn direction & gain.
        Runs the image maths in a short-lived worker-free subprocess call."""
        if not (cam.capabilities.relative or cam.capabilities.absolute):
            raise CapabilityError("relative", cam_id)
        step = 0.04
        results = {}
        for axis in ("pan", "tilt"):
            before = self.media.snapshot(cam_id, timeout=5)
            cam.call("relative", {axis: step, "speed": 0.5}, "manual")
            time.sleep(1.5)
            after = self.media.snapshot(cam_id, timeout=5)
            cam.call("relative", {axis: -step, "speed": 0.5}, "manual")
            if not before or not after:
                raise RuntimeError("No video frames for calibration")
            dx, dy, w, h = _shift_between(before, after)
            frac = (dx / (w / 2)) if axis == "pan" else (-dy / (h / 2))
            gain, inverted = gain_from_shift(step, frac)
            results[axis] = {"gain": round(gain, 4), "inverted": inverted, "shift_px": [dx, dy]}
            time.sleep(1.0)
        tracking = cfg.get("tracking") or {}
        tracking["pan_gain"] = results["pan"]["gain"]
        tracking["tilt_gain"] = results["tilt"]["gain"]
        self._save_camera_field(cam_id, ["tracking"], tracking)
        cal = (self._camera_config(cam_id) or {}).get("calibration") or {}
        cal["invert_pan"] = bool(cal.get("invert_pan")) != results["pan"]["inverted"]
        cal["invert_tilt"] = bool(cal.get("invert_tilt")) != results["tilt"]["inverted"]
        self._save_camera_field(cam_id, ["calibration"], cal)
        self._apply_settings()
        return {"ok": True, "result": results}

    @octoprint.plugin.BlueprintPlugin.route("/recordings", methods=["GET"])
    def api_recordings(self):
        self._require("RECORDINGS")
        return flask.jsonify(files=self.recordings.list(flask.request.args.get("camera")),
                             usage=self.recordings.usage())

    @octoprint.plugin.BlueprintPlugin.route("/recordings/file", methods=["GET", "DELETE"])
    def api_recording_file(self):
        self._require("RECORDINGS")
        rel = flask.request.args.get("path", "")
        if flask.request.method == "DELETE":
            return flask.jsonify(ok=self.recordings.delete(rel))
        full = self.recordings.resolve(rel)
        if not full:
            flask.abort(404)
        return flask.send_file(full, as_attachment=True, download_name=os.path.basename(full))

    @octoprint.plugin.BlueprintPlugin.route("/diagnostics", methods=["GET"])
    def api_diagnostics(self):
        self._require("ADMIN")
        return flask.jsonify(self._diagnostics())

    @octoprint.plugin.BlueprintPlugin.route("/diagnostics/report", methods=["GET"])
    def api_diagnostics_report(self):
        self._require("ADMIN")
        report = json.dumps(self._diagnostics(full=True), indent=2, default=str)
        report = redact(report, collect_secrets(self._all_settings()))
        resp = flask.make_response(report)
        resp.headers["Content-Type"] = "application/json"
        resp.headers["Content-Disposition"] = "attachment; filename=octoptz-diagnostics.json"
        return resp

    def _diagnostics(self, full=False):
        import sys

        try:
            import psutil

            mem = psutil.virtual_memory()
            system = {"cpu_count": psutil.cpu_count(), "cpu_percent": psutil.cpu_percent(None),
                      "memory_total": mem.total, "memory_available": mem.available}
        except ImportError:
            system = {}
        try:
            import cv2  # noqa: F401 — only checking availability

            opencv = cv2.__version__
        except ImportError:
            opencv = None
        from octoprint import __version__ as op_version

        data = {
            "plugin_version": __version__,
            "octoprint_version": op_version,
            "python": sys.version.split()[0],
            "os": platform.platform(),
            "architecture": platform.machine(),
            "system": system,
            "dependencies": dict(self.media.dependency_status() if self.media else {},
                                 opencv=opencv,
                                 opencv_install=f"{sys.executable} -m pip install "
                                                "opencv-python-headless numpy"),
            "cameras": [c.status() for c in self.cameras.all()],
            "streams": self.media.stats() if self.media else {},
            "workers": self.supervisor.status() if self.supervisor else [],
            "tracking": self.tracking.status() if self.tracking else {},
            "resources": self.tracking.resources.status() if self.tracking else {},
            "automation": self.automation.history if self.automation else [],
            "recent_errors": [redact(e) for e in self._recent_errors[-30:]],
        }
        if full:
            data["settings"] = mask_secrets(self._all_settings())
            log_path = os.path.join(self._settings.global_get_basefolder("logs"), "octoprint.log")
            try:
                with open(log_path, "rb") as f:
                    f.seek(max(0, os.path.getsize(log_path) - 200_000))
                    lines = f.read().decode("utf-8", "replace").splitlines()
                data["log"] = [redact(line) for line in lines if "octoptz" in line][-300:]
            except OSError:
                data["log"] = []
        return data

    @octoprint.plugin.BlueprintPlugin.route("/media/install", methods=["POST"])
    def api_media_install(self):
        self._require("ADMIN")
        self._limit(self._api_limiter)

        def do():
            path = self.media.install_mediamtx()
            self._apply_settings()
            return flask.jsonify(ok=True, path=path)

        return self._run(do)

    @octoprint.plugin.BlueprintPlugin.route("/media/restart", methods=["POST"])
    def api_media_restart(self):
        self._require("ADMIN")
        self.media.stop()
        settings = self._all_settings()
        threading.Thread(target=self._start_media, args=(settings, self._camera_configs(settings)),
                         daemon=True).start()
        return flask.jsonify(ok=True)

    @octoprint.plugin.BlueprintPlugin.route("/config/export", methods=["GET"])
    def api_export(self):
        self._require("ADMIN")
        with_secrets = flask.request.args.get("secrets") == "1"
        data = export_config(self._all_settings(), include_secrets=with_secrets)
        resp = flask.make_response(json.dumps(data, indent=2))
        resp.headers["Content-Type"] = "application/json"
        resp.headers["Content-Disposition"] = "attachment; filename=octoptz-config.json"
        return resp

    @octoprint.plugin.BlueprintPlugin.route("/config/import", methods=["POST"])
    def api_import(self):
        self._require("ADMIN")

        def do():
            merged = import_config(self._all_settings(), self._json())
            for key, value in merged.items():
                self._settings.set([key], value)
            self._settings.save()
            self._apply_settings()
            return flask.jsonify(ok=True, cameras=len(merged.get("cameras") or []))

        return self._run(do)

    @octoprint.plugin.BlueprintPlugin.route("/player/<cam_id>", methods=["GET"])
    def player(self, cam_id):
        token = flask.request.args.get("token")
        ok = (self.access and self.access.check_token(token, cam_id)) or _perm("VIEW").can()
        if not ok:
            flask.abort(403)
        self._cam(cam_id)
        cfg = self._camera_config(cam_id) or {}
        audio = cfg.get("audio") or {}
        path = cam_id
        if audio.get("enabled") and audio.get("codec", "aac") != "opus":
            path = f"{cam_id}-opus"
        if not token:
            secret = self._settings.get(["streaming", "auth", "session_secret"]) or ""
            token = mint_session_token(secret, "player", [cam_id], ttl=12 * 3600)
        ports = self._settings.get(["streaming", "ports"]) or {}
        https = (self._settings.get(["streaming", "protocols"]) or {}).get("https_media")
        return flask.render_template(
            "plugin_octoptz/octoptz_player.jinja2", cam_id=cam_id, path=path, token=token,
            webrtc_port=ports.get("webrtc", 8889), https=bool(https),
            muted=flask.request.args.get("muted", "0") == "1",
            mjpeg=f"{flask.request.script_root}/plugin/octoptz/stream/{cam_id}/mjpeg?token={token}")

    # ------------------------------------------------------------------ software update
    def get_update_information(self):
        return {"octoptz": {
            "displayName": "OctoPTZ",
            "displayVersion": self._plugin_version,
            "type": "github_release",
            "user": "maxhayim",
            "repo": "OctoPrint-OctoPTZ",
            "current": self._plugin_version,
            "pip": "https://github.com/maxhayim/OctoPrint-OctoPTZ/archive/{target_version}.zip",
        }}

    def stream_routes(self, server_routes, *args, **kwargs):
        from .api.stream_handlers import routes

        return routes(self)


def flask_login_current_user():
    try:
        import flask_login

        return flask_login.current_user
    except Exception:  # noqa: BLE001
        return None


def _shift_between(jpeg_a: bytes, jpeg_b: bytes):
    """Phase-correlation shift between two JPEG frames, computed in a short
    subprocess so OpenCV is never imported into OctoPrint itself."""
    import base64
    import subprocess
    import sys

    code = ("import sys,json,base64,cv2,numpy as np\n"
            "d=json.loads(sys.stdin.read())\n"
            "a=cv2.imdecode(np.frombuffer(base64.b64decode(d['a']),np.uint8),cv2.IMREAD_REDUCED_GRAYSCALE_2)\n"
            "b=cv2.imdecode(np.frombuffer(base64.b64decode(d['b']),np.uint8),cv2.IMREAD_REDUCED_GRAYSCALE_2)\n"
            "w=cv2.createHanningWindow(a.shape[::-1],cv2.CV_32F)\n"
            "(dx,dy),r=cv2.phaseCorrelate(np.float32(a),np.float32(b),w)\n"
            "print(json.dumps([dx,dy,a.shape[1],a.shape[0]]))\n")
    payload = json.dumps({"a": base64.b64encode(jpeg_a).decode(),
                          "b": base64.b64encode(jpeg_b).decode()})
    res = subprocess.run([sys.executable, "-c", code], input=payload, capture_output=True,
                         text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError("Calibration needs OpenCV (see Diagnostics for the install command)")
    return tuple(json.loads(res.stdout))


class _ErrorCollector(logging.Handler):
    def __init__(self, sink):
        super().__init__(logging.WARNING)
        self.sink = sink

    def emit(self, record):
        try:
            self.sink.append(f"{time.strftime('%H:%M:%S')} {record.levelname} {record.getMessage()}")
            del self.sink[:-100]
        except Exception:  # noqa: BLE001
            pass
