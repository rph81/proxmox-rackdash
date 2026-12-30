"""Reads every source and builds the picture the browser draws.

Each question has its own thread (see `sources.py`), because the answers have
very different costs and none may hold up another.  The HTTP threads only ever
read what is already here; the few views that are fetched on demand (one guest,
longer history) are cached for as long as they stay useful.

Nothing here retries aggressively.  A dashboard that hammers a struggling
hypervisor makes the problem worse.
"""

from __future__ import annotations

import logging
import threading
import time

from . import __version__, config as config_module, fanctl as fanctl_module, proxmox
from .access import AccessFile, path_for
from .history import Series
from .host import HostStats
from .settings import Settings, revision_of
from .sources import Source, overall

LOG = logging.getLogger("rackdash.collector")

LIVE_SECONDS = 300.0        # how much live detail the sparklines keep
FAULT_GRACE = 20.0      # old values are a fault only when a second attempt failed too
RRD_REFRESH = 60.0          # Proxmox RRD only advances once a minute
# How long a detail view's history may be reused. Longer timeframes have
# coarser buckets that advance less often, so they are fetched less often.
RRD_TTL = {"hour": 60.0, "day": 300.0, "week": 1800.0, "month": 3600.0}
GUEST_TTL = 2.0
FAN_HISTORY_TTL = 4.0       # a held-open chart polls this; keep the fan program calm
FAN_HISTORY_MAX_RANGE = 36000   # ten hours, the longest the Temps picker offers
SLOW_REFRESH = 15.0         # guests, storage, tasks: cheap but not per-tick
DISK_REFRESH = 300.0        # physical disks change even less often
VERSION_REFRESH = 3600.0    # an update of Proxmox should show without a restart
NIC_SECONDS = 60.0          # network cards missing this long from the answers are old

EMPTY_TEMPS = {"api": None, "notice": None, "connected": False, "version": "", "sensors": [],
               "fans": [], "count": fanctl_module.count_fans([]), "alarms": [], "limits": {},
               "storage": {"enabled": False, "drives": []}, "nics": None}


class _Cache:
    """A few answers kept for a short time. Safe to use from any thread."""

    def __init__(self, limit: int):
        self._limit = limit
        self._lock = threading.Lock()
        self._items: dict = {}

    def get(self, key, seconds: float):
        with self._lock:
            item = self._items.get(key)
        return item[1] if item and time.monotonic() - item[0] < seconds else None

    def put(self, key, value) -> None:
        with self._lock:
            self._items[key] = (time.monotonic(), value)
            while len(self._items) > self._limit:
                self._items.pop(min(self._items, key=lambda k: self._items[k][0]))

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


class Collector:
    def __init__(self, config_path: str, read_only: bool = False):
        self.settings = Settings(config_path, read_only)
        self.access = AccessFile(path_for(config_path))

        self._started = time.monotonic()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._threads: list = []
        self._changing = threading.Lock()    # one settings change at a time

        self._node = ""
        self._node_doubtful = False
        self._pve = self._make_proxmox(self.config)
        self._fanctl = self._make_fanctl(self.config)

        self._netstat: tuple | None = None   # (when, cumulative bytes by guest)
        self._message = ("", 0.0)            # what version 1 of the fan program complains about
        self._nics: tuple | None = None      # (when, network cards last reported)
        self._guest_cache = _Cache(64)
        self._rrd_cache = _Cache(8)
        self._fan_history_cache = _Cache(16)

        # The vitals of this device are local reads, so they keep working even
        # when nothing on the network answers.
        self._host = HostStats()
        self._live = Series(LIVE_SECONDS, self.config["proxmox"]["interval"])
        self._temp_live = Series(LIVE_SECONDS, self.config["fanctl"]["interval"])
        self.sources = {source.name: source for source in self._make_sources()}

    @property
    def config(self) -> dict:
        return self.settings.config

    # ------------------------------------------------------------------
    # construction from the settings
    # ------------------------------------------------------------------

    def _make_proxmox(self, config: dict) -> proxmox.Proxmox:
        cfg = config["proxmox"]
        return proxmox.Proxmox(cfg["host"], cfg["token_id"], cfg["token_secret"],
                               verify_tls=cfg["verify_tls"], timeout=cfg["timeout"],
                               fingerprint=lambda: self.access.fingerprint(cfg["host"]))

    def _make_fanctl(self, config: dict) -> fanctl_module.Fanctl:
        cfg = config["fanctl"]
        return fanctl_module.Fanctl(cfg["url"], cfg["token"], timeout=cfg["timeout"],
                                    pin=lambda: self.access.fingerprint(cfg["url"], "fanctl"))

    def _make_sources(self) -> list:
        pve_interval = lambda: self.config["proxmox"]["interval"]     # noqa: E731
        fan_interval = lambda: self.config["fanctl"]["interval"]      # noqa: E731
        # At most three requests in one attempt, each with a deadline of its own.
        pve_busy = lambda: 12 * self.config["proxmox"]["timeout"] + 30    # noqa: E731
        fan_busy = lambda: 12 * self.config["fanctl"]["timeout"] + 30     # noqa: E731

        def pve(name, label, fetch, interval, essential=False):
            return Source(name, label, fetch, interval, "proxmox", pve_busy, essential)

        return [
            pve("node", "Server", self._fetch_node, pve_interval, essential=True),
            pve("guests", "Machines", self._fetch_guests, SLOW_REFRESH),
            pve("storage", "Storage", self._fetch_storage, SLOW_REFRESH),
            pve("tasks", "Tasks", self._fetch_tasks, SLOW_REFRESH),
            pve("network", "Network traffic", self._fetch_network, SLOW_REFRESH),
            pve("history", "Server history", self._fetch_history, RRD_REFRESH),
            pve("disks", "Drives", self._fetch_disks, DISK_REFRESH),
            pve("version", "Proxmox version", self._fetch_version, VERSION_REFRESH),
            Source("fan", "Fan program", self._fetch_fan, fan_interval, "fan", fan_busy,
                   essential=True, enabled=self._fan_enabled),
            # Not a question of its own: the fan program reports the network
            # cards with everything else, but may stop doing so on its own.
            Source("nics", "Network cards", self._fetch_nics, fan_interval, "fan", fan_busy,
                   enabled=lambda: self._fan_enabled() and self._nics is not None),
            Source("device", "This device", self._host.read, pve_interval, "local"),
        ]

    def _fan_enabled(self) -> bool:
        cfg = self.config["fanctl"]
        return bool(cfg["enabled"] and cfg["url"])

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        for source in self.sources.values():
            thread = threading.Thread(target=source.run, args=(self._stop,),
                                      name=f"read-{source.name}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()
        self.refresh()
        deadline = time.monotonic() + 5.0
        for thread in self._threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def refresh(self) -> None:
        for source in self.sources.values():
            source.wake.set()

    def problem(self) -> str | None:
        """Why this program itself is not working properly, or None.

        A server that does not answer is no reason: a restart would not help.
        """
        if self._stop.is_set():
            return "stopping"
        if not self._threads:
            return "the readers have not started"
        for source, thread in zip(self.sources.values(), self._threads):
            if not thread.is_alive() or source.stuck:
                return f"the reader for {source.name} has stopped"
        return None

    # ------------------------------------------------------------------
    # one question each
    # ------------------------------------------------------------------

    def _client(self) -> tuple:
        """The Proxmox client and the node to ask about."""
        with self._lock:
            client, node = self._pve, self._node
            preferred = self.config["proxmox"]["node"]
        if not client.configured:
            raise proxmox.ProxmoxError("Proxmox is not set up yet. See the installation guide")
        if not node:
            try:
                node = client.pick_node(preferred)
            except proxmox.ProxmoxError:
                if not preferred:
                    raise
                return client, preferred     # the list failed; the name may still be right
            with self._lock:
                if client is self._pve:
                    self._node = node
        return client, node

    def _fetch_node(self) -> dict:
        client, node = self._client()
        if self._node_doubtful:              # it failed last time: renamed or replaced?
            try:
                node = client.pick_node(self.config["proxmox"]["node"])
            except proxmox.ProxmoxError:
                pass                         # then the question below decides
            with self._lock:
                if client is self._pve:
                    self._node = node
        self._node_doubtful = True
        status = proxmox.shape_status(client.node_status(node))
        self._node_doubtful = False
        status["node"] = node
        network = self._network_rates()
        self._live.append({
            "cpu": round(status["cpu"], 2),
            "memory": round(status["memory"]["percent"], 2),
            "disk": round(status["disk"]["percent"], 2),
            "netin": network[0],
            "netout": network[1],
        })
        return status

    def _fetch_guests(self) -> list:
        client, node = self._client()
        return proxmox.shape_guests(client.resources(), node)

    def _fetch_storage(self) -> list:
        client, node = self._client()
        return proxmox.shape_storage(client.storage(node))

    def _fetch_tasks(self) -> list:
        client, node = self._client()
        return proxmox.shape_tasks(client.tasks(node))

    def _fetch_history(self) -> dict:
        client, node = self._client()
        return proxmox.shape_rrd(client.node_rrd(node))

    def _fetch_disks(self) -> list:
        client, node = self._client()
        return proxmox.shape_disks(client.disks(node))

    def _fetch_version(self) -> dict:
        return self._client()[0].version()

    def _fetch_network(self) -> list:
        """Turn the cumulative counters of the guests into live rates."""
        client, node = self._client()
        sample, now = proxmox.shape_netstat(client.netstat(node)), time.monotonic()
        with self._lock:
            before, self._netstat = self._netstat, (now, sample)
        # The first sample has nothing to compare with; rates start with the
        # second.
        if before is None or now <= before[0]:
            return self.sources["network"].value or []
        elapsed = now - before[0]
        names = {str(g["id"]): g["name"] for g in self.sources["guests"].value or []}
        talkers = []
        for vmid, current in sample.items():
            earlier = before[1].get(vmid)
            if not earlier:
                continue
            # A counter that went backwards means the guest restarted; skip it
            # rather than report a negative or huge rate.
            delta_in = current["in"] - earlier["in"]
            delta_out = current["out"] - earlier["out"]
            if delta_in < 0 or delta_out < 0:
                continue
            talkers.append({
                "id": vmid,
                "name": names.get(vmid, vmid),
                "in": delta_in / elapsed,
                "out": delta_out / elapsed,
            })
        talkers.sort(key=lambda t: t["in"] + t["out"], reverse=True)
        return talkers[:8]

    def _network_rates(self) -> tuple:
        """Proxmox has no live counter for the whole server, so the newest
        one-minute average is the freshest figure there is."""
        history = self.sources["history"].value or {}
        return _last_number(history.get("netin")), _last_number(history.get("netout"))

    def _fetch_fan(self) -> dict:
        with self._lock:
            client = self._fanctl
            source = self.config["fanctl"]["source"]
            explicit = list(self.config["fanctl"]["sensors"])
        state = client.state()
        problem = fanctl_module.loop_problem(state)
        if problem:
            raise fanctl_module.FanctlError(problem)
        shaped = fanctl_module.shape(state, source, explicit)
        with self._lock:
            if client is self._fanctl and shaped["nics"] is not None:
                self._nics = (time.monotonic(), shaped["nics"])
        readings = {s["id"]: s["value"] for s in shaped["sensors"] if s["value"] is not None}
        if readings:
            self._temp_live.append(readings)
        return shaped

    def _fetch_nics(self) -> list:
        silent = self.sources["fan"].error
        if silent:
            raise fanctl_module.FanctlError(silent)
        with self._lock:
            known = self._nics
        if known is None:
            raise fanctl_module.FanctlError("no network cards reported")
        if time.monotonic() - known[0] > NIC_SECONDS:
            raise fanctl_module.FanctlError("The fan program no longer reports the network cards")
        return known[1]

    # ------------------------------------------------------------------
    # on demand
    # ------------------------------------------------------------------

    def guest(self, kind: str, vmid: int, timeframe: str = "hour") -> dict:
        """Status and history for one guest.

        The detail view is opened by tapping a tile, so this is not polled for
        every guest continuously. A short cache keeps an open view from asking
        too often.
        """
        if kind not in ("qemu", "lxc"):
            raise ValueError(f"unknown guest type: {kind}")
        if timeframe not in ("hour", "day", "week", "month", "year"):
            raise ValueError(f"unknown timeframe: {timeframe}")
        key = (kind, int(vmid), timeframe)
        cached = self._guest_cache.get(key, GUEST_TTL)
        if cached is not None:
            return cached
        client, node = self._client()
        payload = {
            "id": int(vmid),
            "kind": "VM" if kind == "qemu" else "LXC",
            "type": kind,
            "node": node,
            "timeframe": timeframe,
            "status": proxmox.shape_guest_status(client.guest_status(node, kind, vmid)),
            "history": proxmox.shape_guest_rrd(client.guest_rrd(node, kind, vmid, timeframe)),
        }
        self._guest_cache.put(key, payload)
        return payload

    def rrd(self, timeframe: str = "hour") -> dict:
        """History of the server.

        The last hour is what its own source keeps fresh. Longer ones back the
        detail views and are kept for as long as their buckets take to advance.
        """
        if timeframe == "hour":
            history = self.sources["history"].value
            if history:
                return dict(history)
        if timeframe not in RRD_TTL:
            raise ValueError(f"unknown timeframe: {timeframe}")
        cached = self._rrd_cache.get(timeframe, RRD_TTL[timeframe])
        if cached is not None:
            return cached
        client, node = self._client()
        shaped = proxmox.shape_rrd(client.node_rrd(node, timeframe))
        self._rrd_cache.put(timeframe, shaped)
        return shaped

    def live(self) -> dict:
        return {"system": self._live.series(), "temps": self._temp_live.series()}

    def fan_history(self, seconds: int, points: int = 400) -> dict:
        """What the fan program recorded over the last `seconds`.

        Passed on rather than fetched by the browser: the page may only talk
        to its own server, and the key of the fan program must not reach it.
        """
        seconds = max(60, min(FAN_HISTORY_MAX_RANGE, int(seconds)))
        points = max(20, min(1000, int(points)))
        cached = self._fan_history_cache.get((seconds, points), FAN_HISTORY_TTL)
        if cached is not None:
            return cached
        with self._lock:
            client = self._fanctl
        if not self._fan_enabled():
            raise fanctl_module.FanctlError("The fan program is switched off in the settings")
        temps = self.sources["fan"].value or EMPTY_TEMPS
        fans = temps["fans"]

        # Every sensor a fan follows is included as well as the ones on show,
        # so a fan's detail view can always rebuild its control temperature.
        wanted = [s["id"] for s in temps["sensors"]]
        for fan in fans:
            wanted += [sid for sid in fan["sensors"] if sid not in wanted]
        indexes = [f["index"] for f in fans if f["index"] is not None]

        payload = fanctl_module.shape_history(
            client.history(time.time() - seconds, points), wanted, indexes)
        payload["range"] = seconds
        payload["oldest"] = payload["time"][0] if payload["time"] else None
        self._fan_history_cache.put((seconds, points), payload)
        return payload

    # ------------------------------------------------------------------
    # changes
    # ------------------------------------------------------------------

    def set_fan(self, index: int, changes: dict) -> dict:
        """Give one fan a manual speed, or end that."""
        wish = fanctl_module.clean_fan_change(changes)
        with self._lock:
            client = self._fanctl
        temps = self.sources["fan"].value or EMPTY_TEMPS
        if not self._fan_enabled():
            raise fanctl_module.FanctlError("The fan program is switched off in the settings")
        fan = next((f for f in temps["fans"] if f["index"] == index), None)
        if fan is None:
            raise ValueError(f"no such fan: {index}")
        api = temps["api"]
        if api > fanctl_module.KNOWN_API:
            raise fanctl_module.FanctlError(temps["notice"])
        if "duty" in wish:
            if api < 2:
                raise fanctl_module.FanctlError(
                    "A manual speed needs version 2 of the fan program, "
                    "which ends it by itself after the chosen time")
            if "seconds" not in wish and not temps.get("no_limit"):
                raise fanctl_module.FanctlError(
                    "A manual speed without a time limit needs version 2.1 of the fan program")
            wish["duty"] = fanctl_module.bound_duty(wish["duty"], fan)
            client.manual(index, **wish)
        else:
            if api >= 2:
                client.end_manual(index)
            if api < 2 or fan["mode"] == "fixed":
                client.resume_curve(index)
        self._fan_history_cache.clear()
        self.sources["fan"].wake.set()
        return {"ok": True, "index": index, **wish}

    def update_config(self, raw: dict, revision: str | None = None) -> dict:
        """Store a change that arrived over the network, then use it."""
        with self._changing:
            before = self.config
            after = self.settings.change(
                lambda current: config_module.apply_change(current, raw), revision)
            self._use(before, after)
        return self.public_config()

    def _use(self, before: dict, after: dict) -> None:
        with self._lock:
            if _differs(before, after, "proxmox", "host", "node", "token_id", "token_secret",
                        "verify_tls", "timeout"):
                self._pve = self._make_proxmox(after)
                self._node, self._node_doubtful = "", False
            if _differs(before, after, "proxmox", "host", "node"):
                self._netstat = None
                self._forget("proxmox")
            if _differs(before, after, "fanctl", "url", "token", "timeout"):
                self._fanctl = self._make_fanctl(after)
            if _differs(before, after, "fanctl", "url"):
                self._nics = None
                self._forget("fan")
        self._live.resize(LIVE_SECONDS, after["proxmox"]["interval"])
        self._temp_live.resize(LIVE_SECONDS, after["fanctl"]["interval"])
        self.refresh()

    def _forget(self, group: str) -> None:
        """Values of another server must not stay on screen under a new name."""
        for source in self.sources.values():
            if source.group == group:
                source.forget()
        for cache in (self._guest_cache, self._rrd_cache, self._fan_history_cache):
            cache.clear()

    # ------------------------------------------------------------------
    # the picture
    # ------------------------------------------------------------------

    def public_config(self) -> dict:
        config = self.config
        return {**config_module.public(config), "revision": revision_of(config)}

    def snapshot(self) -> dict:
        reports = {name: source.report() for name, source in self.sources.items()}
        value = lambda name, empty: self.sources[name].value or empty     # noqa: E731
        essential = {s.name for s in self.sources.values() if s.essential}
        status = overall(reports, essential)
        config = self.config
        temps, version = value("fan", EMPTY_TEMPS), value("version", {})
        system = dict(value("node", {}))
        if system:
            incoming, outgoing = self._network_rates()
            system["net"] = {"in": incoming, "out": outgoing, **self._link(config)}
        node, fan = reports["node"], reports["fan"]
        return {
            "version": __version__,
            "time": time.time(),
            # From the age, so that it stays right when the clock is set later.
            "started": round(time.time() - (time.monotonic() - self._started), 1),
            "warning": self.settings.warning,
            "status": status,
            "faults": self._faults(status, temps if fan["enabled"] else EMPTY_TEMPS, fan),
            "sources": reports,
            "system": system,
            "proxmox": {
                "ok": node["ok"],
                "error": node["error"],
                "age": node["age"],
                "node": system.get("node", ""),
                "release": version.get("release", ""),
                "version": version.get("version", ""),
            },
            "pi": dict(value("device", {})),
            "guests": value("guests", []),
            "talkers": value("network", []),
            "storage": value("storage", []),
            "tasks": value("tasks", []),
            "disks": value("disks", []),
            "temps": {
                **temps,
                "ok": fan["ok"],
                # Its own complaint is kept apart from "it does not answer".
                "error": fan["error"] or temps.get("error"),
                "age": fan["age"],
                "stale": fan["stale"],
                "enabled": fan["enabled"],
                "manual": self._manual(config, temps),
            },
            "config": {**config_module.public(config), "revision": revision_of(config)},
        }

    def _faults(self, status: dict, temps: dict, fan: dict) -> list:
        """Everything that is wrong now, the worst and then the oldest first:
        {id, level: warn|bad, text, since, fan?}.

        One list, so that every screen shows the same faults. A single question
        that failed is not in it yet: its values are marked as old at once, but
        it is no reason for a message, or to wake the screen at night.
        """
        faults = [dict(cause) for cause in status["causes"]
                  if cause["level"] == "bad" or not cause["since"]
                  or time.time() - cause["since"] >= FAULT_GRACE]
        if self.settings.warning:
            faults.append({"id": "settings", "level": "bad", "text": self.settings.warning,
                           "since": self.settings.warning_since})
        for alarm in temps["alarms"]:
            # Without an answer nobody knows whether the alarm is still on.
            text = alarm["text"] + (" (last known state)" if fan["stale"] else "")
            faults.append({**alarm, "id": f"alarm:{alarm['id']}", "text": text})
        known = {alarm["text"] for alarm in temps["alarms"]}
        if temps.get("error") and temps["error"] not in known and fan["ok"]:
            # Version 1 of the fan program does not say since when.
            if self._message[0] != temps["error"]:
                self._message = (temps["error"], time.time())
            faults.append({"id": "fan:message", "level": "warn", "text": temps["error"],
                           "since": self._message[1]})
        faults.sort(key=lambda f: (f["level"] != "bad", f["since"] or 0))
        return faults

    def _manual(self, config: dict, temps: dict) -> dict:
        """Whether the page may offer a manual speed, and if not, why."""
        api = temps["api"]
        if api is None:
            reason = "The fan program has not answered yet"
        elif api < 2:
            reason = "Manual needs version 2 of the fan program"
        elif api > fanctl_module.KNOWN_API:
            reason = temps["notice"]
        elif not config["fanctl"]["token"]:
            reason = "The key of the fan program is not stored"
        else:
            reason = self._fanctl.obstacle()
        return {"offered": reason is None, "reason": reason,
                "max_seconds": fanctl_module.MANUAL_MAX_SECONDS,
                "no_limit": bool(temps.get("no_limit"))}

    def _link(self, config: dict) -> dict:
        """The full scale of the network dials."""
        nics = self.sources["nics"].value
        detected = fanctl_module.link_capacity(nics)
        auto = config["proxmox"]["link_auto"] and detected is not None
        return {
            "link_mbit": detected if auto else config["proxmox"]["link_mbit"],
            "link_source": "auto" if auto else "manual",
            "nics": nics if isinstance(nics, list) else [],
        }


def _differs(before: dict, after: dict, section: str, *fields: str) -> bool:
    return any(before[section][field] != after[section][field] for field in fields)


def _last_number(values) -> float | None:
    """The newest non-empty value in an RRD series."""
    if not isinstance(values, list):
        return None
    for value in reversed(values):
        if isinstance(value, (int, float)):
            return value
    return None
