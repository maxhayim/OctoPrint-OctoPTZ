/*
 * OctoPTZ — minimal WHEP (WebRTC-HTTP Egress Protocol) client.
 * Used by the OctoPTZ tab, the Control-tab webcam view and the clean
 * player page. Falls back to MJPEG when WebRTC is not reachable
 * (e.g. OctoPrint served over HTTPS while MediaMTX is plain HTTP).
 */
(function (global) {
    "use strict";

    function waitForIce(pc, timeoutMs) {
        return new Promise(function (resolve) {
            if (pc.iceGatheringState === "complete") return resolve();
            var done = false;
            var finish = function () {
                if (!done) {
                    done = true;
                    resolve();
                }
            };
            pc.addEventListener("icegatheringstatechange", function () {
                if (pc.iceGatheringState === "complete") finish();
            });
            setTimeout(finish, timeoutMs || 2000);
        });
    }

    function WhepPlayer(video, opts) {
        this.video = video;
        this.opts = opts || {};
        this.pc = null;
        this.resource = null;
        this.closed = false;
        this.onstate = this.opts.onstate || function () {};
    }

    WhepPlayer.prototype.start = function (url, token) {
        var self = this;
        self.stop();
        self.closed = false;
        if (!global.RTCPeerConnection) {
            return Promise.reject(new Error("WebRTC not supported by this browser"));
        }
        if (global.location.protocol === "https:" && url.indexOf("http:") === 0) {
            return Promise.reject(new Error("Mixed content: enable HTTPS for media in OctoPTZ settings"));
        }
        var pc = new RTCPeerConnection({iceServers: self.opts.iceServers || []});
        self.pc = pc;
        pc.addTransceiver("video", {direction: "recvonly"});
        pc.addTransceiver("audio", {direction: "recvonly"});
        var stream = new MediaStream();
        pc.ontrack = function (ev) {
            stream.addTrack(ev.track);
            self.video.srcObject = stream;
        };
        pc.onconnectionstatechange = function () {
            self.onstate(pc.connectionState);
            if ((pc.connectionState === "failed" || pc.connectionState === "disconnected") && !self.closed) {
                setTimeout(function () {
                    if (!self.closed) self.start(url, token).catch(function () {});
                }, 3000);
            }
        };
        return pc
            .createOffer()
            .then(function (offer) {
                return pc.setLocalDescription(offer);
            })
            .then(function () {
                return waitForIce(pc, 2000);
            })
            .then(function () {
                var headers = {"Content-Type": "application/sdp"};
                if (token) headers["Authorization"] = "Bearer " + token;
                return fetch(url, {method: "POST", headers: headers, body: pc.localDescription.sdp});
            })
            .then(function (resp) {
                if (resp.status !== 201 && resp.status !== 200) {
                    throw new Error("WHEP request failed (HTTP " + resp.status + ")");
                }
                self.resource = resp.headers.get("Location");
                return resp.text();
            })
            .then(function (answer) {
                return pc.setRemoteDescription({type: "answer", sdp: answer});
            });
    };

    WhepPlayer.prototype.stop = function () {
        this.closed = true;
        if (this.pc) {
            try {
                this.pc.close();
            } catch (e) {}
            this.pc = null;
        }
        if (this.video) this.video.srcObject = null;
    };

    global.OctoPTZWhep = WhepPlayer;
})(window);
