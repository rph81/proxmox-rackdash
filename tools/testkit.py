"""What the self-tests share: checks, a clock, and servers that misbehave."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

FAILURES: list = []


def check(name, actual, expected=True):
    if actual == expected:
        print(f"  ok   {name}")
    else:
        FAILURES.append(f"{name}: expected {expected!r}, got {actual!r}")
        print(f"  FAIL {name}: expected {expected!r}, got {actual!r}")


def close(name, actual, expected, tol=1e-6):
    good = actual is not None and abs(actual - expected) <= tol
    check(name, expected if good else actual, expected)


def refused(name, kind, action, contains=""):
    """`action` must raise `kind`, with `contains` in its message."""
    try:
        action()
    except kind as exc:
        check(name, contains.lower() in str(exc).lower() or str(exc))
        return exc
    check(name, "no exception", kind.__name__)
    return None


def wait_until(condition, seconds=10.0, step=0.02):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not condition():
        time.sleep(step)
    return bool(condition())


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@contextlib.contextmanager
def folder():
    path = os.path.realpath(tempfile.mkdtemp(prefix="rackdash-test-"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


# --------------------------------------------------------------------------
# servers
# --------------------------------------------------------------------------

class FakeServer:
    """Answers GET and POST from `answers` and remembers what it was asked.

    `answers`  path -> payload, or a function(request body) returning it
    `modes`    path -> how to fail: a status number, "cut", "redirect:<url>",
               "drip", "garbage", or a function(handler)
    `hold`     path -> an event to wait for before answering
    """

    def __init__(self, answers=None, tls=None):
        self.answers, self.modes, self.hold = dict(answers or {}), {}, {}
        self.requests: list = []           # (method, path, headers, body)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _answer(self):
                path = urlsplit(self.path).path
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw) if raw else None
                outer.requests.append((self.command, self.path, dict(self.headers), body))
                self.close_connection = True
                if path in outer.hold:
                    outer.hold[path].wait(20)
                mode = outer.modes.get(path, outer.modes.get("*"))
                if callable(mode):
                    mode(self)
                    return
                if isinstance(mode, int):
                    self._send(b'{"message": "failed"}', mode)
                    return
                if isinstance(mode, str) and mode.startswith("redirect:"):
                    self.send_response(302)
                    self.send_header("Location", mode[9:])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if path not in outer.answers:
                    self._send(b'{"message": "no such path"}', 404)
                    return
                payload = outer.answers[path]
                if callable(payload):
                    payload = payload(body)
                data = b"<html>" if mode == "garbage" else json.dumps(payload).encode()
                if mode == "drip":
                    self.send_response(200)
                    self.send_header("Content-Length", "100000")
                    self.end_headers()
                    with contextlib.suppress(OSError):
                        for _ in range(200):
                            self.wfile.write(b" ")
                            self.wfile.flush()
                            time.sleep(0.05)
                    return
                self._send(data, 200, 50 if mode == "cut" else 0)

            def _send(self, data, status, missing=0):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data) + missing))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _answer

        class Server(ThreadingHTTPServer):
            request_queue_size = 64
        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *args: None
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.url = f"{'https' if tls else 'http'}://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def paths(self) -> list:
        return [urlsplit(path).path for _method, path, _headers, _body in self.requests]

    def saw(self, secret: str) -> bool:
        """Whether `secret` arrived here in any header, path or body."""
        return secret in repr(self.requests)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for event in self.hold.values():
            event.set()
        self.server.shutdown()
        self.server.server_close()


def certificate(directory: str, name: str) -> tuple:
    """A self-signed certificate made for this run. None is kept in the
    repository, because a private key does not belong there."""
    cert, key = os.path.join(directory, name + ".pem"), os.path.join(directory, name + ".key")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", f"/CN={name}", "-keyout", key, "-out", cert],
                   check=True, capture_output=True)
    return cert, key


PVE = "/api2/json"
NODE = PVE + "/nodes/pve"


def pve_answers() -> dict:
    row = {"time": 1000, "cpu": 0.5, "memtotal": 100, "memused": 40, "netin": 1000, "netout": 500}
    answers = {
        "/version": {"version": "8.2.4", "release": "8.2"},
        "/nodes": [{"node": "pve", "status": "online"}],
        "/cluster/resources": [{"type": "lxc", "vmid": 101, "name": "demo", "status": "running",
                                "node": "pve"}],
        "/nodes/pve/status": {"cpu": 0.2, "memory": {"used": 1, "total": 2},
                              "rootfs": {"used": 1, "total": 2}, "cpuinfo": {"cpus": 8}},
        "/nodes/pve/rrddata": [row],
        "/nodes/pve/storage": [{"storage": "local", "type": "dir", "active": 1, "total": 100,
                                "used": 30}],
        "/nodes/pve/tasks": [{"type": "vzdump", "id": "101", "starttime": 1, "endtime": 2,
                              "status": "OK"}],
        "/nodes/pve/netstat": [{"vmid": 101, "dev": "net0", "in": 10, "out": 5}],
        "/nodes/pve/disks/list": [{"devpath": "/dev/sda", "health": "PASSED"}],
        "/nodes/pve/lxc/101/status/current": {"name": "demo", "status": "running", "cpu": 0.1},
        "/nodes/pve/lxc/101/rrddata": [row],
    }
    return {PVE + path: {"data": data} for path, data in answers.items()}


def fan_state(api: int | None = 2, **changes) -> dict:
    """What a fan program answers: fan 1 turns, fan 2 has 0 rpm, fan 3 is a
    two-wire fan and fan 4 is not connected."""
    fans = [{"index": 1, "rpm": 1200, "duty": 60.0, "control_temp": 41.0, "reason": "curve"},
            {"index": 2, "rpm": 0, "duty": 70.0, "control_temp": 41.0, "reason": "curve"},
            {"index": 3, "rpm": 0, "duty": 50.0, "control_temp": 30.0, "reason": "curve"},
            {"index": 4, "rpm": None, "duty": 0.0, "reason": "no-sensors"}]
    state = {
        "version": "1.7.1", "connected": True, "error": None, "warning": None,
        "time": time.time(), "temps": {"arcconf:1:max": 41.0, "cpro:temp1": 30.0},
        "sensors": [{"id": "arcconf:1:max", "label": "Hottest drive", "source": "storage"},
                    {"id": "cpro:temp1", "label": "Probe 1", "source": "device"}],
        "fans": fans,
        "device": {"fans": [{"index": i, "connected": i < 4, "type": "PWM"} for i in range(1, 5)]},
        "storage": {"enabled": True, "stale": False, "age": 5.0, "error": None, "drives": []},
        "nics": [{"name": "eth0", "up": True, "speed_mbit": 1000}],
        "config": {"fans": [
            {"index": i, "name": name, "enabled": True, "mode": "curve", "min_duty": 20,
             "max_duty": 90, "sensors": sensors, "curve": [[30, 20], [70, 100]]}
            for i, name, sensors in ((1, "Drives", ["arcconf:1:max"]), (2, "Rear", ["arcconf:1:max"]),
                                     (3, "Card", ["cpro:temp1"]), (4, "Spare", []))]},
    }
    if api is not None:
        state.update(api=api, version="2.0.0", loop_age=0.4, limits={}, revision="r1", alarms=[
            {"id": "fan-2-stopped", "level": "bad", "text": "Rear has stopped", "since": 900.0,
             "fan": 2}])
        for fan in fans:
            fan.update(connected=fan["index"] < 4, two_wire=fan["index"] == 3,
                       stopped=fan["index"] == 2, missing=[], until=None, override=False)
    return {**state, **changes}


def settings_file(directory: str, pve="", fan="", **ui) -> str:
    """A settings file as the installer writes it, with demonstration keys."""
    from rackdash import config
    cfg = config.default_config()
    cfg["proxmox"].update(host=pve, token_id="demo@pve!screen", token_secret="demo-pve-secret",
                          timeout=2.0)
    cfg["fanctl"].update(url=fan, token="demo-fan-key", timeout=2.0)
    cfg["ui"].update(ui)
    path = os.path.join(directory, "config.json")
    config.save(path, cfg)
    return path
