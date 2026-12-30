#!/usr/bin/env python3
"""Run rackdash against a simulated Proxmox host and fan controller.

Stands up two fake JSON APIs on loopback, points a throwaway config at them
and starts the daemon, so the whole dashboard can be built and checked on a
laptop with no Pi, no hypervisor and no screen attached.

The fakes are not static fixtures: CPU, memory and network wander, guests idle
and spike, and drive temperatures follow fan duty, so the dials and charts
actually move the way they will in the rack.

    python3 tools/devsim.py --port 8080    # then open http://127.0.0.1:8080/

Faults can be switched on, to see what the screen makes of them:

    --fail storage,disks     these questions are answered with an error
    --cut guests             these answers break off in the middle
    --stop-fan 2             this fan stands still although it has power
    --two-wire 3             this fan has no speed signal (default: 3)
    --fan-api 1              the fan program is a version 1

The names are those of the sources in /api/state: node, guests, storage, tasks,
network, history, disks, version and fan. While it runs, the same switches can
be changed with a PUT to /devsim on the port of the simulated Proxmox host:

    {"fail": ["fan"], "cut": [], "stopped": [2], "two_wire": [3], "api": 2}

Changes on the page need a key, as in the real program: "devsim-key". The
address http://127.0.0.1:8080/?kiosk=1#k=devsim-key unlocks the page at once.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rackdash import collector as collector_module  # noqa: E402
from rackdash import guard  # noqa: E402
from rackdash.access import AccessFile, path_for  # noqa: E402
from rackdash import config as config_module  # noqa: E402
from rackdash.__main__ import main  # noqa: E402

NODE = "pve"
GIB = 1024 ** 3
KEY = "devsim-key"

# The switches described above.
SWITCHES = {"fail": set(), "cut": set(), "stopped": set(), "two_wire": {3}, "api": 2, "no_limit": True}
STOPPED_SINCE: dict = {}


def set_switches(changes: dict) -> dict:
    for name in ("fail", "cut", "stopped", "two_wire"):
        if name in changes:
            SWITCHES[name] = set(changes[name])
    if "api" in changes:
        SWITCHES["api"] = int(changes["api"])
    SWITCHES["no_limit"] = changes.get("no_limit", True) is True
    for index in list(STOPPED_SINCE):
        if index not in SWITCHES["stopped"]:
            del STOPPED_SINCE[index]
    for index in SWITCHES["stopped"]:
        STOPPED_SINCE.setdefault(index, time.time())
    return {name: sorted(value) if isinstance(value, set) else value
            for name, value in SWITCHES.items()}


def answer(handler, name: str, payload, status: int = 200) -> None:
    """Send `payload`, or fail in the way that is switched on for `name`."""
    if name in SWITCHES["fail"]:
        payload, status = {"message": "simulated failure"}, 500
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.close_connection = True
    handler.wfile.write(body[:len(body) // 2] if name in SWITCHES["cut"] else body)

GUESTS = [
    {"vmid": 100, "name": "truenas", "type": "qemu", "cores": 4, "maxmem": 16 * GIB,
     "maxdisk": 64 * GIB, "load": 0.22, "status": "running"},
    {"vmid": 101, "name": "home-assistant", "type": "qemu", "cores": 2, "maxmem": 4 * GIB,
     "maxdisk": 32 * GIB, "load": 0.09, "status": "running"},
    {"vmid": 102, "name": "docker-host", "type": "qemu", "cores": 6, "maxmem": 24 * GIB,
     "maxdisk": 200 * GIB, "load": 0.41, "status": "running"},
    {"vmid": 103, "name": "windows-11", "type": "qemu", "cores": 4, "maxmem": 8 * GIB,
     "maxdisk": 128 * GIB, "load": 0.05, "status": "stopped"},
    {"vmid": 200, "name": "plex", "type": "lxc", "cores": 4, "maxmem": 8 * GIB,
     "maxdisk": 16 * GIB, "load": 0.55, "status": "running"},
    {"vmid": 201, "name": "nginx-proxy", "type": "lxc", "cores": 1, "maxmem": 1 * GIB,
     "maxdisk": 8 * GIB, "load": 0.03, "status": "running"},
    {"vmid": 202, "name": "pihole", "type": "lxc", "cores": 1, "maxmem": 1 * GIB,
     "maxdisk": 8 * GIB, "load": 0.04, "status": "running"},
    {"vmid": 203, "name": "unifi", "type": "lxc", "cores": 2, "maxmem": 2 * GIB,
     "maxdisk": 16 * GIB, "load": 0.12, "status": "running"},
    {"vmid": 204, "name": "backup-runner", "type": "lxc", "cores": 2, "maxmem": 2 * GIB,
     "maxdisk": 32 * GIB, "load": 0.02, "status": "stopped"},
]

FAN_CHANNELS = [
    {"index": 1, "name": "Drives", "sensors": ["arcconf:1:max"], "type": "PWM",
     "curve": [[35, 20], [40, 35], [45, 60], [50, 85], [55, 100]]},
    {"index": 2, "name": "Rear", "sensors": ["hwmon:coretemp:temp1"], "type": "PWM",
     "curve": [[30, 20], [45, 40], [60, 70], [75, 100]]},
    {"index": 3, "name": "Controller", "sensors": ["cpro:temp1"], "type": "DC (forced)",
     "curve": [[25, 35], [35, 50], [45, 80], [55, 100]]},
    {"index": 4, "name": "Fan 4", "sensors": [], "type": None},
    {"index": 5, "name": "Fan 5", "sensors": [], "type": None},
    {"index": 6, "name": "Fan 6", "sensors": [], "type": None},
]

SENSOR_CATALOG = [
    {"id": "cpro:temp1", "label": "Commander Pro · Probe 1", "source": "device", "kind": "other"},
    {"id": "cpro:temp2", "label": "Commander Pro · Probe 2", "source": "device", "kind": "other"},
    {"id": "hwmon:coretemp:temp1", "label": "CPU (Intel) · Package id 0", "source": "host", "kind": "processor"},
    {"id": "hwmon:coretemp:temp2", "label": "CPU (Intel) · Core 0", "source": "host", "kind": "processor"},
    {"id": "hwmon:acpitz:temp1", "label": "ACPI · temp1", "source": "host", "kind": "other"},
    {"id": "hwmon:nvme:temp1", "label": "NVMe · Composite", "source": "host", "kind": "nvme"},
    {"id": "arcconf:1:slot1", "label": "Disk · Slot 1 (/dev/sda)", "source": "storage", "kind": "drive"},
    {"id": "arcconf:1:slot2", "label": "Disk · Slot 2 (/dev/sdb)", "source": "storage", "kind": "drive"},
    {"id": "arcconf:1:max", "label": "Disk · Hottest drive", "source": "storage", "kind": "drive"},
]


def fan_rpm(index: int, duty: float) -> int:
    if index in SWITCHES["stopped"] or index in SWITCHES["two_wire"]:
        return 0
    return int(300 + duty * 16)


class World:
    """A hypervisor that wanders, so the dials and charts have something to do."""

    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.time() - 9 * 86400 - 4 * 3600
        self.load = 0.30
        self.cpu = 0.22
        self.mem_used = 38.0 * GIB
        self.mem_total = 128.0 * GIB
        self.net_in = 4.0e6
        self.net_out = 1.2e6
        self.counters = {str(g["vmid"]): {"in": random.uniform(1e8, 9e9),
                                          "out": random.uniform(1e8, 4e9)} for g in GUESTS}
        self.guest_cpu = {str(g["vmid"]): g["load"] for g in GUESTS}
        self.temps = {"cpu": 46.0, "probe1": 33.0, "probe2": 30.0, "nvme": 41.0,
                      "disk1": 41.0, "disk2": 43.0}
        self.duties = {1: 50.0, 2: 44.0, 3: 51.0}
        self.history: list = []          # one bucket a minute, like PVE's RRD
        self.fan_samples: list = []      # what corsair-fanctl's /api/history returns
        self._seed_fan_history()
        self.guest_history: dict = {str(g["vmid"]): [] for g in GUESTS}
        self._seed_history()

    def fan_temps(self) -> dict:
        return {
            "cpro:temp1": round(self.temps["probe1"], 1),
            "cpro:temp2": round(self.temps["probe2"], 1),
            "hwmon:coretemp:temp1": round(self.temps["cpu"], 1),
            "hwmon:coretemp:temp2": round(self.temps["cpu"] - 1.5, 1),
            "hwmon:acpitz:temp1": 27.8,
            "hwmon:nvme:temp1": round(self.temps["nvme"], 1),
            "arcconf:1:slot1": round(self.temps["disk1"], 1),
            "arcconf:1:slot2": round(self.temps["disk2"], 1),
            "arcconf:1:max": round(max(self.temps["disk1"], self.temps["disk2"]), 1),
        }

    def _fan_sample(self, stamp: float, temps: dict, duties: dict) -> dict:
        return {"t": stamp, "temps": temps,
                "rpm": {str(i): fan_rpm(i, d) for i, d in duties.items()},
                "duty": {str(i): round(d, 1) for i, d in duties.items()}}

    def _seed_fan_history(self):
        """Ten hours at 30 s, shaped like a real day: a warm afternoon, a
        backup job that heats the drives, and the fans chasing both."""
        now = time.time()
        for step in range(1200):
            stamp = now - (1200 - step) * 30
            phase = step / 1200 * math.pi * 2
            job = math.exp(-((step - 820) / 60.0) ** 2) * 9      # a backup at ~3h ago
            cpu = 44 + 8 * math.sin(phase * 1.3) + 3 * math.sin(phase * 7.1)
            disk = 41 + 3 * math.sin(phase * 0.8) + job
            probe = 27 + 4 * math.sin(phase * 0.9) + job * 0.4
            temps = {"cpro:temp1": round(probe, 1), "cpro:temp2": round(probe - 2.5, 1),
                     "hwmon:coretemp:temp1": round(cpu, 1),
                     "hwmon:coretemp:temp2": round(cpu - 1.5, 1),
                     "hwmon:acpitz:temp1": 27.8, "hwmon:nvme:temp1": round(cpu - 6, 1),
                     "arcconf:1:slot1": round(disk - 1, 1), "arcconf:1:slot2": round(disk, 1),
                     "arcconf:1:max": round(disk, 1)}
            duties = {1: _curve(disk, [(35, 20), (40, 35), (45, 60), (50, 85), (55, 100)]),
                      2: _curve(cpu, [(30, 20), (45, 40), (60, 70), (75, 100)]),
                      3: _curve(probe, [(25, 35), (35, 50), (45, 80), (55, 100)])}
            self.fan_samples.append(self._fan_sample(stamp, temps, duties))

    def rrd_for(self, timeframe: str) -> list:
        """Proxmox RRD rows for longer timeframes, 70 buckets like the real API."""
        if timeframe == "hour":
            return list(self.history)
        span = {"day": 86400, "week": 604800, "month": 2592000}.get(timeframe, 86400)
        step = span * 1.1 / 70
        now = time.time()
        rows = []
        for index in range(70):
            phase = index / 70 * math.pi * (6 if timeframe == "week" else 2)
            spike = math.exp(-((index - 48) / 3.0) ** 2) * 0.35
            cpu = max(0.03, 0.2 + 0.12 * math.sin(phase) + spike)
            rows.append({
                "time": int(now - (70 - index) * step), "cpu": cpu,
                "iowait": 0.01 + spike * 0.1, "loadavg": cpu * 6,
                "memtotal": self.mem_total,
                "memused": self.mem_total * (0.3 + 0.06 * math.sin(phase * 0.5) + spike * 0.2),
                "swaptotal": 8 * GIB, "swapused": 0.6 * GIB + spike * GIB,
                "netin": max(0.0, 4e6 + 3e6 * math.sin(phase * 1.7) + spike * 4e7),
                "netout": max(0.0, 1.2e6 + 8e5 * math.sin(phase * 1.1) + spike * 9e6),
                "diskread": 2e6 * abs(math.sin(phase)), "diskwrite": 3e6 * abs(math.cos(phase)),
            })
        return rows

    def _seed_history(self):
        now = time.time()
        for index in range(70):
            stamp = now - (70 - index) * 60
            phase = index / 70 * math.pi * 3
            self.history.append({
                "time": int(stamp),
                "cpu": max(0.02, 0.22 + 0.16 * math.sin(phase) + random.uniform(-.03, .03)),
                "iowait": max(0.0, 0.02 + 0.02 * math.sin(phase * 1.7)),
                "memtotal": self.mem_total,
                "memused": self.mem_total * (0.28 + 0.05 * math.sin(phase * 0.7)),
                "swaptotal": 8 * GIB, "swapused": 0.6 * GIB, "loadavg": 1.5,
                "netin": max(0.0, 4.0e6 + 3.4e6 * math.sin(phase * 1.3) + random.uniform(-6e5, 6e5)),
                "netout": max(0.0, 1.2e6 + 9e5 * math.sin(phase * 0.9) + random.uniform(-2e5, 2e5)),
                "diskread": max(0.0, 2.0e6 * abs(math.sin(phase * 2.1))),
                "diskwrite": max(0.0, 3.0e6 * abs(math.sin(phase * 1.1))),
            })
            for guest in GUESTS:
                key = str(guest["vmid"])
                running = guest["status"] == "running"
                self.guest_history[key].append({
                    "time": int(stamp),
                    "cpu": max(0.0, guest["load"] * (0.6 + 0.8 * abs(math.sin(phase + guest["vmid"]))))
                           if running else 0.0,
                    "maxmem": guest["maxmem"],
                    "mem": guest["maxmem"] * (0.35 + 0.3 * abs(math.sin(phase * 0.8 + guest["vmid"])))
                           if running else 0.0,
                    "netin": max(0.0, 8e5 * abs(math.sin(phase * 1.4 + guest["vmid"]))) if running else 0.0,
                    "netout": max(0.0, 4e5 * abs(math.sin(phase * 1.1 + guest["vmid"]))) if running else 0.0,
                    "diskread": max(0.0, 3e5 * abs(math.sin(phase * 2.0))) if running else 0.0,
                    "diskwrite": max(0.0, 5e5 * abs(math.sin(phase * 1.6))) if running else 0.0,
                })

    def tick(self, dt: float):
        with self.lock:
            self.load = min(1.0, max(0.05, self.load + random.uniform(-0.05, 0.05)))
            self.cpu += (self.load - self.cpu) * 0.25
            target_mem = self.mem_total * (0.26 + 0.18 * self.load)
            self.mem_used += (target_mem - self.mem_used) * 0.05
            self.net_in += (self.load * 2.2e7 - self.net_in) * 0.15 + random.uniform(-3e5, 3e5)
            self.net_out += (self.load * 6.0e6 - self.net_out) * 0.15 + random.uniform(-1e5, 1e5)
            self.net_in = max(2e5, self.net_in)
            self.net_out = max(1e5, self.net_out)

            for guest in GUESTS:
                key = str(guest["vmid"])
                if guest["status"] != "running":
                    self.guest_cpu[key] = 0.0
                    continue
                target = guest["load"] * (0.5 + 1.4 * self.load)
                self.guest_cpu[key] += (target - self.guest_cpu[key]) * 0.2
                self.counters[key]["in"] += max(0.0, self.guest_cpu[key] * 9e5 * dt)
                self.counters[key]["out"] += max(0.0, self.guest_cpu[key] * 4e5 * dt)

            # Temperatures chase load, and the drives chase fan duty, so the
            # thermal dials respond to what the fan app is doing.
            airflow = sum(self.duties.values()) / (len(self.duties) * 100.0)
            self.temps["cpu"] += ((34 + 46 * self.cpu) - self.temps["cpu"]) * 0.1
            self.temps["probe1"] += ((24 + 16 * self.load - 6 * airflow) - self.temps["probe1"]) * 0.08
            self.temps["probe2"] += ((22 + 12 * self.load - 5 * airflow) - self.temps["probe2"]) * 0.08
            self.temps["nvme"] += ((33 + 22 * self.cpu) - self.temps["nvme"]) * 0.09
            self.temps["disk1"] += ((44 + 9 * self.load - 11 * airflow) - self.temps["disk1"]) * 0.05
            self.temps["disk2"] += ((46 + 9 * self.load - 11 * airflow) - self.temps["disk2"]) * 0.05

            hottest = max(self.temps["disk1"], self.temps["disk2"])
            self.duties[1] = _curve(hottest, [(35, 20), (40, 35), (45, 60), (50, 85), (55, 100)])
            self.duties[2] = _curve(self.temps["cpu"], [(30, 20), (45, 40), (60, 70), (75, 100)])
            self.duties[3] = _curve(self.temps["probe1"], [(25, 35), (35, 50), (45, 80), (55, 100)])
            for index, setting in FAN_SETTINGS.items():
                manual = OVERRIDES.get(index)
                if manual and manual["until"] and manual["until"] <= time.time():
                    OVERRIDES.pop(index)
                    manual = None
                if index not in self.duties:
                    continue
                if manual:
                    self.duties[index] = float(manual["duty"])
                elif setting["mode"] == "fixed":
                    self.duties[index] = float(setting["fixed_duty"])

            now = time.time()
            if not self.fan_samples or now - self.fan_samples[-1]["t"] >= 2:
                self.fan_samples.append(self._fan_sample(now, self.fan_temps(), dict(self.duties)))
                cutoff = now - 36000
                while self.fan_samples and self.fan_samples[0]["t"] < cutoff:
                    self.fan_samples.pop(0)
            if not self.history or now - self.history[-1]["time"] >= 60:
                self.history.append({
                    "time": int(now), "cpu": self.cpu, "iowait": 0.02 * self.load,
                    "memtotal": self.mem_total, "memused": self.mem_used,
                    "swaptotal": 8 * GIB, "swapused": 0.6 * GIB, "loadavg": self.load * 6,
                    "netin": self.net_in, "netout": self.net_out,
                    "diskread": 1.5e6 * self.load, "diskwrite": 2.2e6 * self.load,
                })
                self.history = self.history[-70:]
                for guest in GUESTS:
                    key = str(guest["vmid"])
                    self.guest_history[key].append({
                        "time": int(now), "cpu": self.guest_cpu[key],
                        "maxmem": guest["maxmem"],
                        "mem": guest["maxmem"] * (0.35 + 0.25 * self.guest_cpu[key]),
                        "netin": self.guest_cpu[key] * 9e5,
                        "netout": self.guest_cpu[key] * 4e5,
                        "diskread": self.guest_cpu[key] * 3e5,
                        "diskwrite": self.guest_cpu[key] * 5e5,
                    })
                    self.guest_history[key] = self.guest_history[key][-70:]

    # -- payloads ---------------------------------------------------------

    def node_status(self) -> dict:
        with self.lock:
            return {
                "cpu": round(self.cpu, 4),
                "cpuinfo": {"cpus": 24, "model": "Demo CPU, 12 cores",
                            "mhz": "2100.000", "sockets": 1},
                "memory": {"total": int(self.mem_total), "used": int(self.mem_used),
                           "free": int(self.mem_total - self.mem_used)},
                "swap": {"total": 8 * GIB, "used": int(0.6 * GIB), "free": int(7.4 * GIB)},
                "rootfs": {"total": 100 * GIB, "used": int(31.4 * GIB),
                           "avail": int(68.6 * GIB)},
                "loadavg": [f"{self.load * 6:.2f}", f"{self.load * 5.4:.2f}", f"{self.load * 5:.2f}"],
                "uptime": int(time.time() - self.started),
                "kversion": "Linux 6.8.12-4-pve #1 SMP PREEMPT_DYNAMIC PVE",
                "pveversion": "pve-manager/8.2.4/faa83925c9641325",
                "wait": 0.02 * self.load,
            }

    def guest_status(self, guest: dict) -> dict:
        key = str(guest["vmid"])
        with self.lock:
            running = guest["status"] == "running"
            cpu = self.guest_cpu[key] if running else 0.0
            return {
                "name": guest["name"], "status": guest["status"],
                "cpu": round(cpu, 4), "cpus": guest["cores"],
                "maxmem": guest["maxmem"],
                "mem": int(guest["maxmem"] * (0.35 + 0.25 * cpu)) if running else 0,
                "maxdisk": guest["maxdisk"],
                # A QEMU guest with no agent reports 0 here, which the UI calls out.
                "disk": int(guest["maxdisk"] * 0.42) if guest["type"] == "lxc" else 0,
                "netin": int(self.counters[key]["in"]), "netout": int(self.counters[key]["out"]),
                "diskread": int(cpu * 4e8), "diskwrite": int(cpu * 6e8),
                "uptime": int(time.time() - self.started - guest["vmid"] * 97) if running else 0,
                "ha": {"managed": 0},
            }


def _curve(temp: float, points: list) -> float:
    if temp <= points[0][0]:
        return float(points[0][1])
    if temp >= points[-1][0]:
        return float(points[-1][1])
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        if x1 <= temp <= x2:
            return y1 + (temp - x1) / (x2 - x1) * (y2 - y1)
    return float(points[-1][1])


WORLD = World()


class FakeHostStats:
    """Stands in for the Pi's sysfs, so the header readouts can be seen on a
    development machine that has no thermal zone or V3D at all."""

    def __init__(self):
        self.model = "Raspberry Pi 5 Model B Rev 1.0 (simulated)"
        self._temp = 47.0
        self._cpu = 9.0
        self._gpu = 4.0

    def read(self) -> dict:
        self._temp += random.uniform(-0.8, 0.8)
        self._temp = min(74.0, max(38.0, self._temp))
        self._cpu = min(100.0, max(2.0, self._cpu + random.uniform(-4, 5)))
        self._gpu = min(100.0, max(0.0, self._gpu + random.uniform(-3, 4)))
        return {"model": self.model, "temp": round(self._temp, 1),
                "cpu": round(self._cpu, 1), "gpu": round(self._gpu, 1),
                "gpu_unit": "%", "gpu_source": "v3d stats", "t": time.time()}


class FakeProxmox(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _json(self, data, status=200):
        route = [p for p in urlparse(self.path).path.split("/") if p][2:]
        names = {("status",): "node", ("rrddata",): "history", ("netstat",): "network",
                 ("disks", "list"): "disks", ("storage",): "storage", ("tasks",): "tasks"}
        name = {("version",): "version", ("nodes",): "node",
                ("cluster", "resources"): "guests"}.get(tuple(route)) \
            or names.get(tuple(route[2:]), "")
        answer(self, name, {"data": data}, status)

    def do_PUT(self):
        """The switches, for the page tests."""
        if urlparse(self.path).path != "/devsim":
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        answer(self, "", set_switches(body))

    def do_GET(self):
        if not self.headers.get("Authorization", "").startswith("PVEAPIToken="):
            self._json({"message": "no ticket"}, 401)
            return
        path = urlparse(self.path).path
        parts = [p for p in path.split("/") if p]
        # /api2/json/...
        route = parts[2:]

        if route == ["version"]:
            self._json({"release": "8.2", "version": "8.2.4", "repoid": "faa83925c9641325"})
            return
        if route == ["nodes"]:
            self._json([{"node": NODE, "status": "online", "type": "node"}])
            return
        if route == ["cluster", "resources"]:
            self._json([{
                "type": g["type"], "vmid": g["vmid"], "name": g["name"], "node": NODE,
                "status": g["status"], "maxcpu": g["cores"], "maxmem": g["maxmem"],
                "cpu": WORLD.guest_cpu[str(g["vmid"])] if g["status"] == "running" else 0,
                "mem": int(g["maxmem"] * 0.4) if g["status"] == "running" else 0,
                "maxdisk": g["maxdisk"], "uptime": 800000 if g["status"] == "running" else 0,
            } for g in GUESTS])
            return

        if route[:2] == ["nodes", NODE]:
            tail = route[2:]
            if tail == ["status"]:
                self._json(WORLD.node_status()); return
            if tail == ["rrddata"]:
                timeframe = parse_qs(urlparse(self.path).query).get("timeframe", ["hour"])[0]
                with WORLD.lock:
                    self._json(WORLD.rrd_for(timeframe)); return
            if tail == ["storage"]:
                self._json([
                    {"storage": "local", "type": "dir", "active": 1, "total": 100 * GIB,
                     "used": int(31.4 * GIB), "content": "iso,vztmpl,backup"},
                    {"storage": "local-lvm", "type": "lvmthin", "active": 1, "total": 1800 * GIB,
                     "used": int(902 * GIB), "content": "images,rootdir"},
                    {"storage": "tank-nvme", "type": "zfspool", "active": 1, "total": 3600 * GIB,
                     "used": int(1210 * GIB), "content": "images,rootdir"},
                    {"storage": "backup-nas", "type": "nfs", "active": 1, "total": 16000 * GIB,
                     "used": int(11400 * GIB), "content": "backup"},
                ]); return
            if tail == ["tasks"]:
                now = int(time.time())
                self._json([
                    {"type": "vzdump", "id": "200", "user": "root@pam",
                     "starttime": now - 1800, "endtime": now - 1500, "status": "OK"},
                    {"type": "qmstart", "id": "102", "user": "root@pam",
                     "starttime": now - 5400, "endtime": now - 5390, "status": "OK"},
                    {"type": "vzdump", "id": "103", "user": "root@pam",
                     "starttime": now - 9000, "endtime": now - 8700,
                     "status": "command 'lvcreate' failed"},
                    {"type": "pveupdate", "id": "", "user": "root@pam",
                     "starttime": now - 14400, "endtime": now - 14390, "status": "OK"},
                ]); return
            if tail == ["netstat"]:
                with WORLD.lock:
                    self._json([{"vmid": vmid, "dev": "net0", "in": int(c["in"]),
                                 "out": int(c["out"])} for vmid, c in WORLD.counters.items()])
                return
            if tail == ["disks", "list"]:
                self._json([
                    {"devpath": "/dev/sda", "model": "Demo SAS SSD 800", "serial": "S1",
                     "size": 800 * GIB, "type": "ssd", "health": "PASSED", "wearout": 63},
                    {"devpath": "/dev/sdb", "model": "Demo SAS SSD 800", "serial": "S2",
                     "size": 800 * GIB, "type": "ssd", "health": "PASSED", "wearout": 71},
                    {"devpath": "/dev/nvme0n1", "model": "Demo NVMe SSD 2T", "serial": "N1",
                     "size": 2000 * GIB, "type": "nvme", "health": "PASSED", "wearout": 94},
                ]); return
            if len(tail) >= 3 and tail[0] in ("qemu", "lxc"):
                vmid = int(tail[1])
                guest = next((g for g in GUESTS if g["vmid"] == vmid), None)
                if guest is None:
                    self._json({"message": "no such guest"}, 500); return
                if tail[2:] == ["status", "current"]:
                    self._json(WORLD.guest_status(guest)); return
                if tail[2:] == ["rrddata"]:
                    with WORLD.lock:
                        self._json(list(WORLD.guest_history[str(vmid)])); return

        self._json({"message": f"no handler for {path}"}, 501)


# Per-fan mode and fixed duty, changed by POST /api/fan/<n> like the real app.
OVERRIDES: dict = {}                       # fan -> {"duty", "until"}, version 2 only
FAN_SETTINGS = {f["index"]: {"mode": os.environ.get("DEVSIM_FAN_MODE")
                             or ("curve" if f["sensors"] else "off"), "fixed_duty": 50}
                for f in FAN_CHANNELS}


class FakeFanctl(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, payload, status=200):
        answer(self, "fan", payload, status)

    def do_POST(self):
        parts = urlparse(self.path).path.strip("/").split("/")
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        override = len(parts) == 4 and parts[3] == "override" and SWITCHES["api"] >= 2
        if parts[:2] != ["api", "fan"] or not parts[2:3] or not parts[2].isdigit() \
                or int(parts[2]) not in FAN_SETTINGS or not (override or len(parts) == 3):
            self._send({"error": "Not found."}, 404)
            return
        if SWITCHES["api"] >= 2 and self.headers.get("Authorization") != f"Bearer {KEY}":
            self._send({"error": "This change needs the key."}, 401)
            return
        index = int(parts[2])
        with WORLD.lock:
            setting = FAN_SETTINGS[index]
            if override:
                old = OVERRIDES.pop(index, None)
                if body.get("keep"):
                    OVERRIDES[index] = {**old, "duty": body["duty"]}
                elif not body.get("clear"):
                    seconds = None if body.get("permanent") else body["seconds"]
                    OVERRIDES[index] = {"duty": body["duty"], "seconds": seconds,
                                        "until": time.time() + seconds if seconds else None}
            else:
                if body.get("mode") in ("curve", "fixed", "off"):
                    setting["mode"] = body["mode"]
                if isinstance(body.get("fixed_duty"), (int, float)):
                    setting["fixed_duty"] = int(body["fixed_duty"])
        self._send({"ok": True})

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/history":
            # Same contract as corsair-fanctl: samples since `since`, decimated
            # to at most `points`, newest always kept.
            query = parse_qs(urlparse(self.path).query)
            since = float(query.get("since", ["0"])[0] or 0)
            points = int(query.get("points", ["600"])[0] or 600)
            with WORLD.lock:
                picked = [s for s in WORLD.fan_samples if s["t"] >= since]
            if len(picked) > points:
                stride = len(picked) / points
                last = picked[-1]
                picked = [picked[int(i * stride)] for i in range(points)]
                picked[-1] = last
            self._send({"samples": picked})
            return
        if path != "/api/state":
            self._send({"error": "Not found."}, 404)
            return
        with WORLD.lock:
            temps = WORLD.fan_temps()
            duties = dict(WORLD.duties)

        payload = {
            "version": "1.7.1", "connected": True, "error": None, "warning": None,
            "time": time.time(), "temps": temps,
            "volts": {"+12V": 12.1, "+5V": 5.04, "+3.3V": 3.31},
            "device": {"backend": "hwmon", "device": "Corsair Commander Pro",
                       "fans": [{"index": f["index"], "connected": f["type"] is not None,
                                 "type": f["type"], "note": None} for f in FAN_CHANNELS],
                       "probes": [{"index": i, "connected": i <= 2} for i in range(1, 5)]},
            "fans": [{"index": f["index"],
                      "duty": round(duties.get(f["index"], 0.0), 1),
                      "target": round(duties.get(f["index"], 0.0), 1),
                      "rpm": (fan_rpm(f["index"], duties.get(f["index"], 0.0))
                              if f["type"] else None),
                      "control_temp": temps.get(f["sensors"][0]) if f["sensors"] else None,
                      "override": f["index"] in OVERRIDES,
                      "reason": (FAN_SETTINGS[f["index"]]["mode"] if FAN_SETTINGS[f["index"]]["mode"] != "curve"
                                 else "curve" if f["sensors"] else "no-sensors")}
                     for f in FAN_CHANNELS],
            "sensors": SENSOR_CATALOG,
            "storage": {"enabled": True, "error": None, "stale": False,
                        "command": "/usr/Arcconf/arcconf", "age": 12.0,
                        "drives": [
                            {"slot": 1, "path": "/dev/sda", "model": "Demo SAS SSD 800",
                             "serial": "S1", "temperature": temps["arcconf:1:slot1"],
                             "temperature_max": 48, "temperature_threshold": 74,
                             "usage_remaining": 63, "power_on_hours": 43822,
                             "smart_warning": False},
                            {"slot": 2, "path": "/dev/sdb", "model": "Demo SAS SSD 800",
                             "serial": "S2", "temperature": temps["arcconf:1:slot2"],
                             "temperature_max": 49, "temperature_threshold": 74,
                             "usage_remaining": 71, "power_on_hours": 43818,
                             "smart_warning": False},
                        ]},
            # A 10G NIC in use and a 1G one with no cable.
            "nics": [{"name": "eno1", "up": False, "speed_mbit": None, "state": "down"},
                     {"name": "enp1s0f0", "up": True, "speed_mbit": 10000, "state": "up"}],
            "config": {
                "fans": [{"index": f["index"], "name": f["name"], "enabled": True,
                          "mode": FAN_SETTINGS[f["index"]]["mode"],
                          "sensors": f["sensors"], "mix": "max",
                          "curve": f.get("curve") or [[30, 20], [70, 100]],
                          "min_duty": 20, "max_duty": 100,
                          "fixed_duty": FAN_SETTINGS[f["index"]]["fixed_duty"],
                          "stop_below": None} for f in FAN_CHANNELS],
                "http": {"bind": "0.0.0.0", "port": 8899, "auth_token": None},
                # Graphed for interest only, driving no fan: these belong on
                # the Temps page but not, by default, on the Overview.
                "ui": {"chart_sensors": ["hwmon:nvme:temp1", "hwmon:acpitz:temp1"]},
            },
        }
        if SWITCHES["api"] >= 2:
            names = {f["index"]: f["name"] for f in FAN_CHANNELS}
            payload.update({
                "api": SWITCHES["api"], "version": "2.0.0", "loop_age": 0.5, "revision": "devsim",
                "limits": {
                    "drive": {"name": "Drives", "warn": 60, "full": 66, "reported": 74},
                    "processor": {"name": "Processor", "warn": 85, "full": 88, "reported": 100},
                    "nvme": {"name": "NVMe drives", "warn": 70, "full": 77, "reported": 85},
                    "other": {"name": "Other sensors", "warn": 75, "full": 85, "reported": None}},
                "alarms": [{"id": f"fan-{i}-stopped", "level": "bad", "since": since, "fan": i,
                            "text": f"{names[i]} has stopped"}
                           for i, since in sorted(STOPPED_SINCE.items()) if i in names]})
            for fan in payload["fans"]:
                index = fan["index"]
                fan.update({"connected": fan["rpm"] is not None,
                            "two_wire": index in SWITCHES["two_wire"],
                            "stopped": index in SWITCHES["stopped"], "missing": [],
                            "until": (OVERRIDES.get(index) or {}).get("until")})
                if SWITCHES["no_limit"]:       # version 2.1 and later
                    by_hand = OVERRIDES.get(index)
                    fan.update({"manual_seconds": by_hand and by_hand["seconds"],
                                "permanent": bool(by_hand) and by_hand["until"] is None})
        self._send(payload)


class Server(ThreadingHTTPServer):
    request_queue_size = 64                # the dashboard asks everything at the same time


def serve(handler, port: int) -> ThreadingHTTPServer:
    server = Server(("127.0.0.1", port), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def simulate(stop: threading.Event) -> None:
    last = time.monotonic()
    while not stop.is_set():
        now = time.monotonic()
        WORLD.tick(min(now - last, 5.0))
        last = now
        stop.wait(1.0)


def run() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080, help="dashboard port")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--tls-port", type=int, help="its encrypted address (default: port + 100)")
    parser.add_argument("--pve-port", type=int, default=18006)
    parser.add_argument("--fan-port", type=int, default=18899)
    parser.add_argument("--config", default=None)
    parser.add_argument("--log-level", default="info")
    names = lambda text: [part for part in text.split(",") if part]
    numbers = lambda text: [int(part) for part in names(text)]
    parser.add_argument("--fail", type=names, default=[], metavar="SOURCE[,...]")
    parser.add_argument("--cut", type=names, default=[], metavar="SOURCE[,...]")
    parser.add_argument("--stop-fan", type=numbers, default=[], metavar="N[,...]")
    parser.add_argument("--two-wire", type=numbers, default=[3], metavar="N[,...]")
    parser.add_argument("--fan-api", type=int, default=2, help="1, 2, or a higher unknown one")
    args = parser.parse_args()
    set_switches({"fail": args.fail, "cut": args.cut, "stopped": args.stop_fan,
                  "two_wire": args.two_wire, "api": args.fan_api})

    serve(FakeProxmox, args.pve_port)
    serve(FakeFanctl, args.fan_port)
    print(f"fake Proxmox on http://127.0.0.1:{args.pve_port}", flush=True)
    print(f"fake fanctl  on http://127.0.0.1:{args.fan_port}", flush=True)

    # The dashboard reads the real machine's vitals; on a laptop there is
    # nothing to read, so swap in a fake to exercise the header readouts.
    collector_module.HostStats = FakeHostStats
    collector_module.FAULT_GRACE = 1.0     # nobody wants to wait for a simulated fault

    stop = threading.Event()
    threading.Thread(target=simulate, args=(stop,), daemon=True).start()

    config_path = args.config or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "devsim-config.json")
    # Credentials cannot be set over the API, so seed them in the file exactly
    # the way a real operator would.
    seeded = config_module.default_config()
    try:
        seeded = config_module.load(config_path)
    except (OSError, config_module.Damaged):
        pass
    seeded["proxmox"].update({
        "host": f"http://127.0.0.1:{args.pve_port}", "node": NODE,
        "token_id": "root@pam!rackdash", "token_secret": "simulated-secret",
        "verify_tls": False,
    })
    seeded["fanctl"].update({"enabled": True, "url": f"http://127.0.0.1:{args.fan_port}",
                             "token": KEY})
    config_module.save(config_path, seeded)
    AccessFile(path_for(config_path)).set_key_hash(guard.hash_key(KEY))

    try:
        with tempfile.TemporaryDirectory() as state:
            os.environ["STATE_DIRECTORY"] = state
            return main(["--config", config_path, "--bind", args.bind, "--port", str(args.port),
                         "--tls-port", str(args.tls_port or args.port + 100),
                         "--log-level", args.log_level])
    finally:
        stop.set()


if __name__ == "__main__":
    sys.exit(run())
