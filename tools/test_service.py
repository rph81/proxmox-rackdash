"""The program as a whole: the pages' API with its keys (R5), the watchdog
(R+6), the command line and the start of the touchscreen."""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

from testkit import (ROOT, Clock, FakeServer, certificate, check, fan_state, folder, pve_answers,
                     settings_file, wait_until)

from rackdash import __version__, __main__ as main_module, config as cfg, guard, kiosk, transport, watchdog
from rackdash.access import AccessFile, path_for
from rackdash.collector import Collector
from rackdash.httpd import Heartbeat, make_server, serve_forever

logging.disable(logging.CRITICAL)

JSON = {"Content-Type": "application/json"}


class Site:
    """A running dashboard and one browser with cookies."""

    def __init__(self, directory, pve="", fan="", health=None, state=None):
        self.path = settings_file(directory, pve=pve, fan=fan)
        self.access = AccessFile(path_for(self.path))
        self.collector = Collector(self.path)
        self.health, self.state = health, state
        self.cookie = None
        self.start()

    def start(self):
        self.server = make_server(self.collector, "127.0.0.1", 0, health=self.health,
                                  state_dir=self.state)
        self.port = self.server.server_address[1]
        self.web = serve_forever(self.server)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def ask(self, method, path, body=None, headers=None, key=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {**(JSON if body is not None else {}), **(headers or {})}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if self.cookie:
            headers["Cookie"] = self.cookie
        try:
            connection.request(method, path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            self.headers, raw = response.headers, response.read()
            if response.headers.get("Set-Cookie"):
                self.cookie = response.headers["Set-Cookie"].split(";")[0]
            try:
                return response.status, json.loads(raw)
            except ValueError:
                return response.status, raw
        finally:
            connection.close()

    def theme(self):
        return self.collector.config["ui"]["start_page"]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()


def _theme(name, **more):
    return {"ui": {"start_page": name}, **more}


def test_service_routes():
    print("http: reading, and what version 1 already refused")
    with folder() as tmp, FakeServer(pve_answers()) as pve, \
            FakeServer({"/api/state": fan_state(2), "/api/history": {"samples": []}}) as fan, \
            Site(tmp, pve.url, fan.url) as site:
        key = guard.new_key()
        site.access.set_key_hash(guard.hash_key(key))
        for source in site.collector.sources.values():
            source.poll()
        status, state = site.ask("GET", "/api/state")
        check("state served", (status, state["status"]["level"]), (200, "ok"))
        text = json.dumps(state) + json.dumps(site.ask("GET", "/api/config")[1])
        check("no secret and no hash in any answer",
              [s for s in ("demo-pve-secret", "demo-fan-key", "scrypt", key) if s in text], [])
        check("the page knows that changes are locked", state["access"],
              {"locked": True, "key_exists": True, "private": True, "secure_port": None})
        for path, expected in (("/api/live", 200), ("/api/config", 200), ("/api/rrd?timeframe=day", 200),
                               ("/api/rrd?timeframe=decade", 400), ("/api/guest/lxc/101", 200),
                               ("/api/guest/root/1", 400), ("/api/guest/qemu/abc", 400),
                               # 400 in version 1; now the path is resolved before it is split
                               ("/api/guest/qemu/..%2f..%2fetc", 404), ("/api/guest/lxc/999", 502),
                               ("/api/fan-history?range=36000&points=450", 200),
                               ("/api/fan-history?range=forever", 400),
                               ("/api/fan-history?range=inf", 400), ("/api/nope", 404),
                               ("/", 200), ("/app.js", 200), ("/../rackdash/config.py", 404),
                               ("/%2e%2e/rackdash/config.py", 404), ("/nothing", 404)):
            check(f"GET {path}", site.ask("GET", path)[0], expected)
        for method, path, body in (("POST", "/api/fan/x", {}), ("POST", "/api/fan/1", {"mode": "fixed"}),
                                   ("PUT", "/api/config", {"revision": 5}),
                                   ("PUT", "/api/config", {"fanctl": "x"})):
            check(f"malformed: {method} {path} {body}", site.ask(method, path, body, key=key)[0], 400)
        check("unknown change", site.ask("POST", "/api/nope", {}, key=key)[0], 404)

        def policy():
            site.ask("GET", "/")
            return site.headers["Content-Security-Policy"]
        check("no foreign frames by default", re.search("frame-src ([^;]*)", policy())[1], "'self'")
        site.ask("PUT", "/api/config", {"homeassistant": {"url": "http://192.0.2.20/home/overview"}}, key=key)
        check("the Home Assistant address may be framed", re.search("frame-src ([^;]*)", policy())[1],
              "'self' http://192.0.2.20")


def test_service_hidden_request():
    print("http: a request hidden in another one (R5)")
    with folder() as tmp, Site(tmp) as site:
        key = guard.new_key()
        site.access.set_key_hash(guard.hash_key(key))
        site.ask("POST", "/api/unlock", {"key": key})
        inner = json.dumps(_theme("performance"))
        host = f"127.0.0.1:{site.port}"
        # Even a browser that is unlocked must not carry it: the cookie is there.
        hidden = (f"PUT /api/config HTTP/1.1\r\nHost: {host}\r\nCookie: {site.cookie}\r\n"
                  f"Content-Type: application/json\r\nContent-Length: {len(inner)}\r\n\r\n{inner}")
        outer = {
            "in a text form": f"POST /api/refresh HTTP/1.1\r\nHost: {host}\r\nContent-Type: text/plain\r\n"
                              f"Origin: http://evil.example\r\nContent-Length: {len(hidden)}\r\n\r\n",
            "after a reading request": f"GET /api/live HTTP/1.1\r\nHost: {host}\r\n"
                                       f"Content-Length: {len(hidden)}\r\n\r\n",
            "behind an unread length": f"GET /api/live HTTP/1.1\r\nHost: {host}\r\n\r\n",
            "with two lengths": f"POST /api/lock HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n"
                                f"Content-Length: 0\r\nContent-Length: {len(hidden)}\r\n\r\n",
        }
        for name, head in outer.items():
            with socket.create_connection(("127.0.0.1", site.port), timeout=5) as raw:
                raw.sendall((head + hidden).encode())
                raw.shutdown(socket.SHUT_WR)
                answer = b""
                with contextlib.suppress(OSError):
                    while chunk := raw.recv(65536):
                        answer += chunk
            check(f"{name}: one answer only", answer.count(b"HTTP/1.1 "), 1)
            check(f"{name}: nothing changed", site.theme(), "overview")
        for name, headers in (("another origin", {"Origin": "http://evil.example"}),
                              ("another site", {"Sec-Fetch-Site": "cross-site"}),
                              ("plain text", {"Content-Type": "text/plain"})):
            check(f"{name} refused", site.ask("PUT", "/api/config", _theme("performance"), headers)[0], 403)
        check("another host name refused",
              site.ask("PUT", "/api/config", _theme("performance"), {"Host": "evil.example"})[0], 421)
        check("nothing changed", site.theme(), "overview")
        check("the page itself may", (site.ask("PUT", "/api/config", _theme("performance"),
                                               {"Origin": f"http://{host}"})[0], site.theme()), (200, "performance"))


def test_service_keys():
    print("http: who may change something (R5)")
    with folder() as tmp, Site(tmp, state=tmp) as site:
        status, body = site.ask("PUT", "/api/config", _theme("temps"))
        check("from 127.0.0.1 without a key: refused", (status, "rackdash key --new" in body["error"]),
              (403, True))
        key, screen = guard.new_key(), guard.new_key()
        site.access.set_key_hash(guard.hash_key(key))
        check("a new key counts at once; without it: refused",
              site.ask("PUT", "/api/config", _theme("temps"))[0], 401)
        for method, path in (("POST", "/api/fan/1"), ("POST", "/api/refresh"), ("PUT", "/api/config")):
            check(f"{method} {path} needs it", site.ask(method, path, {})[0], 401)
        # What a reverse proxy on this device adds changes nothing.
        check("a forwarded address is no help", site.ask("PUT", "/api/config", _theme("temps"),
              {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"})[0], 401)
        check("with the key", (site.ask("PUT", "/api/config", _theme("temps"), key=key)[0], site.theme()),
              (200, "temps"))

        site.access.set_kiosk_hash(guard.hash_key(screen))
        check("the screen unlocks with its own key",
              site.ask("POST", "/api/unlock", {"key": screen, "remember": True})[0], 200)
        cookie = site.headers["Set-Cookie"]
        check("for a long time and only for this page",
              all(part in cookie for part in ("HttpOnly", "SameSite=Strict", "Max-Age=")))
        check("its change works", (site.ask("PUT", "/api/config", _theme("proxmox"))[0], site.theme()), (200, "proxmox"))
        check("the page knows", site.ask("GET", "/api/state")[1]["access"]["locked"], False)
        site.stop()
        site.start()
        site.cookie = site.cookie.replace(site.cookie.split("=")[0],
                                          site.server.guard.access.cookie)
        check("a restart of the program does not lock the screen",
              site.ask("PUT", "/api/config", _theme("vms"))[0], 200)
        site.access.set_kiosk_hash(None)
        check("withdrawing the key ends its session", site.ask("PUT", "/api/config", _theme("temps"))[0], 401)
        check("nothing changed", site.theme(), "vms")
        check("and the key no longer unlocks", site.ask("POST", "/api/unlock", {"key": screen})[0], 401)
        check("the other key still does", site.ask("POST", "/api/unlock", {"key": key})[0], 200)
        site.ask("POST", "/api/lock", {})
        check("locked again", site.ask("PUT", "/api/config", _theme("temps"))[0], 401)
        for _ in range(8):
            last = site.ask("POST", "/api/unlock", {"key": "wrong"})[0]
        check("guessing is slowed down", last, 429)


def test_service_saving():
    print("http: \"saved\" is only said when it is (R1)")
    with folder() as tmp, Site(tmp) as site:
        key = guard.new_key()
        site.access.set_key_hash(guard.hash_key(key))
        put = lambda body: site.ask("PUT", "/api/config", body, key=key)
        first = site.ask("GET", "/api/state")[1]["config"]["revision"]
        status, saved = put(_theme("temps", revision=first))
        check("saved with a new revision", (status, saved["revision"] != first), (200, True))
        status, answer = put(_theme("proxmox", revision=first))
        check("an older revision: refused, with the present settings",
              (status, answer["config"]["ui"]["start_page"], site.theme()), (409, "temps", "temps"))
        check("the screen setting is kept", put({"ui": {"wake_on_fault": False}})[1]["ui"]["wake_on_fault"],
              False)
        from rackdash import files
        real = files.write_private

        def full(*args):
            raise OSError(28, "No space left on device")
        files.write_private = full
        try:
            status, answer = put(_theme("proxmox"))
        finally:
            files.write_private = real
        check("a full disk is said", (status, "No space left" in answer["error"], site.theme()),
              (507, True, "temps"))


def test_service_health():
    print("service: health and watchdog (R+6)")
    problem = {"text": None}
    with folder() as tmp, Site(tmp, health=lambda: problem["text"]) as site:
        check("healthy", site.ask("GET", "/healthz"), (200, {"ok": True, "version": __version__,
                                                             "reason": None}))
        problem["text"] = "a reader hangs"
        for path in ("/healthz", "/api/healthz"):
            status, body = site.ask("GET", path)
            check(f"{path}: unhealthy with a reason", (status, body["reason"]), (503, "a reader hangs"))

    sent = []
    dog = watchdog.Watchdog(lambda: problem["text"], every=0.05, send=sent.append)
    check("no report while something hangs", (dog.check(), sent), (False, []))
    problem["text"] = None
    check("a report when it works", (dog.check(), sent), (True, ["WATCHDOG=1"]))
    beat = Heartbeat()
    check("the accepting loop: fresh", beat.problem(), None)
    beat.last -= 60
    check("the accepting loop: stopped", "web server" in beat.problem())

    with folder() as tmp:
        c = Collector(settings_file(tmp))
        check("no readers yet", c.problem() is not None)
        source = c.sources["device"]
        entered = threading.Event()

        def hang():
            entered.set()
            time.sleep(30)
        source.fetch = hang
        c.start()
        check("the reader is inside its question", entered.wait(5))
        check("working", c.problem(), None)
        source._clock = Clock(time.monotonic() + 3600)
        check("a reader that hangs is a problem with a name", "device" in (c.problem() or "").lower())
        source._clock = time.monotonic
        threading.Thread(target=c.stop, daemon=True).start()


@contextlib.contextmanager
def _mailbox():
    """The socket systemd would listen on. Its path must be short."""
    directory = tempfile.mkdtemp(prefix="rd", dir="/tmp")
    path = os.path.join(directory, "n")
    box = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    box.bind(path)
    box.settimeout(15)
    try:
        yield path, box
    finally:
        box.close()
        os.unlink(path)
        os.rmdir(directory)


def _command(path, *args, text="", **env):
    result = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "bin", "rackdash"),
                             "--config", path, *args], input=text, capture_output=True, text=True,
                            timeout=60, env={**os.environ, **env})
    return result.returncode, result.stdout, result.stderr


def test_service_process():
    print("service: the real process and systemd's messages (R+6)")
    with folder() as tmp, _mailbox() as (address, box), FakeServer(pve_answers()) as pve:
        path = settings_file(tmp, pve=pve.url)
        before = open(path).read()
        process = subprocess.Popen(
            [sys.executable, "-I", os.path.join(ROOT, "bin", "rackdash"), "--config", path,
             "--port", "8406"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            env={**os.environ, "NOTIFY_SOCKET": address, "WATCHDOG_USEC": "600000",
                 "STATE_DIRECTORY": tmp})
        try:
            check("ready is reported first", box.recv(100), b"READY=1")
            answer = transport.request_json("http://127.0.0.1:8406", "/healthz", timeout=3)
            check("and it answers at that moment", answer["ok"])
            check("then it reports regularly", [box.recv(100) for _ in range(3)], [b"WATCHDOG=1"] * 3)
            check("the command for the installer agrees",
                  _command(path, "--port", "8406", "health", "--expect", "0")[0], 2)
        finally:
            process.send_signal(signal.SIGTERM)
            _, log = process.communicate(timeout=20)
        check("it stops cleanly", process.returncode, 0)
        check("the settings were not written by the start", open(path).read(), before)
        check("the log holds no key", "demo-pve-secret" in log, False)


def test_service_commands():
    print("command line")
    with folder() as tmp:
        cert = certificate(tmp, "pve")
        with FakeServer(pve_answers(), tls=cert) as pve:
            path = settings_file(tmp, pve=pve.url)
            access = AccessFile(path_for(path))
            pin = transport.show_fingerprint(transport.read_fingerprint(pve.url))
            code, out, _ = _command(path, "pin", "--show")
            check("pin --show: nothing stored, the present one shown", (code, pin in out), (1, True))
            check("--check: the missing certificate is named", (lambda r: (r[0], "pin --renew" in r[1]))(
                _command(path, "--check")), (1, True))
            code, _, err = _command(path, "pin", "--renew")
            check("pin --renew asks, and a script cannot answer", (code, "terminal" in err), (2, True))
            check("nothing was stored", access.fingerprint(pve.url), "")
            check("a different expected one is refused",
                  _command(path, "pin", "--renew", "--fingerprint", "ab" * 32)[0], 2)
            check("the expected one is stored", (_command(path, "pin", "--renew", "--fingerprint", pin)[0],
                                                 bool(access.fingerprint(pve.url))), (0, True))
            check("--check: all well", _command(path, "--check")[0], 0)
            check("no key was sent before that", pve.saw("demo-pve-secret"))

            fan = {"fanctl": {"url": f"http://localhost:{pve.port}"}}
            real, transport.request_json = transport.request_json, lambda *_a, **_k: {
                "auth": {"secure_port": pve.port}}
            try:
                check("the encrypted address of the fan program is found",
                      main_module._fan_address(fan["fanctl"]["url"]), f"https://localhost:{pve.port}")
                transport.request_json = lambda *_a, **_k: {"version": "1.7.1"}
                check("version 1 has none", main_module._fan_address("http://192.0.2.10:8899"), "")
            finally:
                transport.request_json = real
            check("an encrypted one is asked itself",
                  main_module._fan_address("https://192.0.2.10:8900"), "https://192.0.2.10:8900")
            _command(path, "configure", "--fanctl", pve.url)
            check("pin --fan: stored beside the other", (
                _command(path, "pin", "--fan", "--renew", "--fingerprint", pin)[0],
                bool(access.fingerprint(pve.url, "fanctl")), bool(access.fingerprint(pve.url))),
                (0, True, True))

            before = access.key_hash()
            code, out, err = _command(path, "key", "--new")
            key = re.search(r"^ {4}(\S+)$", out, re.M)[1]
            check("key --new: shown once, stored as a hash",
                  (code, before, guard.verify_key(key, access.key_hash()), key in open(access.path).read()),
                  (0, None, True, False))
            screen = os.path.join(tmp, "home", "screen.key")
            code, out, err = _command(path, "key", "--kiosk", screen)
            stored = open(screen).read().strip()
            check("key --kiosk: written to its file only", (code, stored in out + err), (0, False))
            check("only its owner can read it", stat.S_IMODE(os.stat(screen).st_mode), 0o600)
            check("only the hash is with RackDash",
                  (guard.verify_key(stored, access.extra_hashes()[0]), stored in open(access.path).read()),
                  (True, False))
            check("the other key still works", guard.verify_key(key, access.key_hash()))
            check("the certificate is still stored", bool(access.fingerprint(pve.url)))
            _command(path, "key", "--revoke-kiosk")
            check("withdrawn", access.extra_hashes(), [])

            check("configure: keys from the input",
                  _command(path, "configure", "--token-file", "-", "--fan-key-file", "-",
                           text="secret-1\nsecret-2\n")[0], 0)
            saved = cfg.load(path)
            check("both stored", (saved["proxmox"]["token_secret"], saved["fanctl"]["token"]),
                  ("secret-1", "secret-2"))
            _command(path, "configure", "--fanctl", "http://192.0.2.10:8899")
            check("another fan address drops the key here too (R3)", cfg.load(path)["fanctl"]["token"], "")
            check("damaged settings are reported", (open(path, "w").write("{"),
                                                    _command(path, "--check")[0])[1], 2)


def test_service_kiosk_start():
    print("touchscreen: the launcher")
    with folder() as tmp, Site(tmp) as site:
        key = guard.new_key()
        keyfile, runtime = os.path.join(tmp, "screen.key"), os.path.join(tmp, "run")
        os.mkdir(runtime)
        open(keyfile, "w").write(key + "\n")
        browser = os.path.join(tmp, "browser")
        open(browser, "w").write(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{tmp}/arguments"\n')
        os.chmod(browser, 0o755)
        result = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "bin", "rackdash-kiosk"),
                                 "--key", keyfile, "--port", str(site.port), "--", "/usr/bin/env", browser,
                                 "--kiosk", f"--app=http://127.0.0.1:{site.port}/?kiosk=1"],
                                env={**os.environ, "XDG_RUNTIME_DIR": runtime}, capture_output=True, text=True)
        arguments = open(os.path.join(tmp, "arguments")).read().split("\n")[:-1]
        page = os.path.join(runtime, "rackdash-kiosk.html")
        check("the browser gets a local file", arguments, ["--kiosk", f"--app=file://{page}"])
        check("the key is not on its command line or in the output",
              key in "".join(arguments) + result.stdout + result.stderr, False)
        check("only this user can read the file", stat.S_IMODE(os.stat(page).st_mode), 0o600)
        check("the file opens the dashboard with the key after #",
              f'"http://127.0.0.1:{site.port}/?kiosk=1#k={key}"' in open(page).read())
        open(keyfile, "w").write('x"</script><script>alert(1)//xxxxxxxxxxxx')
        check("anything else is not put into the page", kiosk.read_key(keyfile), "")
        check("without a key the dashboard still opens",
              "#k=" in open(kiosk.write_page(runtime, 8080, "")).read(), False)
        started = time.monotonic()
        check("a dashboard that does not answer is not waited for for ever",
              (kiosk.wait_for(8409, 0.6), time.monotonic() - started < 4), (False, True))
