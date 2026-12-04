"""Supervised subprocesses.

* Each child runs in its own session/process group, at lower CPU priority
  than OctoPrint, so printer communication keeps precedence.
* On Linux the child gets PR_SET_PDEATHSIG, so if OctoPrint is killed hard
  the kernel takes its media processes with it (no orphans).
* PIDs are written to a state file; on the next start any leftovers whose
  command line still matches are terminated.
* Crashes restart with exponential backoff; a child that keeps crashing is
  marked failed instead of spinning the CPU.
"""

import collections
import ctypes
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional

from ..security import redact

PR_SET_PDEATHSIG = 1


# Harmless FFmpeg warnings that repeat for every frame (MJPEG cameras' full-range YUV) and would
# push real errors out of the log tail shown in Diagnostics.
_NOISE = re.compile(r"deprecated pixel format used")


def _child_setup(nice: int):
    def setup():
        try:
            os.setsid()
        except OSError:
            pass
        if nice:
            try:
                os.nice(nice)
            except OSError:
                pass
        if sys.platform.startswith("linux"):
            try:
                libc = ctypes.CDLL("libc.so.6", use_errno=True)
                libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM)
            except OSError:
                pass

    return setup


class ManagedProcess:
    def __init__(self, name: str, argv: List[str], logger: logging.Logger,
                 env: Optional[Dict[str, str]] = None, restart: bool = True,
                 nice: int = 10, stdout_handler: Optional[Callable[[bytes], None]] = None,
                 stdout_binary: bool = False, on_exit: Optional[Callable[[int], None]] = None,
                 secrets: Optional[List[str]] = None, max_failures: int = 8,
                 stdin_pipe: bool = False):
        self.name = name
        self.argv = argv
        self.env = env
        self.restart = restart
        self.nice = nice
        self.logger = logger
        self._stdout_handler = stdout_handler
        self._stdout_binary = stdout_binary
        self._on_exit = on_exit
        self._secrets = secrets or []
        self.max_failures = max_failures
        self.stdin_pipe = stdin_pipe
        self._write_lock = threading.Lock()
        self.proc: Optional[subprocess.Popen] = None
        self.started_at = 0.0
        self.restarts = 0
        self.failures = 0
        self.state = "stopped"
        self.last_exit: Optional[int] = None
        self.log_tail = collections.deque(maxlen=60)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.on_spawn: Optional[Callable[[], None]] = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"octoptz-{self.name}", daemon=True)
        self._thread.start()

    def _spawn(self):
        env = dict(os.environ)
        if self.env:
            env.update(self.env)
        self.proc = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE if self.stdin_pipe else subprocess.DEVNULL,
            stdout=subprocess.PIPE if self._stdout_handler else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            close_fds=True,
            preexec_fn=_child_setup(self.nice) if os.name == "posix" else None,
        )
        self.started_at = time.monotonic()
        self.state = "running"
        if self.on_spawn:
            self.on_spawn()
        threading.Thread(target=self._pump_stderr, args=(self.proc,), daemon=True,
                         name=f"octoptz-{self.name}-log").start()
        if self._stdout_handler:
            threading.Thread(target=self._pump_stdout, args=(self.proc,), daemon=True,
                             name=f"octoptz-{self.name}-out").start()

    def _pump_stderr(self, proc):
        for raw in iter(proc.stderr.readline, b""):
            line = redact(raw.decode("utf-8", "replace").rstrip(), self._secrets)
            if line and not _NOISE.search(line):
                self.log_tail.append(line)
                self.logger.debug("[%s] %s", self.name, line)

    def _pump_stdout(self, proc):
        try:
            while True:
                chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") \
                    else proc.stdout.read(65536)
                if not chunk:
                    break
                self._stdout_handler(chunk)
        except (OSError, ValueError):
            pass

    def _run(self):
        backoff = 1.0
        while not self._stop.is_set():
            try:
                self._spawn()
            except OSError as exc:
                self.state = "failed"
                self.log_tail.append(f"spawn failed: {exc}")
                self.logger.error("Could not start %s: %s", self.name, exc)
                return
            code = self.proc.wait()
            self.last_exit = code
            if self._on_exit:
                try:
                    self._on_exit(code)
                except Exception:  # noqa: BLE001
                    pass
            if self._stop.is_set() or not self.restart:
                self.state = "stopped" if self._stop.is_set() else "exited"
                return
            ran = time.monotonic() - self.started_at
            if ran > 30:
                backoff, self.failures = 1.0, 0
            else:
                self.failures += 1
            if self.failures >= self.max_failures:
                self.state = "failed"
                self.logger.error("%s keeps exiting (code %s); giving up. Last output: %s",
                                  self.name, code, " | ".join(list(self.log_tail)[-3:]))
                return
            self.state = "restarting"
            self.restarts += 1
            self.logger.info("%s exited with %s, restarting in %.0fs", self.name, code, backoff)
            if self._stop.wait(backoff):
                self.state = "stopped"
                return
            backoff = min(backoff * 2, 60.0)

    def stop(self, timeout: float = 5.0):
        self._stop.set()
        proc = self.proc
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (OSError, AttributeError):
                proc.terminate()
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (OSError, AttributeError):
                    proc.kill()
                proc.wait(2)
        if self._thread:
            self._thread.join(timeout)
        self.state = "stopped"

    def write(self, data: bytes) -> bool:
        """Write to the child's stdin; False if it is not running."""
        proc = self.proc
        if not self.stdin_pipe or proc is None or proc.poll() is not None:
            return False
        with self._write_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                return False

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid if self.proc and self.proc.poll() is None else None

    def status(self) -> Dict:
        return {"name": self.name, "state": self.state, "pid": self.pid,
                "restarts": self.restarts, "last_exit": self.last_exit,
                "uptime": round(time.monotonic() - self.started_at, 1)
                if self.state == "running" else 0,
                "log_tail": list(self.log_tail)[-10:]}


class Supervisor:
    def __init__(self, state_file: str, logger: logging.Logger):
        self.state_file = state_file
        self.logger = logger
        self._procs: Dict[str, ManagedProcess] = {}
        self._lock = threading.Lock()

    def reap_orphans(self):
        """Kill children left over from a previous OctoPrint run."""
        try:
            with open(self.state_file) as f:
                entries = json.load(f)
        except (OSError, ValueError):
            return 0
        killed = 0
        for entry in entries:
            pid, marker = entry.get("pid"), entry.get("marker")
            if not pid or not marker or not _cmdline_contains(pid, marker):
                continue
            try:
                os.killpg(pid, signal.SIGTERM)
                killed += 1
            except OSError:
                try:
                    os.kill(pid, signal.SIGTERM)
                    killed += 1
                except OSError:
                    pass
        if killed:
            self.logger.info("Stopped %d leftover OctoPTZ media process(es)", killed)
        self._write_state([])
        return killed

    def _write_state(self, entries):
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(entries, f)
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    def _persist(self):
        with self._lock:
            procs = list(self._procs.values())
        entries = [{"name": p.name, "pid": p.pid, "marker": os.path.basename(p.argv[0])}
                   for p in procs if p.pid]
        self._write_state(entries)

    def add(self, proc: ManagedProcess, start: bool = True) -> ManagedProcess:
        with self._lock:
            old = self._procs.pop(proc.name, None)
        if old:
            old.stop()
        with self._lock:
            self._procs[proc.name] = proc
        proc.on_spawn = self._persist
        if start:
            proc.start()
        return proc

    def remove(self, name: str):
        with self._lock:
            proc = self._procs.pop(name, None)
        if proc:
            proc.stop()
            self._persist()

    def get(self, name: str) -> Optional[ManagedProcess]:
        return self._procs.get(name)

    def names(self) -> List[str]:
        return list(self._procs)

    def stop_all(self):
        with self._lock:
            procs = list(self._procs.values())
            self._procs.clear()
        for p in procs:
            p.stop()
        self._write_state([])

    def status(self) -> List[Dict]:
        return [p.status() for p in list(self._procs.values())]


def _cmdline_contains(pid: int, marker: str) -> bool:
    try:
        import psutil

        return marker in " ".join(psutil.Process(pid).cmdline())
    except Exception:  # noqa: BLE001
        return False
