"""Print-event automation: OctoPrint events → camera actions.

Actions run on a single background thread in order, so the event bus is
never blocked and a slow camera cannot delay OctoPrint. Actions only ever
touch cameras and streams; none of them sends anything to the printer.
"""

import logging
import queue
import threading
from typing import Callable, Dict, List

ACTIONS = {
    "start_tracking": "Start automatic tracking (mode)",
    "stop_tracking": "Stop automatic tracking",
    "set_mode": "Change tracking mode (mode)",
    "goto_preset": "Recall a camera preset (preset)",
    "overview": "Move to the overview position",
    "start_recording": "Start recording",
    "stop_recording": "Stop recording",
    "snapshot": "Capture a JPEG snapshot",
    "enable_output": "Enable a publish target (target)",
    "disable_output": "Disable a publish target (target)",
}

EVENTS = ["Connected", "Disconnected", "PrintStarted", "PrintPaused", "PrintResumed",
          "PrintDone", "PrintFailed", "PrintCancelled", "Error"]


class Automation:
    def __init__(self, handlers: Dict[str, Callable[[str, Dict], None]],
                 cameras: Callable[[], List[str]], primary: Callable[[], str],
                 logger: logging.Logger):
        self.handlers = handlers
        self.cameras = cameras
        self.primary = primary
        self.logger = logger
        self.rules: Dict[str, List[Dict]] = {}
        self.history: List[Dict] = []
        self._q: "queue.Queue" = queue.Queue(maxsize=100)
        self._thread = threading.Thread(target=self._run, daemon=True, name="octoptz-automation")
        self._thread.start()

    def update(self, rules: Dict[str, List[Dict]]):
        self.rules = {k: [a for a in (v or []) if a.get("action") in ACTIONS]
                      for k, v in (rules or {}).items()}

    def on_event(self, event: str):
        for action in self.rules.get(event, []):
            try:
                self._q.put_nowait((event, dict(action)))
            except queue.Full:
                self.logger.warning("Automation queue full; dropping %s", action.get("action"))

    def _targets(self, action: Dict) -> List[str]:
        cam = action.get("camera") or ""
        if cam == "*":
            return self.cameras()
        if cam:
            return [cam]
        primary = self.primary()
        return [primary] if primary else self.cameras()[:1]

    def _run(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            event, action = item
            name = action["action"]
            for cam in self._targets(action):
                entry = {"event": event, "action": name, "camera": cam, "ok": True}
                try:
                    self.handlers[name](cam, action)
                except Exception as exc:  # noqa: BLE001 — one failure must not stop the rest
                    entry["ok"] = False
                    entry["error"] = str(exc)
                    self.logger.warning("Event %s: %s on %s failed: %s", event, name, cam, exc)
                self.history = (self.history + [entry])[-50:]

    def stop(self):
        self._q.put(None)
