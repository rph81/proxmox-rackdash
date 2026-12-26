"""The installer, run for real below a temporary folder (R+1, R+3, R+4, R+6).

`systemctl` is a small stand-in that starts and stops the program as the unit
says, so that a version really runs, really fails and is really replaced.
What only Linux can prove, such as users, rights and systemd itself, is listed
in the README under "Development".
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import time

from testkit import ROOT, FakeServer, certificate, check, folder, pve_answers, wait_until

from rackdash import config as cfg, desktop, guard, transport
from rackdash.access import AccessFile

SYSTEMCTL = r'''#!@PYTHON@
import os, re, shlex, signal, subprocess, sys, time
root = os.environ["DESTDIR"]
words = [w for w in sys.argv[1:] if not w.startswith("-")]
open(root + "/systemctl.log", "a").write(" ".join(sys.argv[1:]) + "\n")
if words[0] == "daemon-reload": sys.exit(0)
name = words[1]
unit, pid = f"{root}/etc/systemd/system/{name}.service", f"{root}/{name}.pid"

def stop():
    try:
        number = int(open(pid).read())
    except (OSError, ValueError):
        return
    try:
        os.kill(number, signal.SIGTERM)
        for _ in range(200):
            os.kill(number, 0)
            time.sleep(0.05)
    except OSError:
        pass
    os.unlink(pid)

def alive():
    try:
        os.kill(int(open(pid).read()), 0)
        return True
    except (OSError, ValueError):
        return False

if words[0] == "is-active": sys.exit(0 if alive() else 3)
if words[0] == "restart" or "--now" in sys.argv: stop()
if words[0] == "restart" and "kiosk" not in name:
    text = open(unit).read().replace("\\\n", " ")
    line = shlex.split(re.search(r"^ExecStart=(.*)$", text, re.M)[1])
    line = [root + w if w.startswith(("/opt", "/etc")) else w for w in line]
    if line[0].endswith("python3"):
        line = line[1:]
    where = re.search(r"^WorkingDirectory=(.*)$", text, re.M)
    log = open(f"{root}/{name}.log", "a")
    process = subprocess.Popen(["@PYTHON@", *line], stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                               start_new_session=True, cwd=root + where[1] if where else "/")
    open(pid, "w").write(str(process.pid))
'''

# A version 1 for the update: only what the installer looks at.
VERSION_1 = '''
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
cfg = json.load(open(sys.argv[2]))
assert cfg["version"] == 1
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"ok": true, "generation": 1}'
        self.send_response(200); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
HTTPServer.allow_reuse_address = True
HTTPServer(("127.0.0.1", cfg["http"]["port"]), H).serve_forever()
'''


class Device:
    """A temporary root folder with the commands the installer calls."""

    def __init__(self, root: str):
        self.root = root
        self.bin = os.path.join(root, "fakebin")
        os.makedirs(self.bin)
        os.makedirs(self.path("/home/demo"))
        self.command("systemctl", SYSTEMCTL.replace("@PYTHON@", sys.executable))
        self.command("journalctl", "#!/bin/sh\nexit 0\n")
        self.command("getent", "#!/bin/sh\ncase \"$2\" in demo|1000) "
                               "echo demo:x:1000:1000::/home/demo:/bin/sh;; *) exit 2;; esac\n")
        self.command("cage", "#!/bin/sh\n")
        self.command("chromium", "#!/bin/sh\n")
        self.env = {**os.environ, "DESTDIR": root, "RACKDASH_PYTHON": sys.executable,
                    "PATH": f"{self.bin}:{os.environ['PATH']}", "RACKDASH_V1_WAIT": "0.7",
                    "RACKDASH_HEALTH_WAIT": "15", "SUDO_USER": ""}

    def command(self, name, text):
        path = os.path.join(self.bin, name)
        open(path, "w").write(text)
        os.chmod(path, 0o755)

    def path(self, name):
        return self.root + name

    def read(self, name):
        with open(self.path(name), encoding="utf-8") as handle:
            return handle.read()

    def config(self, name="rackdash"):
        return json.loads(self.read(f"/etc/{name}/config.json"))

    def run(self, *args, script="install.sh", source=ROOT, text="", **env):
        result = subprocess.run(["bash", os.path.join(source, script), *args], input=text,
                                env={**self.env, **env}, capture_output=True, text=True, timeout=90)
        self.output = result.stdout + result.stderr
        return result.returncode

    def link(self, name, service="rackdash"):
        path = self.path(f"/opt/{service}/{name}")
        return os.path.basename(os.readlink(path)) if os.path.islink(path) else None

    def ask(self, port, path="/healthz"):
        try:
            return transport.request_json(f"http://127.0.0.1:{port}", path, timeout=2.0)
        except transport.TransportError as exc:
            return {"error": str(exc)}

    def install_version_1(self, port, pve, kiosk=True):
        program = self.path("/opt/rackdash/rackdash")
        os.makedirs(program)
        open(os.path.join(program, "__init__.py"), "w").close()
        open(os.path.join(program, "__main__.py"), "w").write(VERSION_1)
        os.makedirs(self.path("/etc/rackdash"), exist_ok=True)
        os.makedirs(self.path("/etc/systemd/system"), exist_ok=True)
        config = {"version": 1, "http": {"bind": "127.0.0.1", "port": port},
                  "proxmox": {"host": pve, "token_id": "demo@pve!screen",
                              "token_secret": "demo-pve-secret", "timeout": 2.0},
                  "ui": {"start_page": "vms"}}
        open(self.path("/etc/rackdash/config.json"), "w").write(json.dumps(config))
        open(self.path("/etc/systemd/system/rackdash.service"), "w").write(textwrap.dedent("""\
            [Service]
            WorkingDirectory=/opt/rackdash
            ExecStart=/usr/bin/python3 -m rackdash --config /etc/rackdash/config.json
            """))
        if kiosk:
            open(self.path("/etc/systemd/system/rackdash-kiosk.service"), "w").write(
                "[Service]\nUser=demo\nExecStart=/usr/bin/cage -- chromium "
                f"--app=http://127.0.0.1:{port}/?kiosk=1\n")
        subprocess.run([os.path.join(self.bin, "systemctl"), "restart", "rackdash"], env=self.env)
        wait_until(lambda: "generation" in self.ask(port))

    def stop(self):
        for name in os.listdir(self.root):
            if name.endswith(".pid"):
                try:
                    os.kill(int(open(os.path.join(self.root, name)).read()), signal.SIGTERM)
                except (OSError, ValueError):
                    pass


class _device:
    def __enter__(self):
        self.context = folder()
        self.device = Device(self.context.__enter__())
        return self.device

    def __exit__(self, *exc):
        self.device.stop()
        time.sleep(0.2)
        self.context.__exit__(*exc)


def _broken_copy(tmp, version, problem):
    """A later version with a fault, to be installed over a good one."""
    source = os.path.join(tmp, "source-" + version)
    shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(".git", "__pycache__", "tools"))
    path = os.path.join(source, "rackdash", "__init__.py")
    text = open(path).read()
    open(path, "w").write(re.sub(r'__version__ = ".*"', f'__version__ = "{version}"', text))
    if problem:
        path = os.path.join(source, "rackdash", "__main__.py")
        text = open(path).read()
        assert "def _serve(args) -> int:\n" in text
        open(path, "w").write(text.replace("def _serve(args) -> int:\n",
                                           f"def _serve(args) -> int:\n    {problem}\n"))
    return source


def test_install_new():
    print("installer: a new installation (R+1, R+4)")
    with _device() as d, FakeServer(pve_answers(), tls=certificate(d.root, "pve")) as pve:
        port = 8401
        check("a key as an option is refused", d.run("--token-secret", "demo-pve-secret"), 1)
        check("with the reason", "every user of this device" in d.output)
        check("without a terminal and a file it stops",
              (d.run("--pve", pve.url, "--token-id", "demo@pve!screen"),
               "--token-file" in d.output), (1, True))
        check("and leaves nothing running", d.link("current"), None)

        secret = os.path.join(d.root, "pve.key")
        open(secret, "w").write("demo-pve-secret\n")
        fan = os.path.join(d.root, "fan.key")
        open(fan, "w").write("demo-fan-key\n")
        # Every command line of the installation is recorded by this Python.
        spy = os.path.join(d.root, "python-spy")
        open(spy, "w").write(f'#!/bin/sh\necho "$@" >> "{d.root}/argv.log"\nexec "{sys.executable}" "$@"\n')
        os.chmod(spy, 0o755)
        status = d.run("--pve", pve.url, "--token-id", "demo@pve!screen", "--token-file", secret,
                       "--fan-key-file", fan, "--port", str(port), "--kiosk", RACKDASH_PYTHON=spy)
        check("installed", status, 0)
        if status:
            print(d.output)
            return
        check("the new version answers", d.ask(port)["version"], d.link("current"))
        check("the keys are stored", (d.config()["proxmox"]["token_secret"], d.config()["fanctl"]["token"]),
              ("demo-pve-secret", "demo-fan-key"))
        everything = d.read("/argv.log") + d.output + d.read("/systemctl.log") + d.read("/rackdash.log")
        screen_key = d.read("/home/demo/.config/rackdash-kiosk/screen.key").strip()
        check("no key was ever on a command line, on the screen or in a log",
              [k for k in ("demo-pve-secret", "demo-fan-key", screen_key) if k in everything], [])
        pin = transport.read_fingerprint(pve.url)
        check("the certificate was shown and stored",
              (transport.show_fingerprint(pin) in d.output,
               AccessFile(d.path("/etc/rackdash/access.json")).fingerprint(pve.url)), (True, pin))
        check("Proxmox answers", wait_until(lambda: d.ask(port, "/api/state")["proxmox"]["ok"], 8))

        unit = d.read("/etc/systemd/system/rackdash.service")
        for line in ("Type=notify", "WatchdogSec=30", "Restart=always", "StartLimitIntervalSec=0",
                     "StateDirectory=rackdash", "ReadWritePaths=/etc/rackdash", "User=rackdash"):
            check(f"unit: {line}", line in unit.splitlines())
        check("unit: the restart limit is in the right section",
              unit.index("StartLimitIntervalSec") < unit.index("[Service]"))
        kiosk = d.read("/etc/systemd/system/rackdash-kiosk.service")
        check("nothing is left to fill in", "__" in unit + kiosk, False)
        check("the screen starts through the launcher",
              "/opt/rackdash/current/bin/rackdash-kiosk" in kiosk and f"--port {port}" in kiosk)
        path = d.path("/home/demo/.config/rackdash-kiosk/screen.key")
        check("only its user can read the key", stat.S_IMODE(os.stat(path).st_mode), 0o600)
        check("only the hash is with RackDash", guard.verify_key(
            screen_key, AccessFile(d.path("/etc/rackdash/access.json")).extra_hashes()[0]))
        check("screen.key is not in any answer", screen_key in json.dumps(d.ask(port, "/api/state")), False)

        check("a wrong certificate stops an update", (d.run("--fingerprint", "00" * 32),
                                                      d.ask(port).get("ok")), (1, True))
        check("removed", d.run(script="uninstall.sh"), 0)
        check("the program is gone, the settings stay",
              (os.path.exists(d.path("/opt/rackdash")), os.path.exists(d.path("/etc/rackdash/config.json")),
               os.path.exists(path)), (False, True, False))
        check("purged", (d.run("--purge", script="uninstall.sh"), os.path.exists(d.path("/etc/rackdash"))),
              (0, False))


def test_install_update_from_version_1():
    print("installer: from version 1 and back (R+3)")
    with _device() as d, FakeServer(pve_answers(), tls=certificate(d.root, "pve")) as pve:
        port = 8402
        d.install_version_1(port, pve.url)
        before = d.read("/etc/rackdash/config.json")
        status = d.run()                                  # an update without any option
        check("updated", status, 0)
        if status:
            print(d.output)
            return
        config = d.config()
        check("port, server, key and first page were kept",
              (config["http"]["port"], config["proxmox"]["host"], config["proxmox"]["token_secret"],
               config["ui"]["start_page"]), (port, pve.url, "demo-pve-secret", "vms"))
        check("the new version answers on it", "version" in d.ask(port))
        check("the certificate was stored", d.ask(port, "/api/state")["proxmox"]["error"] is None
              or wait_until(lambda: d.ask(port, "/api/state")["proxmox"]["ok"], 8))
        key = d.read("/home/demo/.config/rackdash-kiosk/screen.key").strip()
        check("the installed screen got its key without being asked for", len(key) > 20)
        check("and was restarted", "restart rackdash-kiosk" in d.read("/systemctl.log"))

        config["ui"]["start_page"] = "temps"
        open(d.path("/etc/rackdash/config.json"), "w").write(json.dumps(config))
        check("back to version 1", d.run("--rollback"), 0)
        check("it answers", d.ask(port).get("generation"), 1)
        check("with its own settings", d.read("/etc/rackdash/config.json"), before)
        check("and its own screen", "rackdash-kiosk --key" in
              d.read("/etc/systemd/system/rackdash-kiosk.service"), False)
        check("and forward again", d.run("--rollback"), 0)
        check("with the settings of version 2", (d.ask(port).get("ok"), d.config()["ui"]["start_page"]),
              (True, "temps"))
        # The way back to version 1 does not end with the next update.
        check("a second update", d.run(), 0)
        check("version 1 is still there", (d.run("--version-1"), d.ask(port).get("generation")), (0, 1))
        check("again with its own settings", d.read("/etc/rackdash/config.json"), before)


def test_install_failed_update():
    print("installer: a version that does not run is replaced by the one before")
    with _device() as d, FakeServer(pve_answers(), tls=certificate(d.root, "pve")) as pve:
        port = 8403
        d.install_version_1(port, pve.url, kiosk=False)
        before = d.read("/etc/rackdash/config.json")
        for version, problem in (("9.0.1", "raise SystemExit(1)"), ("9.0.2", "time.sleep(600)")):
            broken = _broken_copy(d.root, version, problem)
            check(f"{problem}: the update reports failure",
                  d.run(source=broken, RACKDASH_HEALTH_WAIT="2"), 1)
            check("version 1 is running again", d.ask(port).get("generation"), 1)
            check("with its settings", d.read("/etc/rackdash/config.json"), before)
            check("the failed version was removed",
                  os.path.exists(d.path(f"/opt/rackdash/releases/{version}")), False)
        broken = _broken_copy(d.root, "9.0.3", "")
        open(os.path.join(broken, "rackdash", "config.py"), "a").write("\nraise SystemExit(3)\n")
        check("a version that does not even start is not switched to",
              (d.run(source=broken), d.ask(port).get("generation")), (1, 1))

        good = d.run()
        check("a good version", good, 0)
        first = d.link("current")
        d.run(source=_broken_copy(d.root, "9.0.4", "raise SystemExit(1)"), RACKDASH_HEALTH_WAIT="2")
        check("version 2 is kept in the same way", (d.link("current"), d.ask(port).get("version")),
              (first, first))
        check("the same version again gets its own folder", (d.run(), d.link("current"), d.link("previous")),
              (0, first + "-2", first))
        check("and back", (d.run("--rollback"), d.link("current")), (0, first))
        d.run(source=_broken_copy(d.root, "9.1.0", ""))
        check("only two versions are kept", sorted(os.listdir(d.path("/opt/rackdash/releases"))),
              sorted([first, "9.1.0"]))


def test_install_trial():
    print("installer: a trial next to the installed version")
    with _device() as d, FakeServer(pve_answers(), tls=certificate(d.root, "pve")) as pve:
        port, trial = 8404, 8405
        check("a trial needs something to try next to", (d.run("--trial"), "installed yet" in d.output),
              (1, True))
        d.install_version_1(port, pve.url)
        names = ("/etc/rackdash/config.json", "/etc/systemd/system/rackdash.service",
                 "/etc/systemd/system/rackdash-kiosk.service")
        before = [d.read(name) for name in names]
        check("not with a screen", (d.run("--trial", "--kiosk"), "screen" in d.output), (1, True))
        status = d.run("--trial", "--port", str(trial))
        check("installed", status, 0)
        if status:
            print(d.output)
            return
        check("both answer", (d.ask(port).get("generation"), d.ask(trial).get("ok")), (1, True))
        check("with a copy of the settings", (d.config("rackdash-trial")["ui"]["start_page"],
                                              d.config("rackdash-trial")["http"]["port"]), ("vms", trial))
        check("the installed version and the screen are untouched", [d.read(n) for n in names], before)
        check("no key for the screen was made", os.path.exists(d.path("/home/demo/.config")), False)
        log = d.read("/systemctl.log").splitlines()
        check("the screen was not restarted", [line for line in log if "kiosk" in line], [])
        check("the trial keeps its port in an update", (d.run("--trial"), d.ask(trial).get("ok")), (0, True))
        check("8081 is the usual port", "PORT=${PORT:-8081}" in open(os.path.join(ROOT, "install.sh")).read())
        check("removed", (d.run("--trial", script="uninstall.sh"), os.path.exists(d.path("/etc/rackdash-trial"))),
              (0, False))
        check("the installed version still answers", d.ask(port).get("generation"), 1)


DESKTOP = """[Desktop Entry]
Type=Application
Name=rackdash
Exec=chromium-browser --kiosk --app=http://127.0.0.1:8411/?kiosk=1 --noerrdialogs
"""


def test_install_desktop():
    print("installer: a touchscreen that the desktop starts")
    with _device() as d, FakeServer(pve_answers(), tls=certificate(d.root, "pve")) as pve:
        port, name = 8411, "/home/demo/.config/autostart/rackdash.desktop"
        d.install_version_1(port, pve.url, kiosk=False)
        os.makedirs(os.path.dirname(d.path(name)))
        open(d.path(name), "w").write(DESKTOP)
        os.chmod(d.path(name), 0o644)
        other = d.path("/home/demo/.config/autostart/other.desktop")
        open(other, "w").write("[Desktop Entry]\nExec=chromium http://192.0.2.1:8411/\n")
        check("updated", d.run(), 0)
        start = d.read(name)
        check("the launcher is in front of the browser",
              "Exec=/opt/rackdash/current/bin/rackdash-kiosk --key /home/demo/.config/rackdash-kiosk/screen.key"
              f" --port {port} -- /usr/bin/env chromium-browser --kiosk" in start)
        check("a restart is asked for", "sudo reboot" in d.output)
        check("the mode was kept", stat.S_IMODE(os.stat(d.path(name)).st_mode), 0o644)
        check("another browser is left alone", "rackdash-kiosk" in open(other).read(), False)
        path = d.path("/home/demo/.config/rackdash-kiosk/screen.key")
        key = open(path).read().strip()
        check("the key is private", stat.S_IMODE(os.stat(path).st_mode), 0o600)
        check("and is the one the program knows", guard.verify_key(
            key, AccessFile(d.path("/etc/rackdash/access.json")).extra_hashes()[0]))
        check("a second update", d.run(), 0)
        check("changes neither start nor key", (d.read(name), open(path).read().strip()), (start, key))
        check("and asks for no restart", "sudo reboot" in d.output, False)
        check("back to version 1", d.run("--version-1"), 0)
        check("its start is as it was", d.read(name), DESKTOP)
        check("and forward again", d.run("--rollback"), 0)
        check("with the launcher", d.read(name), start)
        check("removed", d.run(script="uninstall.sh"), 0)
        check("the start is as it was", d.read(name), DESKTOP)


def test_install_desktop_lines():
    print("installer: other ways a desktop starts the browser")
    key = "/home/demo/screen.key"
    for text in ("@chromium-browser --kiosk http://localhost:8080/?kiosk=1\n",
                 "sleep 5\n/usr/bin/chromium --kiosk \\\n  --app=http://127.0.0.1:8080/?kiosk=1 &\n",
                 'Exec=sh -c "sleep 9; chromium --app=http://127.0.0.1:8080/?kiosk=1"\n',
                 "[autostart]\nscreen = chromium --kiosk --app=http://127.0.0.1:8080/?kiosk=1\n"):
        linked = desktop.link(text, key, 8080)
        check("one launcher", linked.count("rackdash-kiosk --key"), 1)
        check("not a second one", desktop.link(linked, key, 8080), linked)
        check("a new port", "--port 8090 --" in desktop.link(linked, key, 8090))
        check("and back", desktop.unlink(linked), text)
    for text in ("# chromium --app=http://127.0.0.1:8080/\n", "chromium http://127.0.0.1:80801/\n",
                 "chromium http://127.0.0.1:3000/\n", "chromium\nxdg-open http://127.0.0.1:8080/\n"):
        check("left alone: " + text.strip()[:40].replace("\n", " "), desktop.link(text, key, 8080), text)


def test_install_scripts():
    print("installer: the scripts themselves")
    for name in ("install.sh", "uninstall.sh"):
        text = open(os.path.join(ROOT, name)).read()
        check(f"{name}: no owner is changed by name", re.findall(r"^\s*chown.*", text, re.M), [])
        check(f"{name}: can be read by bash",
              subprocess.run(["bash", "-n", os.path.join(ROOT, name)]).returncode, 0)
    text = open(os.path.join(ROOT, "install.sh")).read()
    inside = [line.strip() for line in text.splitlines()
              if re.search(r"\$DESTDIR\$CONFIG|KIOSK_HOME", line)
              and re.search(r"\b(cat|cp|mv|chmod|install|mkdir|rm)\b", line)
              and "as_service" not in line and "as_kiosk_user" not in line]
    check("root touches nothing by name in a folder of another user",
          inside, ['install -d -m 0750 "$DESTDIR$CONFIG_DIR"'])     # only below DESTDIR
