"""Client for corsair-fanctl, the program that controls the fans.

The dashboard shows *the temperatures you chose to control fans with*, not
every sensor on the host.  corsair-fanctl already holds that decision: each fan
carries a list of sensor ids, a catalogue of id and label, and the live
readings.  Reading its `/api/state` keeps the two programs in step without any
configuration here.

The exchange format is numbered.  `api: 2` belongs to corsair-fanctl 2; an
answer without the number comes from version 1.  A number this program does not
know is read as far as it is understood, and nothing is changed there.

See https://github.com/rph81/corsair-fanctl.
"""

from __future__ import annotations

import logging
import urllib.parse

from . import transport
from .sources import SourceError

LOG = logging.getLogger("rackdash.fanctl")

KNOWN_API = 2
MANUAL_MIN_SECONDS = 60
MANUAL_MAX_SECONDS = 4 * 3600
LOOP_LIMIT = 15.0            # seconds without a control step before values count as old


class FanctlError(SourceError):
    """Raised when the fan program cannot be reached or refuses a request."""


def secure_port(state) -> int | None:
    """The port of the encrypted address, from the answer to /api/state."""
    auth = state.get("auth") if isinstance(state, dict) else None
    port = auth.get("secure_port") if isinstance(auth, dict) else None
    return port if type(port) is int and 0 < port < 65536 else None


def secure_address(host: str, port: int) -> str:
    return f"https://{f'[{host}]' if ':' in host else host}:{port}"


class Fanctl:
    """Reading uses the address in the settings. The key is sent only over an
    encrypted connection to the server whose certificate was confirmed on this
    device, or within this machine. Version 1 has no encryption and gets it as
    before, unless a certificate is stored."""

    def __init__(self, url: str, token: str = "", timeout: float = 5.0, pin=lambda: ""):
        """`pin` returns the confirmed fingerprint, or "" ."""
        self.url = (url or "").rstrip("/")
        self.token = token or ""
        self.timeout = timeout
        self._key_for_reading = False
        self._pin = pin
        self._version_1 = False
        self._secure_port: int | None = None

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def state(self) -> dict:
        payload = self._read("/api/state")
        if not isinstance(payload, dict):
            raise FanctlError("The fan program sent an unexpected answer")
        self._version_1 = "api" not in payload
        self._secure_port = secure_port(payload)
        return payload

    def history(self, since: float, points: int = 400) -> list:
        """The recorded samples since `since` (epoch seconds).

        corsair-fanctl keeps this history on disk across restarts, and each
        sample carries every sensor reading plus each fan's rpm and duty, so a
        long temperature chart needs nothing stored on this device.
        """
        query = urllib.parse.urlencode({"since": f"{since:.0f}", "points": int(points)})
        payload = self._read(f"/api/history?{query}")
        samples = payload.get("samples") if isinstance(payload, dict) else None
        if not isinstance(samples, list):
            raise FanctlError("The fan program sent an unexpected answer")
        return samples

    def manual(self, index: int, duty: int, **time):
        """Run one fan at `duty` percent, with one of: `seconds` until its curve resumes,
        `permanent` for no time limit, `keep` to leave the end as it is."""
        return self._change(f"/api/fan/{int(index)}/override", {"duty": duty, **time})

    def end_manual(self, index: int):
        return self._change(f"/api/fan/{int(index)}/override", {"clear": True})

    def resume_curve(self, index: int):
        """Return a fan that is set to a fixed speed, without an end, to its curve."""
        return self._change(f"/api/fan/{int(index)}", {"mode": "curve"})

    # -- transport --------------------------------------------------------

    def _read(self, path: str):
        """Version 2 answers readers without a key, so the key stays here.

        Version 1 with a password wants it for every request; it says so once
        and is then asked with the key.
        """
        try:
            return self._send(path, with_key=self._key_for_reading)
        except transport.TransportError as exc:
            if exc.status != 401 or self._key_for_reading or not self.token or self._pin():
                raise FanctlError(self._explain(exc)) from exc
        try:
            payload = self._send(path, with_key=True)
        except transport.TransportError as exc:
            raise FanctlError(self._explain(exc)) from exc
        self._key_for_reading = True
        return payload

    def obstacle(self) -> str | None:
        """Why the key cannot be sent now, or None."""
        try:
            self._private()
        except FanctlError as exc:
            return str(exc)
        return None

    def _private(self) -> tuple[str, dict]:
        """The address for the key, and how its server is recognised."""
        try:
            scheme, host, _port, _path = transport.split_base(self.url)
        except transport.TransportError as exc:
            raise FanctlError(self._explain(exc)) from exc
        pin = self._pin()
        checked = {"verify": False, "fingerprint": pin}
        if scheme == "https":
            return self.url, checked if pin else {}
        if transport.is_loopback_host(host) or (self._version_1 and not pin):
            return self.url, {}
        if not self._secure_port:
            raise FanctlError("The fan program does not offer its encrypted address now")
        if not pin:
            raise FanctlError("The certificate of the fan program is not confirmed yet. "
                              "On the RackDash device run: sudo rackdash pin --fan --renew")
        return secure_address(host, self._secure_port), checked

    def _change(self, path: str, body: dict):
        base, how = self._private()
        try:
            return self._send(path, with_key=True, method="POST", body=body, base=base, **how)
        except transport.TransportError as exc:
            raise FanctlError(self._explain(exc)) from exc

    def _send(self, path: str, with_key: bool, method: str = "GET", body: dict | None = None,
              base: str = "", **how):
        if not self.configured:
            raise FanctlError("The address of the fan program is not set")
        headers = {}
        if with_key and self.token:
            # Both versions read the first; the second is what version 1 documents.
            headers = {"Authorization": f"Bearer {self.token}", "X-Auth-Token": self.token}
        if not base and self.url.startswith("https:") and self._pin():
            how = {"verify": False, "fingerprint": self._pin()}
        return transport.request_json(base or self.url, path, method=method, body=body,
                                      headers=headers, timeout=self.timeout, **how)

    def _explain(self, exc: transport.TransportError) -> str:
        if exc.kind == "status":
            if exc.status == 401:
                return ("The fan program did not accept the key" if self.token else
                        "The fan program asks for a key, and none is stored")
            return f"The fan program answered: {exc}"
        if exc.kind in ("unreachable", "timeout", "address", "identity"):
            return f"The fan program cannot be reached: {exc}"
        return f"Fan program: {exc}"


# --------------------------------------------------------------------------
# changing a fan
# --------------------------------------------------------------------------

def clean_fan_change(changes) -> dict:
    """What a request may ask of a fan: a manual speed, or the curve.

    Everything else about a fan (sensors, curve, limits) stays with the fan
    program.  How long a manual speed lasts must be said in so many words, so
    that a forgotten time never leaves a fan at a fixed speed: `seconds`,
    `permanent` (no time limit) or `keep` (the end stays what it is).
    """
    if not isinstance(changes, dict):
        raise ValueError("a fan change must be an object")
    if changes.get("mode") == "curve":
        return {"mode": "curve"}
    duty, seconds = changes.get("duty"), changes.get("seconds")
    if not _is_number(duty):
        raise ValueError("duty must be a number")
    duty_given = {"duty": int(round(max(0.0, min(100.0, float(duty)))))}
    said = [name for name in ("permanent", "keep") if changes.get(name) is True]
    if len(said) + (seconds is not None) != 1:
        raise ValueError("say how long the manual speed lasts: seconds, permanent or keep")
    if said:
        return {**duty_given, said[0]: True}
    if not _is_number(seconds):
        raise ValueError("seconds must be a number")
    if not MANUAL_MIN_SECONDS <= seconds <= MANUAL_MAX_SECONDS:
        raise ValueError("seconds must be between "
                         f"{MANUAL_MIN_SECONDS} and {MANUAL_MAX_SECONDS}")
    return {**duty_given, "seconds": int(seconds)}


def bound_duty(duty: int, fan: dict) -> int:
    """Keep a manual speed inside the fan's own limits, so that one slip of a
    finger on the touchscreen cannot stop every fan on the channel."""
    low = fan.get("min_duty") if _is_number(fan.get("min_duty")) else 0
    high = fan.get("max_duty") if _is_number(fan.get("max_duty")) else 100
    return int(max(low, min(max(low, high), duty)))


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value


def api_number(state: dict) -> int:
    """The number of the exchange format. Version 1 did not send one."""
    if "api" not in state:
        return 1
    value = state["api"]
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return KNOWN_API + 1                   # present but unknown: read only


# --------------------------------------------------------------------------
# shaping
# --------------------------------------------------------------------------

def selected_sensor_ids(state: dict) -> list:
    """The sensors the fan app graphs, in fan order, de-duplicated.

    That is every sensor any fan is assigned, whatever the fan's mode, plus
    anything picked explicitly under Graph in the fan app's Sensors dialog.
    Mode deliberately does not filter: a fan set to fixed still reads its
    sensors and reports a control temperature, so dropping them made every
    temperature vanish from the dashboard the moment fans were fixed. This
    mirrors corsair-fanctl's own history chart, which made the same change.
    """
    ids: list = []

    def add(sensor_id) -> None:
        if isinstance(sensor_id, str) and sensor_id and sensor_id not in ids:
            ids.append(sensor_id)

    config = state.get("config") if isinstance(state.get("config"), dict) else {}
    fans = config.get("fans") if isinstance(config.get("fans"), list) else []
    for fan in fans:
        if isinstance(fan, dict):
            for sensor_id in fan.get("sensors") or []:
                add(sensor_id)
    ui = config.get("ui") if isinstance(config.get("ui"), dict) else {}
    for sensor_id in ui.get("chart_sensors") or []:
        add(sensor_id)
    return ids


def shape(state: dict, source: str = "fanctl-selected",
          explicit: list | None = None) -> dict:
    """Build the temperature panel from a fan controller snapshot."""
    catalog = state.get("sensors") if isinstance(state.get("sensors"), list) else []
    labels = {entry.get("id"): entry.get("label") or entry.get("id")
              for entry in catalog if isinstance(entry, dict) and entry.get("id")}
    kinds = {entry.get("id"): entry.get("source") or ""
             for entry in catalog if isinstance(entry, dict) and entry.get("id")}
    temps = state.get("temps") if isinstance(state.get("temps"), dict) else {}

    if source == "all":
        ids = [entry.get("id") for entry in catalog
               if isinstance(entry, dict) and entry.get("id")]
    elif source == "list":
        ids = [i for i in (explicit or []) if isinstance(i, str)]
    else:
        ids = selected_sensor_ids(state)

    # Which fans each sensor drives, so the dashboard can say why it matters.
    config = state.get("config") if isinstance(state.get("config"), dict) else {}
    fan_configs = config.get("fans") if isinstance(config.get("fans"), list) else []
    used_by: dict = {}
    for fan in fan_configs:
        if not isinstance(fan, dict) or not fan.get("enabled"):
            continue
        name = fan.get("name") or f"Fan {fan.get('index')}"
        for sensor_id in fan.get("sensors") or []:
            used_by.setdefault(sensor_id, []).append(name)

    limits = state.get("limits") if isinstance(state.get("limits"), dict) else {}
    devices = {entry.get("id"): entry.get("kind") for entry in catalog if isinstance(entry, dict)}

    def limit(sensor_id: str, field: str):
        """What the kind of device behind a sensor reports or is set to."""
        kind = limits.get(devices.get(sensor_id))
        value = kind.get(field) if isinstance(kind, dict) else None
        return value if _is_number(value) else None

    storage = _shape_storage(state)
    drive_limit = min((d["temperature_threshold"] for d in storage["drives"]
                       if _is_number(d.get("temperature_threshold"))), default=None)

    sensors = []
    for sensor_id in ids:
        value = temps.get(sensor_id)
        sensors.append({
            "id": sensor_id,
            "label": labels.get(sensor_id, sensor_id),
            "kind": kinds.get(sensor_id, ""),
            "value": value if isinstance(value, (int, float)) else None,
            "fans": used_by.get(sensor_id, []),
            "device": devices.get(sensor_id) or "",
            # The temperature the device is built for. Version 1 of the fan
            # program reports it for the drives only.
            "limit": limit(sensor_id, "reported")
                     or (drive_limit if sensor_id.startswith("arcconf:") else None),
        })

    fans = []
    live = {f.get("index"): f for f in (state.get("fans") or [])
            if isinstance(f, dict)}
    device_fans = {}
    device = state.get("device") if isinstance(state.get("device"), dict) else {}
    for entry in (device.get("fans") or []):
        if isinstance(entry, dict):
            device_fans[entry.get("index")] = entry
    for fan in fan_configs:
        if not isinstance(fan, dict):
            continue
        index = fan.get("index")
        snapshot = live.get(index) or {}
        hardware = device_fans.get(index) or {}
        two_wire = snapshot.get("two_wire", fan.get("two_wire")) is True
        connected = bool(snapshot.get("connected", hardware.get("connected")))
        until = snapshot.get("until")
        full = [limit(sid, "full") for sid in fan.get("sensors") or [] if isinstance(sid, str)]
        fans.append({
            "index": index,
            "name": fan.get("name") or f"Fan {index}",
            "mode": fan.get("mode"),
            "enabled": bool(fan.get("enabled")),
            "connected": connected,
            "two_wire": two_wire,
            "state": fan_state(connected, two_wire, snapshot),
            "missing": _missing_names(snapshot.get("missing")),
            "manual": bool(snapshot.get("override")),
            "until": until if _is_number(until) else None,
            "permanent": snapshot.get("permanent") is True,
            "manual_seconds": (snapshot["manual_seconds"]
                               if _is_number(snapshot.get("manual_seconds")) else None),
            "type": hardware.get("type") or "",
            "rpm": snapshot.get("rpm"),
            "duty": snapshot.get("duty"),
            "control_temp": snapshot.get("control_temp"),
            "reason": snapshot.get("reason") or "",
            # What the detail view needs to draw the fan's curve and explain
            # which readings drive it.
            "sensors": [sid for sid in (fan.get("sensors") or []) if isinstance(sid, str)],
            "sensor_labels": [labels.get(sid, sid) for sid in (fan.get("sensors") or [])
                              if isinstance(sid, str)],
            "mix": fan.get("mix") or "max",
            "curve": _clean_curve(fan.get("curve")),
            "fixed_duty": fan.get("fixed_duty"),
            "min_duty": fan.get("min_duty"),
            "max_duty": fan.get("max_duty"),
            "stop_below": fan.get("stop_below"),
            # From here on the fan runs at 100 %, whatever its curve says.
            "full_from": min((v for v in full if v is not None), default=None),
        })

    api = api_number(state)
    return {
        "api": api,
        # Since version 2.1 a manual speed can also have no time limit.
        "no_limit": any("permanent" in fan for fan in live.values()),
        "notice": (f"The fan program uses a newer exchange format ({state['api']}) than this "
                   "program knows. Values are shown, changes are switched off."
                   if api > KNOWN_API else None),
        "connected": bool(state.get("connected")),
        "version": state.get("version") or "",
        "error": state.get("error") or state.get("warning") or None,
        "sensors": sensors,
        "fans": fans,
        "count": count_fans(fans),
        "alarms": shape_alarms(state),
        "limits": limits,
        "storage": storage,
        "nics": shape_nics(state),
    }


def fan_state(connected: bool, two_wire: bool, live: dict) -> str:
    """One word for what is known about a fan.

    ``turning``    it reports a speed
    ``stopped``    the fan program says that it should turn and does not
    ``two_wire``   it has no speed wire and was marked so in the fan program
    ``no_signal``  it is powered and reports no speed; the reason is not known
    ``off``        it is not powered, so 0 rpm is right
    ``absent``     nothing is connected
    """
    if not connected:
        return "absent"
    if two_wire:
        return "two_wire"
    if live.get("stopped"):
        return "stopped"
    if _is_number(live.get("rpm")) and live["rpm"] > 0:
        return "turning"
    if _is_number(live.get("duty")) and live["duty"] <= 0:
        return "off"
    return "no_signal"


def _missing_names(raw) -> list:
    """The sensors of a fan that no longer answer, by name."""
    names = []
    for item in raw if isinstance(raw, list) else []:
        name = (item.get("label") or item.get("id")) if isinstance(item, dict) else item
        if isinstance(name, str):
            names.append(name[:100])
    return names


def count_fans(fans: list) -> dict:
    """How many fans are in which state, and the names of the stopped ones."""
    counts = {word: 0 for word in ("turning", "stopped", "two_wire", "no_signal", "off", "absent")}
    for fan in fans:
        counts[fan["state"]] += 1
    counts["stopped_names"] = [fan["name"] for fan in fans if fan["state"] == "stopped"]
    return counts


def shape_alarms(state: dict) -> list:
    """The alarms of fan program 2, reduced to the fields the page shows."""
    alarms = []
    for item in state.get("alarms") if isinstance(state.get("alarms"), list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        alarms.append({
            "id": str(item.get("id") or item["text"])[:100],
            "level": "bad" if item.get("level") == "bad" else "warn",
            "text": item["text"][:300],
            "since": item.get("since") if _is_number(item.get("since")) else None,
            "fan": item.get("fan") if isinstance(item.get("fan"), int) else None,
        })
    return alarms


def loop_problem(state: dict) -> str | None:
    """Why the values are old although the fan program answered, if they are."""
    age = state.get("loop_age")
    if api_number(state) >= 2 and "loop_age" in state and not _is_number(age):
        return "The fan program answers, but its fan control does not run"
    if _is_number(age) and age > LOOP_LIMIT:
        return f"The fan control has not run for {age:.0f} seconds"
    return None


def shape_nics(state: dict):
    """The host's physical NICs, or None from a fan app too old to say."""
    raw = state.get("nics")
    if not isinstance(raw, list):
        return None
    nics = []
    for nic in raw:
        if not isinstance(nic, dict) or not isinstance(nic.get("name"), str):
            continue
        speed = nic.get("speed_mbit")
        nics.append({
            "name": nic["name"][:32],
            "up": bool(nic.get("up")),
            "speed_mbit": speed if isinstance(speed, int) and not isinstance(speed, bool)
                          and speed > 0 else None,
        })
    return nics


def link_capacity(nics) -> int | None:
    """Total speed of the NICs that are connected, in Mbit/s.

    Proxmox's node traffic counts every physical interface, so the gauge's
    full scale is their sum. A NIC without a cable adds nothing until it is
    plugged in, and then the scale grows by its speed on the next poll.
    """
    if not isinstance(nics, list):
        return None
    total = sum(n["speed_mbit"] for n in nics if n.get("up") and n.get("speed_mbit"))
    return total or None


def _clean_curve(raw) -> list:
    """[[temp, duty], ...] with anything malformed dropped."""
    points = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            try:
                points.append([float(item[0]), float(item[1])])
            except (TypeError, ValueError):
                continue
    points.sort(key=lambda p: p[0])
    return points


def shape_history(samples: list, sensor_ids: list, fan_indexes: list) -> dict:
    """Turn the fan app's samples into parallel series keyed for the charts.

    Each sample is {t, temps: {id: C}, rpm: {index: rpm}, duty: {index: %}}.
    JSON turns the integer fan indexes into strings, so both are accepted and
    the output is keyed by string. Only the sensors and fans the dashboard can
    show are kept, which keeps a ten-hour payload small.
    """
    out = {"time": [],
           "temps": {sid: [] for sid in sensor_ids},
           "rpm": {str(i): [] for i in fan_indexes},
           "duty": {str(i): [] for i in fan_indexes}}
    for sample in samples if isinstance(samples, list) else []:
        if not isinstance(sample, dict) or not isinstance(sample.get("t"), (int, float)):
            continue
        out["time"].append(round(float(sample["t"]), 1))
        temps = sample.get("temps") if isinstance(sample.get("temps"), dict) else {}
        rpm = sample.get("rpm") if isinstance(sample.get("rpm"), dict) else {}
        duty = sample.get("duty") if isinstance(sample.get("duty"), dict) else {}
        for sid in sensor_ids:
            value = temps.get(sid)
            out["temps"][sid].append(value if isinstance(value, (int, float)) else None)
        for index in fan_indexes:
            key = str(index)
            for name, source in (("rpm", rpm), ("duty", duty)):
                value = source.get(key, source.get(index))
                out[name][key].append(value if isinstance(value, (int, float)) else None)
    return out


def _shape_storage(state: dict) -> dict:
    """The drive table from the fan controller's Storage panel, if present."""
    storage = state.get("storage") if isinstance(state.get("storage"), dict) else {}
    if not storage.get("enabled"):
        return {"enabled": False, "drives": []}
    drives = []
    for drive in storage.get("drives") or []:
        if not isinstance(drive, dict):
            continue
        drives.append({
            "slot": drive.get("slot"),
            "path": drive.get("path"),
            "model": drive.get("model"),
            "temperature": drive.get("temperature"),
            "temperature_max": drive.get("temperature_max"),
            "temperature_threshold": drive.get("temperature_threshold"),
            "usage_remaining": drive.get("usage_remaining"),
            "smart_warning": bool(drive.get("smart_warning")),
        })
    return {
        "enabled": True,
        "error": storage.get("error"),
        "stale": bool(storage.get("stale")),
        "age": storage.get("age") if _is_number(storage.get("age")) else None,
        "drives": drives,
    }
