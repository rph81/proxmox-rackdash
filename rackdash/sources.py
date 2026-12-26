"""One thing that is read again and again, with an honest account of its age.

Every question the dashboard asks (node, guests, storage, tasks, drives, fan
program ...) is a `Source` with its own thread, interval and record.  They do
not wait for each other: in version 1 one failing question stopped the ones
after it, and the screen kept calling the old values current.

A failed attempt never removes the last good value.  It records the error, and
from then on the value is marked as old until the next success.
"""

from __future__ import annotations

import logging
import threading
import time

LOG = logging.getLogger("rackdash.sources")

RETRY_SECONDS = 15.0         # the longest wait after a failure
FAULT_SECONDS = 60.0         # an essential source silent this long is a fault


class SourceError(RuntimeError):
    """An expected failure with a message for the screen."""


class Source:
    def __init__(self, name: str, label: str, fetch, interval, group: str,
                 busy_seconds=120.0, essential: bool = False, enabled=None,
                 clock=time.monotonic):
        """
        `fetch`         returns the new value or raises.
        `interval`      seconds between attempts, or a function returning them.
        `group`         sources that share a server ("proxmox", "fan", "local").
        `busy_seconds`  how long one attempt may take before the thread counts
                        as stuck, or a function returning it.
        `essential`     if it stays silent the dashboard is in fault, not
                        merely showing something old.
        `enabled`       a function; False means nobody expects a value.
        """
        self.name, self.label, self.group = name, label, group
        self.fetch = fetch
        self.essential = essential
        self.wake = threading.Event()
        self._interval = interval if callable(interval) else (lambda: interval)
        self._busy = busy_seconds if callable(busy_seconds) else (lambda: busy_seconds)
        self._enabled = enabled or (lambda: True)
        self._clock = clock
        self._lock = threading.Lock()
        self._generation = 0
        self._due_by = clock() + self._busy()
        self.value = None
        self.error: str | None = None
        self._updated: float | None = None
        self._failing_since: float | None = None

    # -- one attempt ---------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return bool(self._enabled())

    def poll(self) -> bool:
        """Ask once. True when the answer was good."""
        with self._lock:
            generation = self._generation
        try:
            value = self.fetch()
        except SourceError as exc:
            self._failed(generation, str(exc))
            return False
        except Exception as exc:           # the thread must live, and must not hide this
            LOG.exception("unexpected error while reading %s", self.name)
            self._failed(generation, f"unexpected answer ({type(exc).__name__})")
            return False
        with self._lock:
            if generation != self._generation:
                return False               # an answer from a server no longer in use
            recovered = self.error is not None
            self.value, self.error = value, None
            self._updated, self._failing_since = self._clock(), None
        if recovered:
            LOG.info("%s: answering again", self.name)
        return True

    def _failed(self, generation: int, message: str) -> None:
        with self._lock:
            if generation != self._generation:
                return
            new = message != self.error
            self.error = message
            if self._failing_since is None:
                self._failing_since = self._clock()
        if new:
            LOG.warning("%s: %s", self.name, message)

    def forget(self) -> None:
        """Drop everything: the values belong to a server no longer in use."""
        with self._lock:
            self._generation += 1
            self.value = self.error = None
            self._updated = self._failing_since = None

    # -- the thread ----------------------------------------------------------

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self._due_by = self._clock() + self._busy()
            if self.enabled:
                self.poll()
            wait = self.delay()
            self._due_by = self._clock() + wait + self._busy()
            self.wake.wait(timeout=wait)
            self.wake.clear()

    def delay(self) -> float:
        interval = max(0.5, float(self._interval()))
        return min(interval, RETRY_SECONDS) if self.error else interval

    @property
    def stuck(self) -> bool:
        return self._clock() > self._due_by

    # -- the account ---------------------------------------------------------

    def report(self) -> dict:
        """Times of day are computed from ages, so that they stay right when
        the clock of a device without a battery is set after the start."""
        enabled, interval = self.enabled, max(0.5, float(self._interval()))
        with self._lock:
            now, error = self._clock(), self.error
            age = None if self._updated is None else max(0.0, now - self._updated)
            failing = None if self._failing_since is None else now - self._failing_since
        limit = max(3 * interval, 10.0) + interval
        if age is not None and age > limit and error is None:
            error, failing = "no answer for too long", age - limit
        wall = time.time()
        return {
            "label": self.label,
            "group": self.group,
            "enabled": enabled,
            "ok": enabled and error is None and age is not None,
            "updated": None if age is None else round(wall - age, 1),
            "age": None if age is None else round(age, 1),
            "stale": enabled and age is not None and error is not None,
            "error": error if enabled else None,
            "since": round(wall - failing, 1) if enabled and failing is not None else None,
        }


def overall(reports: dict, essential: set) -> dict:
    """The one status the screen shows: ``ok``, ``old`` or ``fault``.

    ``old``       at least one value on the screen is not current
    ``fault``     something was never answered, or an essential source is silent
    ``starting``  only for the moment before the first answers arrive
    """
    problems, waiting = [], False
    for name, report in reports.items():
        if not report["enabled"] or report["ok"]:
            continue
        if report["error"] is None:
            waiting = True
            continue
        never = report["age"] is None
        silent = name in essential and not never and report["age"] > FAULT_SECONDS
        problems.append({"source": name, "label": report["label"], "group": report["group"],
                         "level": "fault" if never or silent else "old",
                         "error": report["error"], "age": report["age"],
                         "since": report["since"]})
    if any(p["level"] == "fault" for p in problems):
        level = "fault"
    elif problems:
        level = "old"
    else:
        level = "starting" if waiting else "ok"
    causes = _causes(problems)
    text = {"ok": "All values are current", "starting": "Waiting for the first answers"}.get(
        level) or " ".join(cause["text"] for cause in causes)
    return {"level": level, "text": text, "problems": problems, "causes": causes}


def _causes(problems: list) -> list:
    """The problems by cause: a server that is off affects every question to
    it, and one sentence says that better than seven."""
    grouped: dict = {}
    for problem in problems:
        grouped.setdefault((problem["group"], problem["error"]), []).append(problem)
    causes = []
    for (group, error), affected in grouped.items():
        ages = [p["age"] for p in affected if p["age"] is not None]
        sinces = [p["since"] for p in affected if p["since"] is not None]
        text = error if error.endswith(".") else error + "."
        if len(affected) < 4:
            text = f"{', '.join(p['label'] for p in affected)}: {text}"
            last = max(ages, default=None)
        else:
            last = min(ages, default=None)      # when the server itself last answered
        if last is not None:
            text += f" Last answer {show_age(last)} ago."
        causes.append({
            "id": f"{group}:{affected[0]['source']}",
            "level": "bad" if any(p["level"] == "fault" for p in affected) else "warn",
            "text": text,
            "since": min(sinces) if sinces else None,
        })
    return causes


def show_age(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    if seconds < 172800:
        return f"{seconds / 3600:.0f} h"
    return f"{seconds / 86400:.0f} days"
