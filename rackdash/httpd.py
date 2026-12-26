"""The pages and the API.

Parsing, addressing, protection against other web sites, the key and the
limits on connections are the job of `guard.py`, which is shared with
corsair-fanctl.  This file only says what RackDash answers.

Reading is open to whoever can reach the port.  Every change needs a key: the
RackDash key, or the touchscreen's own key, which its launcher hands to the
page.  A request from this machine is not trusted for that reason alone,
because a reverse proxy on it would lend that trust to all its visitors.
"""

from __future__ import annotations

import logging
import os
import posixpath
import threading
import time

from . import __version__, config as config_module
from .guard import (Access, Guard, GuardedHandler, HostRules, Refused, Sessions,
                    content_security_policy, make_server as guarded_server)
from .settings import Conflict, SettingsError
from .sources import SourceError

LOG = logging.getLogger("rackdash.http")

WEB_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
}

TIMEFRAMES = ("hour", "day", "week", "month")
NO_KEY_HINT = ("Changes need a key, and none exists yet. "
               "On the RackDash device run: sudo rackdash key --new")


class Handler(GuardedHandler):
    collector = None                      # injected by make_server()
    web_root = WEB_ROOT
    health = staticmethod(lambda: None)

    def respond(self, request) -> None:
        path = posixpath.normpath(request.path)
        try:
            if path in ("/healthz", "/api/healthz") and not request.changes:
                self._healthz()
            elif path.startswith("/api/"):
                self._api(request, path.split("/")[2:])
            elif request.changes:
                raise Refused(405, "Method not allowed.")
            else:
                self._static(path)
        except ValueError as exc:
            raise Refused(400, str(exc)) from exc
        except SourceError as exc:
            # A server that is off is an expected state, not a fault here.
            raise Refused(502, str(exc)) from exc

    def _healthz(self) -> None:
        """Whether this program works. Whether Proxmox answers is another
        question; that is `status` in /api/state."""
        problem = self.health()
        self.send_json({"ok": problem is None, "version": __version__, "reason": problem}, 200 if problem is None else 503)

    def _api(self, request, route: list) -> None:
        collector = self.collector
        if not request.changes:
            if route == ["state"]:
                self.send_json({**collector.snapshot(), "access": self._lock_state(request)})
            elif route == ["live"]:
                self.send_json(collector.live())
            elif route == ["rrd"]:
                timeframe = request.argument("timeframe", "hour")
                if timeframe not in TIMEFRAMES:
                    raise ValueError(f"unknown timeframe: {timeframe}")
                self.send_json(collector.rrd(timeframe))
            elif route == ["fan-history"]:
                seconds = _whole(request.argument("range", "3600"), "range")
                points = _whole(request.argument("points", "400"), "points")
                self.send_json(collector.fan_history(seconds, points))
            elif route == ["config"]:
                self.send_json(collector.public_config())
            elif len(route) == 3 and route[0] == "guest":
                if route[1] not in ("qemu", "lxc"):
                    raise ValueError(f"unknown guest type: {route[1]}")
                self.send_json(collector.guest(route[1], _whole(route[2], "guest id"),
                                               request.argument("timeframe", "hour")))
            return                        # nothing sent: the guard answers "not found"

        if route == ["unlock"] and request.method == "POST":
            headers = self.guard.access.unlock(request.body.get("key"), request.address,
                                               request.body.get("remember") is True)
            self.send_json({"ok": True}, headers=headers)
            return
        if route == ["lock"] and request.method == "POST":
            self.send_json({"ok": True}, headers=self.guard.access.lock(request.headers))
            return

        self.require_access(request)
        if route == ["config"] and request.method == "PUT":
            self._change_settings(request)
        elif len(route) == 2 and route[0] == "fan" and request.method == "POST":
            self.send_json(collector.set_fan(_whole(route[1], "fan"), request.body))
        elif route == ["refresh"] and request.method == "POST":
            collector.refresh()
            self.send_json({"ok": True})

    def _lock_state(self, request) -> dict:
        """Tells the page whether to show changes as locked."""
        access = self.guard.access
        try:
            locked = not access.permits(request.headers, request.address)
        except Refused:                   # reading stays open, whatever was sent
            locked = True
        return {"locked": locked, "key_exists": access.has_key()}

    def _change_settings(self, request) -> None:
        """`revision` says which settings the change was based on. "Saved" is
        answered only after the file is on the disk."""
        patch = dict(request.body)
        revision = patch.pop("revision", None)
        if revision is not None and not isinstance(revision, str):
            raise ValueError("revision must be text")
        try:
            self.send_json(self.collector.update_config(patch, revision))
        except Conflict as exc:
            self.send_json({"error": str(exc), "config": self.collector.public_config()}, 409)
        except SettingsError as exc:
            raise Refused(507, str(exc)) from exc

    def _static(self, path: str) -> None:
        relative = "index.html" if path == "/" else path.lstrip("/")
        root = os.path.realpath(self.web_root)
        target = os.path.realpath(os.path.join(root, relative))
        if not target.startswith(root + os.sep) or not os.path.isfile(target):
            raise Refused(404, "Not found.")
        with open(target, "rb") as handle:
            body = handle.read()
        extension = os.path.splitext(target)[1]
        self.send_bytes(body, CONTENT_TYPES.get(extension, "application/octet-stream"))


def _whole(text: str, name: str) -> int:
    try:
        return int(float(text))
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a number") from exc


class Heartbeat:
    """Shows that the loop that accepts connections still runs."""

    LIMIT = 10.0

    def __init__(self):
        self.last = time.monotonic()

    def beat(self) -> None:
        self.last = time.monotonic()

    def problem(self) -> str | None:
        return "the web server has stopped" if time.monotonic() - self.last > self.LIMIT else None


def make_server(collector, bind: str, port: int, web_root: str = WEB_ROOT, *,
                state_dir: str | None = None, health=None,
                receive_seconds: float = 15.0):
    """`health` returns a reason when the program is not working, or None."""

    # Who may show this page in a frame is left open, as in version 1. That is
    # safe for changes: the session cookie is never sent from a frame on
    # another site.
    def policy() -> str:
        # The only thing ever framed is the configured Home Assistant page, so
        # frame-src names exactly its origin and nothing else.
        origin = config_module.frame_origin(collector.config)
        return content_security_policy(frame_src=["'self'"] + ([origin] if origin else []),
                                       inline_styles=True)

    sessions = Sessions(os.path.join(state_dir, "sessions.json") if state_dir else None)
    guard = Guard(
        product="rackdash",
        hosts=HostRules(lambda: collector.config["http"]["allowed_names"]),
        # Browsers share cookies between the ports of one address, and a trial
        # may run next to the installed version.
        access=Access(collector.access.key_hash, cookie=f"rackdash_{port}", sessions=sessions,
                      no_key_hint=NO_KEY_HINT, extra_hashes=collector.access.extra_hashes),
        receive_seconds=receive_seconds, content_policy=policy)
    handler = type("RackDash", (Handler,), {
        "collector": collector,
        "web_root": os.path.abspath(web_root),
        "health": staticmethod(health or (lambda: None)),
    })
    server = guarded_server(bind, port, handler, guard)
    server.heartbeat = Heartbeat()
    server.service_actions = server.heartbeat.beat     # called by the accepting loop
    return server


def serve_forever(server) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, name="http", daemon=True)
    thread.start()
    return thread
