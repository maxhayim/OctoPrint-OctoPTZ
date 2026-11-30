/*
 * OctoPTZ — compact webcam view for OctoPrint's Control tab.
 * Shows the chosen OctoPTZ camera (MJPEG through OctoPrint, always
 * reachable) with a small hold-to-move pad.
 */
$(function () {
    "use strict";

    var BASE = OctoPrint.getBlueprintUrl("octoptz");

    function OctoPTZWebcamViewModel(parameters) {
        var self = this;
        self.loginState = parameters[0];
        self.access = parameters[1];
        self.cameras = ko.observableArray([]);
        self.selectedId = ko.observable(localStorage.getItem("octoptz.webcam") || "");
        self.src = ko.observable("");
        self.visible = false;
        self.timer = null;

        self.camera = ko.pureComputed(function () {
            var cams = self.cameras();
            for (var i = 0; i < cams.length; i++) if (cams[i].id === self.selectedId()) return cams[i];
            return cams[0] || null;
        });
        self.caps = ko.pureComputed(function () {
            return (self.camera() && self.camera().capabilities) || {};
        });
        self.canControl = ko.pureComputed(function () {
            self.loginState.currentUser();
            var p = self.access.permissions && self.access.permissions.PLUGIN_OCTOPTZ_CONTROL;
            return p ? self.loginState.hasPermission(p) : false;
        });

        self.load = function () {
            OctoPrint.get(BASE + "status").done(function (r) {
                self.cameras(r.cameras || []);
                if (!self.camera() && r.primary) self.selectedId(r.primary);
                self.show();
            });
        };
        self.show = function () {
            var c = self.camera();
            self.src(c && self.visible ? BASE + "stream/" + c.id + "/mjpeg?_=" + Date.now() : "");
        };
        self.selectedId.subscribe(function (id) {
            localStorage.setItem("octoptz.webcam", id);
            self.show();
        });

        self.hold = function (pan, tilt, zoom) {
            var c = self.camera();
            if (!c) return;
            var send = function () {
                OctoPrint.postJson(BASE + "cameras/" + c.id + "/ptz", {op: "continuous", pan: pan * 0.5, tilt: tilt * 0.5, zoom: (zoom || 0) * 0.5});
            };
            if (self.caps().continuous) {
                send();
                clearInterval(self.timer);
                self.timer = setInterval(send, 600);
            } else {
                OctoPrint.postJson(BASE + "cameras/" + c.id + "/ptz", {op: "relative", pan: pan * 0.05, tilt: tilt * 0.05, zoom: (zoom || 0) * 0.05});
            }
        };
        self.release = function () {
            if (!self.timer) return;
            clearInterval(self.timer);
            self.timer = null;
            var c = self.camera();
            if (c) OctoPrint.postJson(BASE + "cameras/" + c.id + "/ptz", {op: "stop"});
        };

        self.onAfterBinding = function () {
            var root = $("#octoptz_webcam_root");
            root.on("mousedown touchstart", "[data-ptz]", function (e) {
                e.preventDefault();
                var d = $(this).data();
                self.hold(d.pan || 0, d.tilt || 0, d.zoom || 0);
            });
            root.on("mouseup mouseleave touchend touchcancel", "[data-ptz]", self.release);
        };

        // Called by OctoPrint's Control tab
        self.onWebcamVisibilityChange = function (visible) {
            self.visible = visible;
            if (visible) self.load();
            else {
                self.release();
                self.src("");
            }
        };
        self.onWebcamRefresh = function () {
            self.show();
        };
    }

    OCTOPRINT_VIEWMODELS.push({
        construct: OctoPTZWebcamViewModel,
        dependencies: ["loginStateViewModel", "accessViewModel"],
        elements: ["#octoptz_webcam_root"]
    });
});
