/*
 * OctoPTZ — settings view model (Settings → OctoPTZ).
 */
$(function () {
    "use strict";

    var BASE = OctoPrint.getBlueprintUrl("octoptz");
    var MASK = "__octoptz_secret__";

    function clone(o) {
        return JSON.parse(JSON.stringify(o === undefined ? null : o));
    }
    function errorText(xhr) {
        try {
            return JSON.parse(xhr.responseText).error || xhr.statusText;
        } catch (e) {
            return (xhr && xhr.statusText) || "Request failed";
        }
    }
    function notify(title, text, type) {
        new PNotify({title: title, text: text, type: type || "error", hide: true});
    }

    var VIDEO_TYPES = [
        {id: "rtsp", name: "RTSP / RTSPS (pull)"},
        {id: "rtmp", name: "RTMP / RTMPS (pull)"},
        {id: "srt", name: "SRT (pull)"},
        {id: "hls", name: "HLS / LL-HLS (pull)"},
        {id: "webrtc", name: "WebRTC WHEP (pull)"},
        {id: "mjpeg", name: "MJPEG over HTTP"},
        {id: "http", name: "HTTP/HTTPS video"},
        {id: "jpeg", name: "JPEG snapshot polling"},
        {id: "usb", name: "USB / UVC camera"},
        {id: "push", name: "Camera pushes to OctoPTZ (RTSP/RTMP/SRT/WHIP)"}
    ];
    var CAPABILITY_KEYS = ["pan", "tilt", "absolute", "relative", "continuous", "speed_control", "position_feedback", "presets", "audio"];

    function OctoPTZSettingsViewModel(parameters) {
        var self = this;
        self.settingsVM = parameters[0];
        self.loginState = parameters[1];

        self.s = null; // settings.plugins.octoptz (ko-mapped)
        self.section = ko.observable("general");
        self.sections = [
            ["general", "General"], ["cameras", "Cameras"], ["drivers", "PTZ Drivers"],
            ["tracking", "Automatic Tracking"], ["calibration", "Calibration"],
            ["inputs", "Streaming Inputs"], ["outputs", "Streaming Outputs"], ["audio", "Audio"],
            ["presets", "Camera Presets"], ["events", "Print Events"], ["recording", "Recording"],
            ["timelapse", "Timelapse"], ["performance", "Performance"], ["security", "Security"],
            ["diagnostics", "Diagnostics"], ["advanced", "Advanced"]
        ].map(function (s) {
            return {id: s[0], name: s[1]};
        });
        self.videoTypes = VIDEO_TYPES;
        self.capabilityKeys = CAPABILITY_KEYS;

        self.cameras = ko.observableArray([]);
        self.drivers = ko.observableArray([]);
        self.driverMap = {};
        self.template = {};
        self.editing = ko.observable(null);
        self.editIndex = -1;
        self.controlFields = ko.observableArray([]);
        self.declared = {};
        CAPABILITY_KEYS.forEach(function (k) {
            self.declared[k] = ko.observable(true);
        });
        self.declaredZoom = ko.observable("unspecified");
        self.templatesJson = ko.observable("{}");
        self.editError = ko.observable("");
        self.discovered = ko.observable(null);
        self.discovering = ko.observable(false);
        self.events = ko.observableArray([]);
        self.diagnostics = ko.observable(null);
        self.tokens = ko.observableArray([]);
        self.newToken = ko.observable("");
        self.newTokenName = ko.observable("");
        self.advancedJson = ko.observable("");
        self.importText = ko.observable("");
        self.calCamera = ko.observable("");
        self.calResult = ko.observable("");
        self.printerArch = ko.observable("cartesian");
        self.wizardSteps = [];

        self.actionTypes = [
            {id: "start_tracking", name: "Start tracking"}, {id: "stop_tracking", name: "Stop tracking"},
            {id: "set_mode", name: "Change tracking mode"}, {id: "goto_preset", name: "Recall preset"},
            {id: "overview", name: "Go to overview"}, {id: "start_recording", name: "Start recording"},
            {id: "stop_recording", name: "Stop recording"}, {id: "snapshot", name: "Capture snapshot"},
            {id: "enable_output", name: "Enable publish target"}, {id: "disable_output", name: "Disable publish target"}
        ];
        self.eventNames = ["Connected", "Disconnected", "PrintStarted", "PrintPaused", "PrintResumed", "PrintDone", "PrintFailed", "PrintCancelled", "Error"];
        self.modes = ["follow_print", "follow_layer", "follow_printhead", "overview", "manual"];

        // --------------------------------------------------------------- load/save
        self.onBeforeBinding = function () {
            self.s = self.settingsVM.settings.plugins.octoptz;
        };

        self.onSettingsShown = function () {
            self.cameras(clone(ko.mapping.toJS(self.s.cameras)) || []);
            var ev = ko.mapping.toJS(self.s.events) || {};
            self.events(
                self.eventNames.map(function (name) {
                    return {
                        name: name,
                        actions: ko.observableArray(
                            (ev[name] || []).map(function (a) {
                                return self.actionModel(a);
                            })
                        )
                    };
                })
            );
            self.editing(null);
            self.newToken("");
            if (self.cameras().length && !self.calCamera()) self.calCamera(self.cameras()[0].id);
            self.loadDrivers();
            self.loadTokens();
            self.advancedJson(JSON.stringify(ko.mapping.toJS(self.s), null, 2));
        };

        self.loadDrivers = function () {
            if (!self.loginState.isAdmin()) return;
            OctoPrint.get(BASE + "drivers").done(function (r) {
                self.drivers(r.drivers);
                self.driverMap = {};
                r.drivers.forEach(function (d) {
                    self.driverMap[d.key] = d;
                });
                self.template = r.camera_template;
            });
        };

        // The first-run wizard shares this view model.
        self.onWizardDetails = function () {
            self.cameras(clone(ko.mapping.toJS(self.s.cameras)) || []);
            self.loadDrivers();
        };

        self.onSettingsBeforeSave = function () {
            if (!self.s) return;
            self.s.cameras(self.cameras());
            var ev = {};
            self.events().forEach(function (e) {
                ev[e.name] = e.actions().map(function (a) {
                    return ko.mapping.toJS(a);
                });
            });
            Object.keys(ev).forEach(function (k) {
                if (self.s.events[k]) self.s.events[k](ev[k]);
            });
        };

        // --------------------------------------------------------------- cameras
        self.addCamera = function (preset) {
            var cam = clone(self.template);
            cam.name = (preset && preset.name) || "Printer camera";
            if (preset && preset.device) {
                cam.video.type = "usb";
                cam.video.device = preset.device;
                cam.control.driver = "uvc";
                cam.control.device = preset.device;
            } else if (preset && preset.host) {
                cam.control.driver = "onvif";
                cam.control.host = preset.host;
                cam.video.type = "rtsp";
                cam.video.url = "rtsp://" + preset.host + ":554/";
            }
            self.startEdit(cam, -1);
        };

        self.editCamera = function (cam) {
            self.startEdit(clone(cam), self.cameras.indexOf(cam));
        };

        self.startEdit = function (cam, index) {
            self.editIndex = index;
            self.editError("");
            self.editing(ko.mapping.fromJS(cam));
            self.buildControlFields(cam.control);
            var dc = (cam.control && cam.control.declared_capabilities) || {};
            CAPABILITY_KEYS.forEach(function (k) {
                self.declared[k](dc[k] !== undefined ? !!dc[k] : true);
            });
            self.declaredZoom(dc.zoom || "unspecified");
            self.templatesJson(JSON.stringify((cam.control && cam.control.templates) || {}, null, 2));
        };

        self.editDriver = ko.pureComputed(function () {
            var e = self.editing();
            return e && e.control && e.control.driver ? self.driverMap[e.control.driver()] : null;
        });

        self.buildControlFields = function (control) {
            var drv = self.driverMap[control.driver] || {schema: {}};
            var fields = [];
            Object.keys(drv.schema || {}).forEach(function (key) {
                var spec = drv.schema[key];
                if (spec.type === "templates") return;
                var val = control[key];
                if (val === undefined || val === null) val = spec["default"] !== undefined ? spec["default"] : "";
                fields.push({key: key, label: spec.label || key, type: spec.type || "string", options: spec.options || [], secret: !!spec.secret, value: ko.observable(val)});
            });
            self.controlFields(fields);
        };

        self.driverChanged = function () {
            var e = self.editing();
            if (!e) return;
            self.buildControlFields({driver: e.control.driver()});
            self.templatesJson("{}");
        };

        self.saveCamera = function () {
            var cam = ko.mapping.toJS(self.editing());
            var control = {driver: cam.control.driver};
            self.controlFields().forEach(function (f) {
                var v = f.value();
                if (f.type === "number" && v !== "") v = parseFloat(v);
                control[f.key] = v;
            });
            if (self.editDriver() && self.editDriver().needs_declared_capabilities) {
                var dc = {};
                CAPABILITY_KEYS.forEach(function (k) {
                    dc[k] = self.declared[k]();
                });
                dc.zoom = self.declaredZoom();
                control.declared_capabilities = dc;
                try {
                    control.templates = JSON.parse(self.templatesJson() || "{}");
                } catch (e) {
                    self.editError("Request templates are not valid JSON");
                    return;
                }
            } else if (cam.control.declared_capabilities) {
                control.declared_capabilities = {zoom: self.declaredZoom()};
            }
            cam.control = control;
            if (!cam.name) {
                self.editError("Name is required");
                return;
            }
            if (self.editIndex >= 0) self.cameras.splice(self.editIndex, 1, cam);
            else self.cameras.push(cam);
            self.editing(null);
        };

        self.cancelEdit = function () {
            self.editing(null);
        };
        self.removeCamera = function (cam) {
            self.cameras.remove(cam);
        };
        self.setPrimary = function (cam) {
            self.s.primary_camera(cam.id);
        };

        self.discover = function () {
            self.discovering(true);
            OctoPrint.get(BASE + "discover")
                .done(function (r) {
                    self.discovered(r);
                })
                .fail(function (xhr) {
                    notify("Discovery", errorText(xhr));
                })
                .always(function () {
                    self.discovering(false);
                });
        };

        self.testCamera = function (cam, what) {
            OctoPrint.postJson(BASE + "cameras/" + cam.id + "/test", {what: what})
                .done(function (r) {
                    notify("Test " + what, r.message || (r.steps || []).join(" ") || "OK", r.ok ? "success" : "notice");
                })
                .fail(function (xhr) {
                    notify("Test " + what + " failed", errorText(xhr) + " (save settings first for new cameras)");
                });
        };

        // --------------------------------------------------------------- forwards (publish targets)
        self.addForward = function () {
            var e = self.editing();
            e.outputs.forward.push(ko.mapping.fromJS({name: "YouTube", url: "rtmp://a.rtmp.youtube.com/live2", stream_key: "", enabled: false, audio: true}));
        };
        self.removeForward = function (f) {
            self.editing().outputs.forward.remove(f);
        };

        // --------------------------------------------------------------- events
        self.actionModel = function (a) {
            a = a || {};
            return {
                action: ko.observable(a.action || "start_tracking"),
                mode: ko.observable(a.mode || "follow_print"),
                preset: ko.observable(a.preset || ""),
                target: ko.observable(a.target || ""),
                camera: ko.observable(a.camera || "")
            };
        };
        self.addAction = function (ev) {
            ev.actions.push(self.actionModel());
        };
        self.removeAction = function (ev, a) {
            ev.actions.remove(a);
        };
        self.cameraChoices = ko.pureComputed(function () {
            return [{id: "", name: "Primary camera"}, {id: "*", name: "All cameras"}].concat(
                self.cameras().map(function (c) {
                    return {id: c.id, name: c.name};
                })
            );
        });

        // --------------------------------------------------------------- calibration
        self.calibrate = function (step, extra) {
            var id = self.calCamera();
            if (!id) return;
            self.calResult("Working…");
            OctoPrint.postJson(BASE + "cameras/" + id + "/calibrate", $.extend({step: step}, extra || {}))
                .done(function (r) {
                    self.calResult(JSON.stringify(r.result || r.calibration || r, null, 1));
                })
                .fail(function (xhr) {
                    self.calResult("");
                    notify("Calibration", errorText(xhr));
                });
        };
        self.calPrinterPoint = function () {
            self.calibrate("printer_point", {architecture: self.printerArch()});
        };

        // --------------------------------------------------------------- security
        self.loadTokens = function () {
            OctoPrint.get(BASE + "tokens").done(function (r) {
                self.tokens(r.tokens);
            });
        };
        self.createToken = function () {
            OctoPrint.postJson(BASE + "tokens", {name: self.newTokenName() || "Stream token"}).done(function (r) {
                self.newToken(r.token);
                self.newTokenName("");
                self.loadTokens();
            });
        };
        self.deleteToken = function (t) {
            OctoPrint.ajax("DELETE", BASE + "tokens/" + t.id).done(self.loadTokens);
        };
        self.rotate = function (which) {
            OctoPrint.postJson(BASE + "credentials/rotate", {which: which}).done(function () {
                notify("Credentials", "New password generated. Update your stream clients.", "success");
            });
        };

        // --------------------------------------------------------------- diagnostics & advanced
        self.loadDiagnostics = function () {
            OctoPrint.get(BASE + "diagnostics")
                .done(function (r) {
                    self.diagnostics(r);
                })
                .fail(function (xhr) {
                    notify("Diagnostics", errorText(xhr));
                });
        };
        self.diagnosticsJson = ko.pureComputed(function () {
            return self.diagnostics() ? JSON.stringify(self.diagnostics(), null, 2) : "";
        });
        self.installMediaMTX = function () {
            notify("MediaMTX", "Downloading and verifying the official release…", "info");
            OctoPrint.postJson(BASE + "media/install", {})
                .done(function (r) {
                    notify("MediaMTX installed", r.path, "success");
                    self.loadDiagnostics();
                })
                .fail(function (xhr) {
                    notify("MediaMTX install failed", errorText(xhr));
                });
        };
        self.restartMedia = function () {
            OctoPrint.postJson(BASE + "media/restart", {}).done(function () {
                notify("Media engine", "Restarting", "success");
            });
        };
        self.exportUrl = BASE + "config/export";
        self.reportUrl = BASE + "diagnostics/report";
        self.importConfig = function () {
            var data;
            try {
                data = JSON.parse(self.importText());
            } catch (e) {
                notify("Import", "Not valid JSON");
                return;
            }
            OctoPrint.postJson(BASE + "config/import", data)
                .done(function (r) {
                    notify("Import", "Imported " + r.cameras + " camera(s). Reopen settings to see them.", "success");
                })
                .fail(function (xhr) {
                    notify("Import failed", errorText(xhr));
                });
        };

        self.isMask = function (v) {
            return v === MASK;
        };
    }

    OCTOPRINT_VIEWMODELS.push({
        construct: OctoPTZSettingsViewModel,
        dependencies: ["settingsViewModel", "loginStateViewModel"],
        elements: ["#settings_plugin_octoptz", "#wizard_plugin_octoptz"]
    });
});
