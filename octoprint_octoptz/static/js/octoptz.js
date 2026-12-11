/*
 * OctoPTZ — main tab view model.
 * Follow. Control. Stream.
 */
$(function () {
    "use strict";

    var BASE = OctoPrint.getBlueprintUrl("octoptz");

    function api(method, path, data) {
        if (method === "GET") return OctoPrint.get(BASE + path);
        if (method === "DELETE") return OctoPrint.ajax("DELETE", BASE + path);
        return OctoPrint.postJson(BASE + path, data || {});
    }

    function errorText(xhr) {
        try {
            return JSON.parse(xhr.responseText).error || xhr.statusText;
        } catch (e) {
            return (xhr && xhr.statusText) || "Request failed";
        }
    }

    function notify(title, text, type) {
        new PNotify({title: title, text: text, type: type || "error", hide: true, delay: 4000});
    }

    function OctoPTZViewModel(parameters) {
        var self = this;
        self.loginState = parameters[0];
        self.access = parameters[1];
        self.settings = parameters[2];

        self.cameras = ko.observableArray([]);
        self.selectedId = ko.observable(localStorage.getItem("octoptz.camera") || "");
        self.status = ko.observable({});
        self.speed = ko.observable(0.5);
        self.playerMode = ko.observable("connecting");
        self.playerError = ko.observable("");
        self.muted = ko.observable(true);
        self.volume = ko.observable(80);
        self.outputs = ko.observableArray([]);
        self.guides = ko.observable({});
        self.reveal = ko.observable(false);
        self.localOnly = ko.observable(false);
        self.newPresetName = ko.observable("");
        self.selectingTarget = ko.observable(false);
        self.clickToCenter = ko.observable(false);
        self.showOverlay = ko.observable(true);
        self.recording = ko.observable(false);
        self.busy = ko.observable(false);
        self.tabActive = false;

        function can(key) {
            var perms = self.access && self.access.permissions;
            var p = perms && perms["PLUGIN_OCTOPTZ_" + key];
            return p ? self.loginState.hasPermission(p) : self.loginState.isAdmin();
        }
        self.canView = ko.pureComputed(function () {
            self.loginState.currentUser();
            return can("VIEW");
        });
        self.canControl = ko.pureComputed(function () {
            self.loginState.currentUser();
            return can("CONTROL");
        });
        self.canTrack = ko.pureComputed(function () {
            self.loginState.currentUser();
            return can("TRACKING");
        });
        self.canStreams = ko.pureComputed(function () {
            self.loginState.currentUser();
            return can("STREAMS");
        });
        self.canRecord = ko.pureComputed(function () {
            self.loginState.currentUser();
            return can("RECORDINGS");
        });

        self.camera = ko.pureComputed(function () {
            var id = self.selectedId();
            var cams = self.cameras();
            for (var i = 0; i < cams.length; i++) if (cams[i].id === id) return cams[i];
            return cams[0] || null;
        });
        self.caps = ko.pureComputed(function () {
            var c = self.camera();
            return (c && c.capabilities) || {};
        });
        self.tracking = ko.pureComputed(function () {
            var c = self.camera();
            return (c && c.tracking) || {mode: "off", state: "idle", confidence: 0};
        });
        self.stream = ko.pureComputed(function () {
            var c = self.camera();
            return (c && c.stream) || {};
        });
        self.trackingOn = ko.pureComputed(function () {
            var m = self.tracking().mode;
            return m && m !== "off" && m !== "manual";
        });
        self.trackingMode = ko.observable("follow_print");
        self.modes = [
            {id: "follow_print", name: "Follow Print"},
            {id: "follow_layer", name: "Follow Layer"},
            {id: "follow_printhead", name: "Follow Printhead"},
            {id: "custom", name: "Custom Target"},
            {id: "overview", name: "Overview"},
            {id: "manual", name: "Manual"}
        ];
        self.confidencePct = ko.pureComputed(function () {
            return Math.round((self.tracking().confidence || 0) * 100);
        });
        self.connectionClass = ko.pureComputed(function () {
            var c = self.camera();
            if (!c) return "octoptz-dot-off";
            var videoOk = self.stream().ready;
            return c.connected && videoOk ? "octoptz-dot-ok" : videoOk || c.connected ? "octoptz-dot-warn" : "octoptz-dot-bad";
        });
        self.positionText = ko.pureComputed(function () {
            var p = self.camera() && self.camera().position;
            if (!p) return "—";
            var f = function (v) {
                return v === null || v === undefined ? "—" : v.toFixed(2);
            };
            return "pan " + f(p.pan) + " · tilt " + f(p.tilt) + (p.zoom !== null ? " · zoom " + f(p.zoom) : "");
        });
        self.zoomLabel = ko.pureComputed(function () {
            var z = self.caps().zoom;
            return z === "optical" ? "Optical zoom" : z === "digital" ? "Camera digital zoom" : z === "unspecified" ? "Camera zoom" : "";
        });

        // ------------------------------------------------------------------ status
        self.refresh = function () {
            if (!self.canView()) return;
            api("GET", "status").done(function (data) {
                self.status(data);
                self.cameras(data.cameras || []);
                if (!self.selectedId() || !self.camera() || self.camera().id !== self.selectedId()) {
                    var pick = self.camera() ? self.camera().id : data.primary;
                    if (pick && pick !== self.selectedId()) self.selectedId(pick);
                }
                self.drawOverlay();
                // The tab can open before the first status arrives (page loaded on the OctoPTZ tab):
                // start the player once a camera is known.
                if (self.tabActive && !document.hidden && self.camera() && self.playerCam !== self.camera().id) {
                    self.startPlayer();
                    self.loadOutputs();
                }
            });
        };

        self.onDataUpdaterPluginMessage = function (plugin, msg) {
            if (plugin !== "octoptz" || !msg) return;
            if (msg.type === "tracking") {
                var cams = self.cameras();
                for (var i = 0; i < cams.length; i++) {
                    if (cams[i].id === msg.data.camera) {
                        cams[i].tracking = msg.data;
                        self.cameras.valueHasMutated();
                        break;
                    }
                }
                self.drawOverlay();
            } else if (msg.type === "error" && self.tabActive) {
                notify("OctoPTZ: " + msg.data.camera, msg.data.error);
            } else if (msg.type === "override" || msg.type === "connected") {
                self.refresh();
            }
        };

        // ------------------------------------------------------------------ player
        self.whep = null;
        self.token = null;
        self.tokenExpiry = 0;

        self.getToken = function () {
            if (self.token && Date.now() < self.tokenExpiry) return $.Deferred().resolve(self.token).promise();
            return api("POST", "session_token").then(function (r) {
                self.token = r.token;
                self.tokenExpiry = Date.now() + (r.ttl - 120) * 1000;
                return r.token;
            });
        };

        self.mjpegUrl = ko.pureComputed(function () {
            var c = self.camera();
            return c ? BASE + "stream/" + c.id + "/mjpeg" : "";
        });

        self.startPlayer = function () {
            var c = self.camera();
            var video = document.getElementById("octoptz_video");
            var img = document.getElementById("octoptz_mjpeg");
            if (!c || !video) return;
            self.stopPlayer();
            self.playerCam = c.id;
            var prefer = (self.settings.settings.plugins.octoptz.ui.player() || "auto");
            var protocols = self.status().protocols || {};
            var useMjpeg = function (reason) {
                if (reason) self.playerError(reason);
                self.playerMode("mjpeg");
                img.src = self.mjpegUrl() + "?_=" + Date.now();
            };
            if (prefer === "mjpeg" || protocols.webrtc === false) return useMjpeg("");
            // MediaMTX listens only on the OctoPrint host: a browser on another device can't reach WebRTC.
            var browserLocal = /^(localhost|127\.0\.0\.1|\[::1\])$/.test(window.location.hostname);
            if (self.status().local_only && !browserLocal) return useMjpeg("");
            var audio = c.audio || {};
            var path = audio.enabled && audio.codec !== "opus" ? c.id + "-opus" : c.id;
            var proto = protocols.https_media ? "https:" : "http:";
            var url = proto + "//" + window.location.hostname + ":" + (self.status().webrtc_port || 8889) + "/" + path + "/whep";
            self.playerMode("connecting");
            self.whep = new OctoPTZWhep(video, {
                onstate: function (s) {
                    if (s === "connected") self.playerMode("webrtc");
                }
            });
            self.getToken()
                .then(function (token) {
                    return self.whep.start(url, token);
                })
                .then(
                    function () {
                        self.playerError("");
                        video.muted = self.muted();
                        video.volume = self.volume() / 100;
                        setTimeout(function () {
                            if (self.playerMode() !== "webrtc") useMjpeg("WebRTC did not connect; showing MJPEG");
                        }, 6000);
                    },
                    function (err) {
                        useMjpeg("WebRTC unavailable (" + ((err && err.message) || "no answer") + "); showing MJPEG");
                    }
                );
        };

        self.stopPlayer = function () {
            if (self.whep) self.whep.stop();
            self.whep = null;
            self.playerCam = null;
            var img = document.getElementById("octoptz_mjpeg");
            if (img) img.src = "";
        };

        self.selectedId.subscribe(function (id) {
            localStorage.setItem("octoptz.camera", id);
            if (self.tabActive) {
                self.startPlayer();
                self.loadOutputs();
            }
        });

        self.toggleMute = function () {
            self.muted(!self.muted());
        };
        self.muted.subscribe(function (m) {
            var v = document.getElementById("octoptz_video");
            if (v) v.muted = m; // browser playback only — outputs are unaffected
        });
        self.volume.subscribe(function (val) {
            var v = document.getElementById("octoptz_video");
            if (v) v.volume = val / 100;
        });

        self.fullscreen = function () {
            var el = document.getElementById("octoptz_player");
            if (!el) return;
            if (document.fullscreenElement) document.exitFullscreen();
            else if (el.requestFullscreen) el.requestFullscreen();
        };

        // ------------------------------------------------------------------ PTZ
        self.holdTimer = null;

        self.move = function (pan, tilt, zoom) {
            var c = self.camera();
            if (!c || !self.canControl()) return;
            var caps = self.caps();
            var s = parseFloat(self.speed());
            if (caps.continuous) {
                var send = function () {
                    api("POST", "cameras/" + c.id + "/ptz", {op: "continuous", pan: pan * s, tilt: tilt * s, zoom: (zoom || 0) * s}).fail(function (xhr) {
                        self.endMove();
                        notify("Camera move failed", errorText(xhr));
                    });
                };
                send();
                clearInterval(self.holdTimer);
                self.holdTimer = setInterval(send, 600); // heartbeat for the dead-man timer
            } else if (caps.relative || (caps.absolute && caps.position_feedback)) {
                api("POST", "cameras/" + c.id + "/ptz", {op: "relative", pan: pan * s * 0.1, tilt: tilt * s * 0.1, zoom: (zoom || 0) * s * 0.1, speed: s}).fail(function (xhr) {
                    notify("Camera move failed", errorText(xhr));
                });
            }
        };

        self.endMove = function () {
            if (self.holdTimer) {
                clearInterval(self.holdTimer);
                self.holdTimer = null;
                var c = self.camera();
                if (c && self.caps().continuous) api("POST", "cameras/" + c.id + "/ptz", {op: "stop"});
            }
        };

        self.stop = function () {
            clearInterval(self.holdTimer);
            self.holdTimer = null;
            var c = self.camera();
            if (c) api("POST", "cameras/" + c.id + "/ptz", {op: "stop"});
        };

        self.ptzOp = function (op) {
            var c = self.camera();
            if (!c) return;
            api("POST", "cameras/" + c.id + "/ptz", {op: op}).fail(function (xhr) {
                notify("OctoPTZ", errorText(xhr));
            });
        };

        // Bind hold-to-move on elements with data-pan/data-tilt/data-zoom.
        self.bindPad = function (root) {
            $(root).on("mousedown touchstart", "[data-ptz]", function (e) {
                e.preventDefault();
                var d = $(this).data();
                self.move(d.pan || 0, d.tilt || 0, d.zoom || 0);
            });
            $(root).on("mouseup mouseleave touchend touchcancel", "[data-ptz]", function () {
                self.endMove();
            });
        };

        // ------------------------------------------------------------------ keyboard
        // Arrows and WASD (keyCodes, so layout-independent positions).
        var keyMap = {37: [-1, 0], 39: [1, 0], 38: [0, 1], 40: [0, -1],
                      65: [-1, 0], 68: [1, 0], 87: [0, 1], 83: [0, -1]};
        var keysDown = {};
        $(document).on("keydown.octoptz", function (e) {
            if (!self.tabActive || !self.settings.settings.plugins.octoptz.ui.keyboard()) return;
            if ($(e.target).is("input, textarea, select")) return;
            if (e.ctrlKey || e.metaKey || e.altKey) return;
            if (keyMap[e.which] && !keysDown[e.which]) {
                keysDown[e.which] = true;
                self.move(keyMap[e.which][0], keyMap[e.which][1], 0);
                e.preventDefault();
            } else if ((e.key === "+" || e.key === "=") && !keysDown.z) {
                keysDown.z = true;
                self.move(0, 0, 1);
            } else if (e.key === "-" && !keysDown.z) {
                keysDown.z = true;
                self.move(0, 0, -1);
            } else if (e.key === " ") {
                self.stop();
                e.preventDefault();
            } else if (e.key === "h") {
                self.ptzOp("home");
            } else if (e.key === "o") {
                self.ptzOp("overview");
            } else if (e.key === "t") {
                self.toggleTracking();
            } else if (/^[1-9]$/.test(e.key)) {
                var preset = self.presets()[parseInt(e.key, 10) - 1];
                if (preset) self.gotoPreset(preset);
            }
        });
        $(document).on("keyup.octoptz", function (e) {
            if (keyMap[e.which] || e.key === "+" || e.key === "=" || e.key === "-") {
                delete keysDown[e.which];
                delete keysDown.z;
                self.endMove();
            }
        });

        // ------------------------------------------------------------------ tracking
        self.setMode = function (mode, target) {
            var c = self.camera();
            if (!c) return;
            var body = {mode: mode};
            if (target) body.target = target;
            self.busy(true);
            api("POST", "cameras/" + c.id + "/tracking", body)
                .done(function () {
                    self.refresh();
                })
                .fail(function (xhr) {
                    notify("Tracking", errorText(xhr));
                })
                .always(function () {
                    self.busy(false);
                });
        };
        self.toggleTracking = function () {
            if (self.trackingOn()) self.setMode("off");
            else if (self.trackingMode() === "custom") self.selectingTarget(true);
            else self.setMode(self.trackingMode());
        };
        self.applyMode = function () {
            if (self.trackingMode() === "custom") self.selectingTarget(true);
            else self.setMode(self.trackingMode());
        };
        self.resume = function () {
            var c = self.camera();
            if (c) api("POST", "cameras/" + c.id + "/resume").done(self.refresh);
        };

        // overlay: detection box, target selection, click-to-center
        self.dragStart = null;
        self.drawOverlay = function (sel) {
            var canvas = document.getElementById("octoptz_overlay");
            if (!canvas) return;
            var rect = canvas.getBoundingClientRect();
            canvas.width = rect.width;
            canvas.height = rect.height;
            var ctx = canvas.getContext("2d");
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            var det = self.tracking().detection;
            if (self.showOverlay() && det && det.box && self.trackingOn()) {
                var b = det.box;
                ctx.strokeStyle = (det.confidence || 0) >= 0.45 ? "#3c3" : "#e93";
                ctx.lineWidth = 2;
                ctx.strokeRect(b[0] * canvas.width, b[1] * canvas.height, b[2] * canvas.width, b[3] * canvas.height);
            }
            if (sel) {
                ctx.strokeStyle = "#39f";
                ctx.setLineDash([6, 4]);
                ctx.strokeRect(sel.x, sel.y, sel.w, sel.h);
            }
        };
        self.bindOverlay = function () {
            var canvas = document.getElementById("octoptz_overlay");
            if (!canvas) return;
            var pos = function (e) {
                var r = canvas.getBoundingClientRect();
                var t = e.touches ? e.touches[0] : e;
                return {x: t.clientX - r.left, y: t.clientY - r.top, w: r.width, h: r.height};
            };
            $(canvas).on("mousedown touchstart", function (e) {
                if (self.selectingTarget()) {
                    self.dragStart = pos(e);
                    e.preventDefault();
                }
            });
            $(canvas).on("mousemove touchmove", function (e) {
                if (!self.dragStart) return;
                var p = pos(e);
                self.drawOverlay({x: Math.min(p.x, self.dragStart.x), y: Math.min(p.y, self.dragStart.y), w: Math.abs(p.x - self.dragStart.x), h: Math.abs(p.y - self.dragStart.y)});
            });
            $(canvas).on("mouseup touchend", function (e) {
                if (self.dragStart) {
                    var p = e.changedTouches ? {x: e.changedTouches[0].clientX - canvas.getBoundingClientRect().left, y: e.changedTouches[0].clientY - canvas.getBoundingClientRect().top} : pos(e);
                    var s = self.dragStart;
                    self.dragStart = null;
                    self.selectingTarget(false);
                    var w = canvas.getBoundingClientRect().width,
                        h = canvas.getBoundingClientRect().height;
                    var box = [Math.min(p.x, s.x) / w, Math.min(p.y, s.y) / h, Math.abs(p.x - s.x) / w, Math.abs(p.y - s.y) / h];
                    if (box[2] > 0.02 && box[3] > 0.02) self.setMode("custom", box);
                    self.drawOverlay();
                    return;
                }
                if (self.clickToCenter() && self.canControl()) {
                    var q = pos(e);
                    var c = self.camera();
                    api("POST", "cameras/" + c.id + "/click", {x: q.x / q.w, y: q.y / q.h}).fail(function (xhr) {
                        notify("Click to center", errorText(xhr));
                    });
                }
            });
        };

        // ------------------------------------------------------------------ presets
        self.presets = ko.pureComputed(function () {
            var c = self.camera();
            return (c && c.presets) || [];
        });
        self.presetsSupported = ko.pureComputed(function () {
            var caps = self.caps();
            return caps.presets || caps.software_presets;
        });
        self.presetAction = function (action, name, extra) {
            var c = self.camera();
            if (!c) return;
            api("POST", "cameras/" + c.id + "/presets", $.extend({action: action, name: name}, extra || {}))
                .done(function () {
                    self.refresh();
                })
                .fail(function (xhr) {
                    notify("Preset", errorText(xhr));
                });
        };
        self.savePreset = function () {
            var name = (self.newPresetName() || "").trim();
            if (!name) return;
            self.presetAction("save", name);
            self.newPresetName("");
        };
        self.gotoPreset = function (p) {
            self.presetAction("goto", p.name);
        };
        self.deletePreset = function (p) {
            self.presetAction("delete", p.name);
        };

        // ------------------------------------------------------------------ capture
        self.snapshot = function () {
            var c = self.camera();
            if (!c) return;
            api("POST", "cameras/" + c.id + "/snapshot")
                .done(function (r) {
                    notify("Snapshot saved", r.path, "success");
                })
                .fail(function (xhr) {
                    notify("Snapshot", errorText(xhr));
                });
        };
        self.toggleRecording = function () {
            var c = self.camera();
            if (!c) return;
            var want = !self.recording();
            api("POST", "cameras/" + c.id + "/recording", {enabled: want})
                .done(function () {
                    self.recording(want);
                })
                .fail(function (xhr) {
                    notify("Recording", errorText(xhr));
                });
        };

        // ------------------------------------------------------------------ outputs
        self.loadOutputs = function () {
            var c = self.camera();
            if (!c) return;
            api("GET", "cameras/" + c.id + "/outputs" + (self.reveal() && self.canStreams() ? "?reveal=1" : "")).done(function (r) {
                self.outputs(r.outputs || []);
                self.guides(r.guides || {});
                self.localOnly(!!r.local_only);
            });
        };
        self.reveal.subscribe(self.loadOutputs);
        self.copy = function (o) {
            var text = o.url;
            if (navigator.clipboard && window.isSecureContext) {
                navigator.clipboard.writeText(text);
            } else {
                var ta = $("<textarea>").val(text).appendTo("body").select();
                document.execCommand("copy");
                ta.remove();
            }
            notify("Copied", o.label, "success");
        };
        self.guideList = ko.pureComputed(function () {
            var g = self.guides();
            return Object.keys(g).map(function (k) {
                return g[k];
            });
        });

        // ------------------------------------------------------------------ lifecycle
        self.onStartup = function () {
            setInterval(function () {
                if (self.tabActive) self.refresh();
            }, 3000);
        };
        self.onAfterBinding = function () {
            self.muted(self.settings.settings.plugins.octoptz.audio.playback_muted_default() !== false);
            self.bindPad("#tab_plugin_octoptz");
            self.bindOverlay();
            self.showOverlay(self.settings.settings.plugins.octoptz.ui.show_overlay());
            self.refresh();
        };
        self.onTabChange = function (current) {
            var active = current === "#tab_plugin_octoptz";
            if (active && !self.tabActive) {
                self.tabActive = true;
                self.refresh();
                setTimeout(function () {
                    self.startPlayer();
                    self.loadOutputs();
                }, 300);
            } else if (!active && self.tabActive) {
                self.tabActive = false;
                self.endMove();
                self.stopPlayer();
            }
        };
        self.onBrowserTabVisibilityChange = function (visible) {
            if (!self.tabActive) return;
            if (visible) self.startPlayer();
            else self.stopPlayer();
        };
        self.onUserLoggedIn = self.onUserLoggedOut = function () {
            self.token = null;
            self.refresh();
        };
    }

    OCTOPRINT_VIEWMODELS.push({
        construct: OctoPTZViewModel,
        dependencies: ["loginStateViewModel", "accessViewModel", "settingsViewModel"],
        elements: ["#tab_plugin_octoptz"]
    });
});
