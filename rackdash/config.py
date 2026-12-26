"""Configuration loading, normalisation and atomic persistence.

Plain JSON so nothing has to be installed on the Pi beyond python3.  Anything
that arrives from the browser goes through `normalize()`, which fills in
defaults and clamps values, so the rest of the program can trust the config
without re-validating it.

Some fields are deliberately *not* settable through the HTTP API: where the
program listens, which Proxmox server it talks to, and the key it uses there.
`apply_change()` is the only way in from the network and enforces that.  How
the file is read, copied and kept safe is in `settings.py`.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from typing import Any
from urllib.parse import urlsplit

MAX_FAVORITES = 10

# Colour stops for the arc dials: [percent-of-scale, colour].  The dial colour
# is interpolated between them, so a value sweeps green -> amber -> orange ->
# red as it climbs rather than snapping at a threshold.
# Usage stops are keyed on percent; temperature stops on degrees C, because
# that is how you actually think about a drive or a CPU package.
DEFAULT_USAGE_STOPS = [[0, "#3fb950"], [55, "#d29922"], [75, "#db6d28"], [90, "#f85149"]]
DEFAULT_TEMP_STOPS = [[30, "#3fb950"], [50, "#d29922"], [65, "#db6d28"], [80, "#f85149"]]

PAGES = ("overview", "performance", "temps", "vms", "proxmox", "homeassistant", "settings")

# The Temps history picker. Ten hours is the ceiling because that is as far
# back as the fan app is useful to keep; it has to be configured to retain it.
TEMPS_RANGES = (300, 900, 1800, 3600, 18000, 36000)

# A theme is a whole palette applied across every page. The CSS carries the
# background/panel/text colours; the accent, the dial ramps and the chart
# series colours travel in the config because canvas cannot read CSS custom
# properties. web/app.js holds the matching definitions.
THEMES = ("midnight", "deck", "bambu", "nord", "synth", "matrix", "carbon",
          "ember", "ice", "slate", "daylight", "paper")

DEFAULT_SERIES = ["#4aa3ff", "#3fb950", "#d29922", "#f85149",
                  "#a371f7", "#39c5cf", "#db6d28", "#db61a2"]

# Background patterns drawn behind the pages. Each is one CSS declaration in
# web/style.css, drawn in a neutral at low alpha so a single value reads on
# both dark and light grounds. A pattern is independent of the theme, so
# switching theme keeps whichever backdrop you picked.
PATTERNS = ("none", "dots", "grid", "blueprint", "plate", "hatch", "crosshair",
            "hex", "circuit", "topo", "scan", "carbon", "grain", "glow", "vignette")


def default_config() -> dict:
    return {
        "version": 2,
        # `allowed_names` are further host names this page may be opened under,
        # besides the IP address and the host name of this machine.
        "http": {"bind": "127.0.0.1", "port": 8080, "allowed_names": []},
        "proxmox": {
            "host": "",                    # https://192.0.2.10:8006
            "node": "",                    # blank = first node the API reports
            "token_id": "",                # root@pam!rackdash
            "token_secret": "",            # the UUID, file-only
            # False: accept exactly the certificate whose fingerprint was stored
            # with `rackdash pin`, which suits the one Proxmox signs itself.
            # True: accept any certificate from a public authority instead.
            "verify_tls": False,
            "timeout": 8.0,
            "interval": 2.0,               # seconds between polls
            "link_mbit": 1000,             # NIC speed, for the network dial scale
            # Take the scale from the host's connected NICs, as reported by
            # corsair-fanctl 1.7+, falling back to link_mbit without it.
            "link_auto": True,
        },
        "fanctl": {
            "enabled": True,
            "url": "",                     # http://192.0.2.10:8899
            "token": "",                   # the key of the fan program
            "timeout": 5.0,
            "interval": 2.0,
            # fanctl-selected = exactly the sensors assigned to a fan curve, so
            # the dashboard follows what you pick in the fan UI.
            "source": "fanctl-selected",   # fanctl-selected | all | list
            "sensors": [],                 # explicit ids when source == "list"
        },
        # A Home Assistant dashboard shown on its own page, framed as-is. The
        # page and its nav button only appear once a URL is set. HA refuses
        # to be framed until its "use X-Frame-Options" setting is turned off.
        "homeassistant": {
            "url": "",                     # http://192.0.2.20/home/overview
        },
        "ui": {
            "theme": "midnight",           # see THEMES
            "accent": "#4aa3ff",
            "favorites": [],
            "series": list(DEFAULT_SERIES),   # chart line colours
            "dial_color": "threshold",     # threshold | accent
            "usage_stops": [list(s) for s in DEFAULT_USAGE_STOPS],
            "temp_stops": [list(s) for s in DEFAULT_TEMP_STOPS],
            "temp_min": 20,                # dial scale for temperature arcs
            "temp_max": 90,
            "chart_fill": True,
            "animate": True,
            "start_page": "overview",
            "rotate_seconds": 0,           # >0 cycles pages automatically
            "dim_after": 0,                # >0 dims the screen after N seconds idle
            "dim_level": 25,               # percent brightness of the dim overlay
            # Screen care, against LCD image retention. A dashboard that holds
            # the same high-contrast layout on the same pixels for weeks is
            # exactly what causes it, so the layout moves and rests.
            "pixel_shift": True,           # nudge the whole UI a few px every few minutes
            "saver_after": 600,            # seconds idle before the screensaver; 0 = never
            "saver_style": "status",       # status (drifting clock + health) | black
            "sleep_from": "",              # HH:MM; screen black between these times
            "sleep_to": "",
            # A new fault may light the screen while it is resting or asleep.
            "wake_on_fault": True,
            "clock_24h": True,
            "show_vm_cpu": True,
            "show_pi": True,             # the Pi's own temp/cpu/gpu in the header
            # Header type scale, percent. The panel is ~170 dpi, so what looks
            # right on a laptop is half the physical size in a rack.
            "header_scale": 130,
            "temps_range": 3600,           # seconds; see TEMPS_RANGES
            # Dials on the Overview page. None means automatic: the four system
            # dials plus every sensor that drives a fan. A list pins exactly
            # those ids (cpu, memory, disk, net, or a sensor id), so sensors
            # added in the fan app only reach the Temps page until picked here.
            "overview_dials": None,
            "pattern": "none",             # see PATTERNS
            "pattern_strength": 100,       # percent, 0 turns the backdrop off
            # Blank means "follow the accent", which is what most people want;
            # a hex value pins the corner glow to its own colour.
            "glow_color": "",
        },
    }


# --------------------------------------------------------------------------
# coercion helpers
# --------------------------------------------------------------------------

def _num(value: Any, lo: float, hi: float, fallback: float) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return fallback
    if n != n:  # NaN
        return fallback
    return max(lo, min(hi, n))


def _int(value: Any, lo: int, hi: int, fallback: int) -> int:
    return int(round(_num(value, lo, hi, fallback)))


def _one_of(value: Any, allowed: tuple, fallback: str) -> str:
    return value if value in allowed else fallback


def _text(value: Any, fallback: str = "", limit: int = 200) -> str:
    if isinstance(value, str):
        return value.strip()[:limit]
    return fallback


def _hex_colour(value: Any, fallback: str) -> str:
    """Accept only #rrggbb: the value is written into a CSS custom property."""
    if isinstance(value, str):
        candidate = value.strip().lower()
        if re.fullmatch(r"#[0-9a-f]{6}", candidate):
            return candidate
    return fallback


def _stops(raw: Any, fallback: list, lo: int = 0, hi: int = 100) -> list:
    """Normalise colour stops to sorted [[at, #rrggbb], ...].

    `at` is a percentage for usage dials and a temperature for thermal ones,
    hence the caller-supplied range.
    """
    stops: list = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                at, colour = item.get("at"), item.get("color")
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                at, colour = item[0], item[1]
            else:
                continue
            colour = _hex_colour(colour, "")
            if not colour:
                continue
            stops.append([_int(at, lo, hi, lo), colour])
    if not stops:
        return [list(s) for s in fallback]
    stops.sort(key=lambda s: s[0])
    deduped: list = []
    for stop in stops:
        if deduped and deduped[-1][0] == stop[0]:
            deduped[-1] = stop
        else:
            deduped.append(stop)
    return deduped[:8]


def _normalize_url(value: Any, fallback: str = "") -> str:
    """Keep scheme://host[:port] and drop any path, so joins stay predictable."""
    url = _text(value, fallback)
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url.rstrip("/")


def _clock_time(value: Any) -> str:
    """A 24-hour HH:MM time of day, or blank."""
    text = _text(value, "", 5)
    return text if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", text) else ""


def _page_url(value: Any) -> str:
    """A full http(s) URL, path included, or blank.

    Unlike `_normalize_url` the path is kept, because it picks the dashboard.
    Anything that is not a plain http(s) URL is dropped: the value becomes an
    iframe src and a CSP source, so a javascript: URL or a stray quote must
    never get through.
    """
    url = _text(value, "", 500)
    if not url:
        return ""
    if "://" not in url:
        # "ha.lan:8123/x" is a host and port; "javascript:..." is a scheme.
        if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d)", url):
            return ""
        url = "http://" + url
    if re.search(r"[\s\"'<>\\;]", url):
        return ""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    return url


def frame_origin(cfg: dict) -> str:
    """scheme://host[:port] of the framed dashboard, for the CSP frame-src."""
    url = cfg.get("homeassistant", {}).get("url", "")
    if not url:
        return ""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def normalize(raw: Any) -> dict:
    """Return a fully-populated, range-checked config from arbitrary input."""
    cfg = default_config()
    if not isinstance(raw, dict):
        return cfg

    http_raw = raw.get("http") if isinstance(raw.get("http"), dict) else {}
    bind = http_raw.get("bind")
    cfg["http"]["bind"] = bind if isinstance(bind, str) and bind.strip() else cfg["http"]["bind"]
    cfg["http"]["port"] = _int(http_raw.get("port"), 1, 65535, cfg["http"]["port"])
    names = http_raw.get("allowed_names")
    if isinstance(names, list):
        cfg["http"]["allowed_names"] = [n.strip().lower()[:253] for n in names
                                        if isinstance(n, str) and n.strip()][:16]

    pve_raw = raw.get("proxmox") if isinstance(raw.get("proxmox"), dict) else {}
    pve = cfg["proxmox"]
    pve["host"] = _normalize_url(pve_raw.get("host"), pve["host"])
    pve["node"] = _text(pve_raw.get("node"), pve["node"], 64)
    pve["token_id"] = _text(pve_raw.get("token_id"), pve["token_id"], 128)
    pve["token_secret"] = _text(pve_raw.get("token_secret"), pve["token_secret"], 256)
    pve["verify_tls"] = bool(pve_raw.get("verify_tls", pve["verify_tls"]))
    pve["timeout"] = round(_num(pve_raw.get("timeout"), 1.0, 60.0, pve["timeout"]), 1)
    pve["interval"] = round(_num(pve_raw.get("interval"), 1.0, 60.0, pve["interval"]), 1)
    pve["link_mbit"] = _int(pve_raw.get("link_mbit"), 1, 100000, pve["link_mbit"])
    pve["link_auto"] = bool(pve_raw.get("link_auto", pve["link_auto"]))

    fan_raw = raw.get("fanctl") if isinstance(raw.get("fanctl"), dict) else {}
    fan = cfg["fanctl"]
    fan["enabled"] = bool(fan_raw.get("enabled", fan["enabled"]))
    fan["url"] = _normalize_url(fan_raw.get("url"), fan["url"])
    fan["token"] = _text(fan_raw.get("token"), fan["token"], 256)
    fan["timeout"] = round(_num(fan_raw.get("timeout"), 1.0, 60.0, fan["timeout"]), 1)
    fan["interval"] = round(_num(fan_raw.get("interval"), 1.0, 60.0, fan["interval"]), 1)
    fan["source"] = _one_of(fan_raw.get("source"),
                            ("fanctl-selected", "all", "list"), fan["source"])
    sensors = fan_raw.get("sensors")
    if isinstance(sensors, str):
        sensors = [sensors]
    if isinstance(sensors, list):
        fan["sensors"] = [s.strip()[:128] for s in sensors
                          if isinstance(s, str) and s.strip()][:16]

    ha_raw = raw.get("homeassistant") if isinstance(raw.get("homeassistant"), dict) else {}
    cfg["homeassistant"]["url"] = _page_url(ha_raw.get("url"))

    ui_raw = raw.get("ui") if isinstance(raw.get("ui"), dict) else {}
    ui = cfg["ui"]
    # "dark"/"light" were the only themes before the palette system; map them
    # onto their replacements so an older config keeps working.
    legacy = {"dark": "midnight", "light": "daylight"}
    theme = ui_raw.get("theme")
    theme = legacy.get(theme, theme)
    ui["theme"] = _one_of(theme, THEMES, ui["theme"])
    ui["accent"] = _hex_colour(ui_raw.get("accent"), ui["accent"])
    ui["dial_color"] = _one_of(ui_raw.get("dial_color"), ("threshold", "accent"),
                               ui["dial_color"])
    ui["usage_stops"] = _stops(ui_raw.get("usage_stops"), DEFAULT_USAGE_STOPS, 0, 100)
    ui["temp_stops"] = _stops(ui_raw.get("temp_stops"), DEFAULT_TEMP_STOPS, -20, 150)
    ui["temp_min"] = _int(ui_raw.get("temp_min"), -20, 150, ui["temp_min"])
    ui["temp_max"] = _int(ui_raw.get("temp_max"), -20, 200, ui["temp_max"])
    if ui["temp_max"] <= ui["temp_min"]:
        ui["temp_max"] = ui["temp_min"] + 10
    ui["chart_fill"] = bool(ui_raw.get("chart_fill", ui["chart_fill"]))
    ui["animate"] = bool(ui_raw.get("animate", ui["animate"]))
    ui["start_page"] = _one_of(ui_raw.get("start_page"), PAGES, ui["start_page"])
    ui["rotate_seconds"] = _int(ui_raw.get("rotate_seconds"), 0, 3600, ui["rotate_seconds"])
    ui["dim_after"] = _int(ui_raw.get("dim_after"), 0, 86400, ui["dim_after"])
    ui["dim_level"] = _int(ui_raw.get("dim_level"), 0, 90, ui["dim_level"])
    ui["pixel_shift"] = bool(ui_raw.get("pixel_shift", ui["pixel_shift"]))
    ui["saver_after"] = _int(ui_raw.get("saver_after"), 0, 86400, ui["saver_after"])
    ui["saver_style"] = _one_of(ui_raw.get("saver_style"), ("status", "black"), ui["saver_style"])
    ui["sleep_from"] = _clock_time(ui_raw.get("sleep_from"))
    ui["sleep_to"] = _clock_time(ui_raw.get("sleep_to"))
    wake = ui_raw.get("wake_on_fault")
    ui["wake_on_fault"] = wake if isinstance(wake, bool) else ui["wake_on_fault"]
    ui["clock_24h"] = bool(ui_raw.get("clock_24h", ui["clock_24h"]))
    ui["show_pi"] = bool(ui_raw.get("show_pi", ui["show_pi"]))
    ui["header_scale"] = _int(ui_raw.get("header_scale"), 100, 200, ui["header_scale"])
    temps_range = _int(ui_raw.get("temps_range"), 0, 10 ** 6, ui["temps_range"])
    ui["temps_range"] = temps_range if temps_range in TEMPS_RANGES else ui["temps_range"]
    picked = ui_raw.get("overview_dials")
    if isinstance(picked, list):
        ids: list = []
        for item in picked:
            if isinstance(item, str) and item.strip() and item.strip()[:128] not in ids:
                ids.append(item.strip()[:128])
        ui["overview_dials"] = ids[:32]
    else:
        ui["overview_dials"] = None
    ui["pattern"] = _one_of(ui_raw.get("pattern"), PATTERNS, ui["pattern"])
    ui["pattern_strength"] = _int(ui_raw.get("pattern_strength"), 0, 200,
                                  ui["pattern_strength"])
    glow = ui_raw.get("glow_color")
    ui["glow_color"] = _hex_colour(glow, "") if isinstance(glow, str) and glow.strip() else ""
    ui["show_vm_cpu"] = bool(ui_raw.get("show_vm_cpu", ui["show_vm_cpu"]))

    favorites: list = []
    raw_favorites = ui_raw.get("favorites")
    if isinstance(raw_favorites, list):
        for item in raw_favorites:
            colour = _hex_colour(item, "")
            if colour and colour not in favorites:
                favorites.append(colour)
    ui["favorites"] = favorites[:MAX_FAVORITES]

    series: list = []
    raw_series = ui_raw.get("series")
    if isinstance(raw_series, list):
        for item in raw_series:
            colour = _hex_colour(item, "")
            if colour:
                series.append(colour)
    ui["series"] = (series or list(DEFAULT_SERIES))[:8]

    return cfg


# --------------------------------------------------------------------------
# merging
# --------------------------------------------------------------------------

def _deep_merge(base: dict, patch: dict) -> dict:
    """Recursively overlay `patch` on `base`. Lists and scalars replace."""
    result = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def merge(current: dict, patch: Any) -> dict:
    """Overlay a partial config on the running one, then normalise.

    Without this a PUT naming only `ui` would reset the Proxmox connection,
    because `normalize()` fills every absent key with its default.
    """
    if not isinstance(patch, dict):
        return normalize(current)
    return normalize(_deep_merge(current, patch))


def apply_change(current: dict, patch: Any) -> dict:
    """The settings after a change that arrived over the network.

    Where the program listens, which Proxmox server receives its key and how
    that server is recognised are decided on the machine itself; anything a
    request says about them is ignored.  The key of the fan program can be entered but never read.  It
    belongs to one address: a new address without a new key clears it, because
    the stored key would otherwise be sent to whatever answers there.
    """
    if not isinstance(patch, dict):
        raise ValueError("a change of the settings must be an object")
    for section, value in current.items():
        if isinstance(value, dict) and not isinstance(patch.get(section, {}), dict):
            raise ValueError(f"the section {section} must be an object")
    changed = merge(current, patch)
    changed["http"] = json.loads(json.dumps(current["http"]))
    for field in ("host", "token_id", "token_secret", "verify_tls"):
        changed["proxmox"][field] = current["proxmox"][field]

    entered = _text(patch.get("fanctl", {}).get("token"), "", 256)
    if entered == SET:                     # the placeholder from `public()`
        entered = ""
    same_address = changed["fanctl"]["url"] == current["fanctl"]["url"]
    changed["fanctl"]["token"] = entered or (current["fanctl"]["token"] if same_address else "")
    return changed


SET = "set"


def public(cfg: dict) -> dict:
    """The config with secrets removed, safe to hand to the browser."""
    redacted = json.loads(json.dumps(cfg))
    secret = redacted.get("proxmox", {})
    secret["token_secret"] = SET if cfg["proxmox"]["token_secret"] else ""
    fan = redacted.get("fanctl", {})
    fan["token"] = SET if cfg["fanctl"]["token"] else ""
    return redacted


# --------------------------------------------------------------------------
# persistence
# --------------------------------------------------------------------------

class Damaged(RuntimeError):
    """The file exists and can be read, but it is not a settings file."""


def load(path: str) -> dict:
    """Read and normalise a settings file.

    Raises `FileNotFoundError`, another `OSError` when the file is out of
    reach, or `Damaged`.  Nothing is replaced by a default silently: a section
    of the wrong type would otherwise lose the server address on the next save.
    """
    with open(path, "rb") as handle:
        raw = handle.read()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise Damaged(f"{os.path.basename(path)} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise Damaged(f"{os.path.basename(path)} does not contain settings")
    for section, value in default_config().items():
        if isinstance(value, dict) and not isinstance(parsed.get(section, {}), dict):
            raise Damaged(f"the section {section!r} of {os.path.basename(path)} is malformed")
    return normalize(parsed)


def save(path: str, cfg: dict) -> None:
    """Write the settings so that a crash or a full disk leaves the old file."""
    write_private(path, json.dumps(cfg, indent=2) + "\n")


def write_private(path: str, text: str) -> None:
    """Replace `path` in one step with a file only its owner can read.

    When root does this for the service, the file goes to whoever owns the
    folder; the service could not read it otherwise.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".new-")      # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if os.geteuid() == 0:
            owner = os.stat(directory)
            os.chown(tmp, owner.st_uid, owner.st_gid)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # The new name is only certain to survive a power cut once the folder
    # itself has been written.
    try:
        folder = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    except OSError:
        pass
