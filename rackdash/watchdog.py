"""Tells systemd that the program is ready and still works.

This is the `sd_notify` protocol: one datagram to the socket systemd names in
NOTIFY_SOCKET.  When the messages stop, systemd restarts the service
(`WatchdogSec=` in the unit).  Outside systemd nothing is sent.
"""

from __future__ import annotations

import logging
import os
import socket
import threading

LOG = logging.getLogger("rackdash.watchdog")


def notify(message: str, address: str | None = None) -> bool:
    """Send one message. False when there is nobody to send it to."""
    address = address or os.environ.get("NOTIFY_SOCKET", "")
    if not address:
        return False
    if address.startswith("@"):            # a name in Linux's abstract namespace
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.settimeout(2.0)
            channel.connect(address)
            channel.sendall(message.encode("utf-8"))
        return True
    except OSError as exc:
        LOG.warning("systemd could not be notified: %s", exc)
        return False


def interval() -> float | None:
    """How often to report, or None when systemd does not expect it."""
    try:
        micros = int(os.environ.get("WATCHDOG_USEC", ""))
        if int(os.environ.get("WATCHDOG_PID", os.getpid())) != os.getpid() or micros <= 0:
            return None
    except ValueError:
        return None
    return micros / 1e6 / 3


class Watchdog:
    """Reports for as long as `problem()` returns None, and not a moment longer.

    One thread that only said "alive" would keep a program with dead readers
    running for ever, so what is reported is the state of the working threads.
    """

    def __init__(self, problem, every: float | None = None, send=notify):
        self._problem, self._send = problem, send
        self._every = every if every is not None else interval()
        self._stop = threading.Event()
        self._last: str | None = None

    def check(self) -> bool:
        problem = self._problem()
        if problem is None:
            self._send("WATCHDOG=1")
        elif problem != self._last:
            LOG.error("not reporting to the watchdog: %s", problem)
        self._last = problem
        return problem is None

    def start(self) -> None:
        if self._every:
            threading.Thread(target=self._run, name="watchdog", daemon=True).start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self.check()
            self._stop.wait(self._every)

    def stop(self) -> None:
        self._stop.set()
