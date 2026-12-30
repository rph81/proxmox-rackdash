"""Every question on its own, with an honest age (R2, R7, R8), and the fan
program in both versions (R3, R6, R+2, R+7)."""

from __future__ import annotations

import json
import logging
import threading
import time

from testkit import (NODE, PVE, Clock, FakeServer, check, close, fan_state, folder, pve_answers,
                     refused, settings_file, wait_until)

from rackdash import collector as collector_module, fanctl
from rackdash.collector import Collector
from rackdash.sources import Source, SourceError, overall

logging.disable(logging.CRITICAL)


def _poll(collector, *names):
    for name in names or list(collector.sources):
        if collector.sources[name].enabled:
            collector.sources[name].poll()
    return collector.snapshot()


def test_source_ages():
    print("sources: age, old and fault")
    clock, answer = Clock(), {"value": 1}

    def fetch():
        if isinstance(answer["value"], Exception):
            raise answer["value"]
        return answer["value"]
    source = Source("node", "Server", fetch, 2.0, "proxmox", essential=True, clock=clock)
    status = lambda: overall({"node": source.report()}, {"node"})
    check("before the first answer", (status()["level"], source.report()["age"]), ("starting", None))
    source.poll()
    clock.advance(1.5)
    report = source.report()
    check("current", (report["ok"], report["stale"], report["age"], status()["level"]),
          (True, False, 1.5, "ok"))
    answer["value"] = SourceError("no answer")
    source.poll()
    clock.advance(4)
    report = source.report()
    check("a failure keeps the value and marks it as old at once",
          (source.value, report["ok"], report["stale"], report["age"], report["error"]),
          (1, False, True, 5.5, "no answer"))
    check("overall: old values", status()["level"], "old")
    close("since when", time.time() - report["since"], 4.0, 0.2)
    clock.advance(60)
    source.poll()
    check("an essential source silent for a minute is a fault", status()["level"], "fault")
    check("the status names cause and age", status()["text"], "Server: no answer. Last answer 66 s ago.")
    answer["value"] = 2
    source.poll()
    check("recovered", (source.value, status()["level"]), (2, "ok"))
    clock.advance(30)
    check("silence without an error counts as old too",
          (source.report()["stale"], source.report()["error"]), (True, "no answer for too long"))
    answer["value"] = KeyError("surprise")
    check("an unexpected error is an error, not a crash", source.poll(), False)
    check("and is shown", "KeyError" in source.report()["error"])

    never = Source("disks", "Drives", fetch, 300.0, "proxmox", clock=clock)
    never.poll()
    check("never answered is a fault", overall({"d": never.report()}, set())["level"], "fault")
    check("asked again soon, not in five minutes (R8)", never.delay() <= 15.0)
    off = Source("fan", "Fans", fetch, 2.0, "fan", enabled=lambda: False)
    check("a source that is switched off is no problem",
          overall({"f": off.report()}, set())["level"], "ok")


def test_source_stuck():
    print("sources: a hanging reader is noticed (R+6)")
    clock = Clock()
    source = Source("node", "Server", lambda: 1, 2.0, "proxmox", busy_seconds=30, clock=clock)
    check("fresh", source.stuck, False)
    clock.advance(31)
    check("too long without a step", source.stuck, True)


def test_one_failure_blocks_nothing():
    print("sources: one failing question blocks nothing (R2)")
    with folder() as tmp, FakeServer(pve_answers()) as pve:
        c = Collector(settings_file(tmp, pve=pve.url))
        check("all current", _poll(c)["status"]["level"], "ok")
        pve.modes[NODE + "/storage"] = 500
        pve.answers[PVE + "/cluster/resources"]["data"][0]["name"] = "renamed"
        pve.answers[NODE + "/tasks"]["data"][0]["type"] = "qmstart"
        shot = _poll(c)
        check("guests and tasks go on", (shot["guests"][0]["name"], shot["tasks"][0]["type"]),
              ("renamed", "qmstart"))
        check("the last storage values stay", shot["storage"][0]["name"], "local")
        check("the screen does not say that all is well",
              (shot["status"]["level"], shot["status"]["problems"][0]["source"]), ("old", "storage"))
        for name in ("guests", "storage", "tasks", "network", "history", "disks", "version", "node"):
            path = {"guests": PVE + "/cluster/resources", "network": NODE + "/netstat",
                    "history": NODE + "/rrddata", "disks": NODE + "/disks/list",
                    "version": PVE + "/version", "node": NODE + "/status"}.get(name, f"{NODE}/{name}")
            pve.modes = {path: 500}
            stale = [n for n, r in _poll(c)["sources"].items() if r["stale"]]
            check(f"only {name} is old when only it fails", stale, [name])
        pve.modes = {PVE + "/nodes": 500}
        _poll(c)
        check("the list of nodes is not needed again", _poll(c)["status"]["level"], "ok")
        pve.modes = {}
        check("all current again", _poll(c)["status"]["level"], "ok")


def test_one_slow_answer_blocks_nothing():
    print("sources: a hanging answer blocks nothing (R2)")
    with folder() as tmp, FakeServer(pve_answers()) as pve:
        pve.hold[NODE + "/storage"] = threading.Event()
        c = Collector(settings_file(tmp, pve=pve.url))
        c.start()
        try:
            check("everything else arrives while storage hangs",
                  wait_until(lambda: all(r["ok"] for n, r in c.snapshot()["sources"].items()
                                         if n != "storage" and r["enabled"]), 1.8))
            check("storage is still waiting", c.snapshot()["sources"]["storage"]["age"], None)
            check("the program itself is healthy", c.problem(), None)
            pve.hold.pop(NODE + "/storage").set()
            check("storage arrives when it answers",
                  wait_until(lambda: c.snapshot()["sources"]["storage"]["ok"], 5))
        finally:
            c.stop()
        check("stopping is not healthy", c.problem(), "stopping")


def test_cut_off_answer():
    print("sources: a cut-off answer is an error (R7)")
    with folder() as tmp, FakeServer(pve_answers()) as pve:
        c = Collector(settings_file(tmp, pve=pve.url))
        _poll(c)
        pve.modes["*"] = "cut"
        shot = _poll(c)
        check("every value is marked as old",
              all(r["stale"] for r in shot["sources"].values() if r["group"] == "proxmox"))
        check("the values are still there", (shot["guests"][0]["name"], shot["system"]["node"]),
              ("demo", "pve"))
        check("Proxmox is not reported as fine", (shot["proxmox"]["ok"], shot["status"]["level"]),
              (False, "old"))
        check("the reason is named", "cut off" in shot["proxmox"]["error"])
        for mode, word in (("garbage", "not valid JSON"), (401, "did not accept the key"),
                           (403, "PVEAuditor")):
            pve.modes["*"] = mode
            check(f"{mode}: named", word in _poll(c, "node")["proxmox"]["error"])
        check("one cause, one sentence", len(_poll(c)["status"]["causes"]), 1)
        pve.modes.clear()
        pve.answers[NODE + "/disks/list"] = {"data": None}
        check("an answer of the wrong kind is no empty list",
              (_poll(c, "disks")["sources"]["disks"]["stale"], len(c.snapshot()["disks"])), (True, 1))


def test_failed_drive_query():
    print("sources: a failed drive query keeps the list (R8)")
    with folder() as tmp, FakeServer(pve_answers()) as pve:
        c = Collector(settings_file(tmp, pve=pve.url))
        _poll(c)
        pve.modes[NODE + "/disks/list"] = 500
        shot = _poll(c, "disks")
        check("the drives stay", [d["path"] for d in shot["disks"]], ["/dev/sda"])
        check("with an age and a message", (shot["sources"]["disks"]["stale"],
                                            shot["sources"]["disks"]["age"] is not None,
                                            "error (500)" in shot["sources"]["disks"]["error"]),
              (True, True, True))
        check("asked again within 15 s", c.sources["disks"].delay(), 15.0)
        pve.modes.clear()
        _poll(c, "disks")
        check("then every five minutes again", c.sources["disks"].delay(), 300.0)


def test_talkers():
    print("sources: rates of the guests")
    with folder() as tmp, FakeServer(pve_answers()) as pve:
        c = Collector(settings_file(tmp, pve=pve.url))
        check("nothing to compare with yet", _poll(c)["talkers"], [])
        pve.answers[NODE + "/netstat"]["data"][0].update({"in": 5010, "out": 1005})
        time.sleep(0.05)
        talkers = _poll(c, "network")["talkers"]
        check("named and positive", (talkers[0]["name"], talkers[0]["in"] > talkers[0]["out"] > 0),
              ("demo", True))
        pve.answers[NODE + "/netstat"]["data"][0].update({"in": 1, "out": 1})
        check("a restarted guest is skipped", _poll(c, "network")["talkers"], [])


def test_detail_views():
    print("sources: views on demand")
    with folder() as tmp, FakeServer(pve_answers()) as pve:
        c = Collector(settings_file(tmp, pve=pve.url))
        check("one guest", c.guest("lxc", 101)["status"]["name"], "demo")
        asked = len(pve.requests)
        c.guest("lxc", 101)
        check("asked once in two seconds", len(pve.requests), asked)
        check("a longer history", c.rrd("day")["cpu"], [50.0])
        pve.modes["*"] = 500
        refused("a failure is an error", SourceError, lambda: c.rrd("week"), "500")


def test_fan_versions():
    print("fan program: stopped, two-wire and no signal (R6, R+7)")
    states = lambda shaped: [f["state"] for f in shaped["fans"]]
    new = fanctl.shape(fan_state(2))
    check("version 2 names each state", states(new), ["turning", "stopped", "two_wire", "absent"])
    check("only one is counted as turning", new["count"]["turning"], 1)
    check("the stopped one has a name", new["count"]["stopped_names"], ["Rear"])
    check("the two-wire one is counted as such", new["count"]["two_wire"], 1)
    old = fanctl.shape(fan_state(None))
    check("version 1: 0 rpm is no speed signal, never turning", states(old),
          ["turning", "no_signal", "no_signal", "absent"])
    check("version 1: counted that way", (old["count"]["turning"], old["count"]["no_signal"]), (1, 2))
    idle = fan_state(None)
    idle["fans"][1]["duty"] = 0
    check("0 rpm without power is simply off", states(fanctl.shape(idle))[1], "off")
    check("format numbers", [fanctl.api_number(s) for s in
                             ({}, {"api": 1}, {"api": 2}, {"api": 7}, {"api": "x"}, {"api": True})],
          [1, 1, 2, 7, 3, 3])
    future = fanctl.shape(fan_state(9))
    check("an unknown number is read with a notice", (len(future["fans"]), "newer" in future["notice"]),
          (4, True))
    check("known numbers have no notice", (new["notice"], old["notice"]), (None, None))
    check("alarms are passed on", new["alarms"], [
        {"id": "fan-2-stopped", "level": "bad", "text": "Rear has stopped", "since": 900.0, "fan": 2}])
    lost = fan_state(2)
    lost["fans"][0]["missing"] = [{"id": "arcconf:1:max", "label": "Hottest drive", "since": 900.0,
                                   "last": 41.0}, {"id": "cpro:temp1"}, 5, {}]
    check("sensors that no longer answer have names", fanctl.shape(lost)["fans"][0]["missing"],
          ["Hottest drive", "cpro:temp1"])
    check("malformed alarms are dropped",
          fanctl.shape(fan_state(2, alarms=["x", {"level": "bad"}, {"text": 5}]))["alarms"], [])
    check("a control that does not run", [fanctl.loop_problem(fan_state(2, loop_age=a)) is None
                                          for a in (1.0, 300.0, None)], [True, False, False])
    check("version 1 is not asked for that", fanctl.loop_problem(fan_state(None)), None)


def _fan_program(api, **changes):
    server = FakeServer({"/api/state": fan_state(api, **changes), "/api/history": {"samples": []},
                         "/api/fan/1": {"ok": True}})
    server.answers.update({f"/api/fan/{i}/override": {"ok": True} for i in range(1, 5)})
    return server


def test_fan_changes():
    print("fan program: a manual speed (R+2, R+7)")
    with folder() as tmp, _fan_program(2) as fan:
        c = Collector(settings_file(tmp, fan=fan.url))
        shot = _poll(c, "fan")
        check("offered with version 2", shot["temps"]["manual"]["offered"])
        check("reading needs no key and sends none", fan.saw("demo-fan-key"), False)
        c.set_fan(1, {"duty": 55, "seconds": 3600})
        method, path, headers, body = fan.requests[-1]
        check("sent with its end", (method, path, body),
              ("POST", "/api/fan/1/override", {"duty": 55, "seconds": 3600}))
        check("with the key", headers.get("Authorization"), "Bearer demo-fan-key")
        check("kept inside the limits of the fan",
              (c.set_fan(1, {"duty": 0, "seconds": 60})["duty"],
               c.set_fan(1, {"duty": 100, "seconds": 60})["duty"]), (20, 90))
        for time in ({"permanent": True}, {"keep": True}):
            refused(f"{time} needs version 2.1", SourceError,
                    lambda: c.set_fan(1, {"duty": 50, **time}), "2.1")
        fan.answers["/api/state"]["fans"][0].update(override=True, permanent=True)
        shot = _poll(c, "fan")["temps"]
        check("without a time limit since 2.1", (shot["manual"]["no_limit"], shot["fans"][0]["permanent"],
              shot["fans"][1]["permanent"]), (True, True, False))
        for time in ({"permanent": True}, {"keep": True}):
            c.set_fan(1, {"duty": 50, **time})
            check(f"{time} is passed on", fan.requests[-1][3], {"duty": 50, **time})
        for bad in ({"duty": 50}, {"duty": 50, "permanent": "yes"},
                    {"duty": 50, "seconds": 60, "permanent": True},
                    {"duty": 50, "keep": True, "permanent": True}, {"duty": 50, "seconds": 0}, {"duty": 50, "seconds": 14401},
                    {"duty": "50", "seconds": 60}, {"duty": True, "seconds": 60},
                    {"duty": 50, "seconds": float("nan")}, {"mode": "fixed", "fixed_duty": 50}, {}):
            refused(f"refused: {bad}", ValueError, lambda: c.set_fan(1, bad))
        c.set_fan(1, {"mode": "curve"})
        check("ended early", fan.requests[-1][3], {"clear": True})
        fan.answers["/api/state"]["config"]["fans"][0]["mode"] = "fixed"
        _poll(c, "fan")
        c.set_fan(1, {"mode": "curve"})
        check("a fan with a fixed speed in its settings returns to its curve too",
              [r[1::2] for r in fan.requests[-2:]],
              [("/api/fan/1/override", {"clear": True}), ("/api/fan/1", {"mode": "curve"})])
        refused("an unknown fan", ValueError, lambda: c.set_fan(9, {"mode": "curve"}), "no such fan")
        fan.modes["/api/fan/1/override"] = 401
        refused("a wrong key is named", SourceError,
                lambda: c.set_fan(1, {"mode": "curve"}), "did not accept the key")

    with folder() as tmp, _fan_program(None) as fan:
        c = Collector(settings_file(tmp, fan=fan.url))
        manual = _poll(c, "fan")["temps"]["manual"]
        check("not offered with version 1", (manual["offered"], "version 2" in manual["reason"]),
              (False, True))
        before = len(fan.requests)
        refused("and refused", SourceError, lambda: c.set_fan(1, {"duty": 50, "seconds": 60}))
        check("nothing was sent", len(fan.requests), before)
        c.set_fan(1, {"mode": "curve"})
        check("a fan left at a fixed speed can return to its curve",
              (fan.requests[-1][1], fan.requests[-1][3]), ("/api/fan/1", {"mode": "curve"}))

    with folder() as tmp, _fan_program(9) as fan:
        c = Collector(settings_file(tmp, fan=fan.url))
        shot = _poll(c, "fan")
        check("an unknown format is shown", (shot["temps"]["ok"], len(shot["temps"]["fans"])), (True, 4))
        before = len(fan.requests)
        for change in ({"duty": 50, "seconds": 60}, {"mode": "curve"}):
            refused("but never changed", SourceError, lambda: c.set_fan(1, change), "newer")
        check("nothing was sent", len(fan.requests), before)


def test_fan_key_stays():
    print("fan program: the key belongs to one address (R3)")
    with folder() as tmp, _fan_program(2) as fan, _fan_program(2) as other:
        path = settings_file(tmp, fan=fan.url)
        c = Collector(path)
        _poll(c, "fan")
        c.update_config({"fanctl": {"url": other.url}})
        shot = _poll(c, "fan")
        check("the new address is asked", len(other.requests) > 0)
        check("manual is not offered without a key", shot["temps"]["manual"]["offered"], False)
        other.modes["/api/state"] = 401                 # "please identify yourself"
        _poll(c, "fan")
        try:
            c.set_fan(1, {"mode": "curve"})
        except SourceError:
            pass
        check("the key never reaches it", other.saw("demo-fan-key"), False)
        check("and is gone from the file", "demo-fan-key" in open(path).read(), False)
        c.update_config({"fanctl": {"url": fan.url}})
        check("going back does not bring it back", c.config["fanctl"]["token"], "")
        c.update_config({"fanctl": {"token": "entered-again"}})
        _poll(c, "fan")
        check("entered again, it works", c.snapshot()["temps"]["manual"]["offered"])
        check("it is never shown", "entered-again" in json.dumps(c.snapshot()), False)

    with folder() as tmp, _fan_program(None) as fan:     # version 1 with a password
        fan.modes["/api/state"] = lambda h: h._send(
            json.dumps(fan.answers["/api/state"]).encode(), 200) \
            if h.headers.get("X-Auth-Token") == "demo-fan-key" else h._send(b"{}", 401)
        c = Collector(settings_file(tmp, fan=fan.url))
        check("version 1 with a password still works", _poll(c, "fan")["temps"]["ok"])


def test_fan_values_grow_old():
    print("fan program: old values and faults in one list")
    grace, collector_module.FAULT_GRACE = collector_module.FAULT_GRACE, -1.0
    with folder() as tmp, _fan_program(2) as fan, FakeServer(pve_answers()) as pve:
        c = Collector(settings_file(tmp, pve=pve.url, fan=fan.url))
        shot = _poll(c)
        check("values are current, and yet something is wrong",
              (shot["status"]["level"], [(f["level"], f["text"], f["since"]) for f in shot["faults"]]),
              ("ok", [("bad", "Rear has stopped", 900.0)]))
        check("network cards from the fan program", _poll(c)["system"]["net"]["link_mbit"], 1000)
        fan.answers["/api/state"] = fan_state(2, loop_age=300.0, fans=[], temps={})
        shot = _poll(c, "fan", "nics")
        check("a control that stands still leaves the last values, marked as old",
              (shot["temps"]["ok"], shot["temps"]["stale"], len(shot["temps"]["fans"])), (False, True, 4))
        check("the network cards share the cause", len(shot["status"]["causes"]), 1)
        pve.modes[NODE + "/storage"] = 500
        collector_module.FAULT_GRACE = grace
        shot = _poll(c, "storage")
        check("one failed question is marked as old, but is no fault yet",
              (shot["sources"]["storage"]["stale"], [f["id"] for f in shot["faults"]]),
              (True, ["alarm:fan-2-stopped"]))
        collector_module.FAULT_GRACE = -1.0
        shot = _poll(c, "storage")
        check("the worst first", [f["level"] for f in shot["faults"]], ["bad", "warn", "warn"])
        check("an alarm that cannot be confirmed says so", "last known" in shot["faults"][0]["text"])
        check("every fault has text, level and since",
              all(f["text"] and f["level"] in ("warn", "bad") and f["since"] for f in shot["faults"]))
        check("and an id that stays", [f["id"] for f in shot["faults"]],
              [f["id"] for f in _poll(c)["faults"]])
        fan.answers["/api/state"] = fan_state(2, alarms=[])
        pve.modes.clear()
        check("empty when all is well", _poll(c)["faults"], [])
        fan.answers["/api/state"] = fan_state(None, warning="A sensor is missing")
        check("the message of version 1 is a fault too", _poll(c, "fan")["faults"][0]["text"],
              "A sensor is missing")
        del fan.answers["/api/state"]["nics"]
        c._nics = (time.monotonic() - 61, c._nics[1])
        _poll(c, "fan")
        check("missing network cards are old on their own",
              [n for n, r in _poll(c, "nics")["sources"].items() if r["stale"]], ["nics"])


def test_no_fan_program():
    print("fan program: not used")
    with folder() as tmp, FakeServer(pve_answers()) as pve:
        c = Collector(settings_file(tmp, pve=pve.url))
        shot = _poll(c)
        check("that is no fault", (shot["status"]["level"], shot["faults"], shot["temps"]["enabled"]),
              ("ok", [], False))
        refused("and cannot be changed", SourceError, lambda: c.set_fan(1, {"mode": "curve"}))


def test_server_changed():
    print("sources: values of another server do not stay")
    with folder() as tmp, FakeServer(pve_answers()) as pve:
        c = Collector(settings_file(tmp, pve=pve.url))
        _poll(c)
        c.update_config({"proxmox": {"interval": 5}})
        check("another interval keeps the values", len(c.snapshot()["guests"]), 1)
        release = pve.hold[PVE + "/cluster/resources"] = threading.Event()
        late = threading.Thread(target=c.sources["guests"].poll)
        late.start()
        wait_until(lambda: pve.paths()[-1] == PVE + "/cluster/resources")
        c.update_config({"proxmox": {"node": "other"}})
        check("another node clears them", c.snapshot()["guests"], [])
        release.set()
        late.join()
        check("a late answer of the old one is dropped", c.snapshot()["guests"], [])
