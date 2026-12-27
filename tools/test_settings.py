"""The settings file: nothing is lost, whatever happens to it (R1)."""

from __future__ import annotations

import json
import os
import stat

from testkit import check, folder, refused, settings_file

from rackdash import config as cfg, files, settings as settings_module
from rackdash.settings import Conflict, Settings, SettingsError


def _names(directory):
    return sorted(os.listdir(directory))


def _damaged(directory):
    return [n for n in _names(directory) if ".damaged-" in n]


def test_settings_damaged_file():
    print("settings: a damaged file (R1)")
    for label, damage in (("cut off", lambda raw: raw[:-20]), ("empty", lambda raw: b""),
                          ("invalid characters", lambda raw: b'{"a":"\xff"}'),
                          ("not an object", lambda raw: b"[1, 2]"),
                          ("a section of the wrong kind", lambda raw: b'{"proxmox": "x"}')):
        with folder() as tmp:
            path = settings_file(tmp, pve="https://192.0.2.10:8006", start_page="vms")
            Settings(path)                              # makes the copy
            raw = damage(open(path, "rb").read())
            open(path, "wb").write(raw)
            opened = Settings(path)
            check(f"{label}: the last good copy is used",
                  (opened.config["proxmox"]["host"], opened.config["proxmox"]["token_secret"],
                   opened.config["ui"]["start_page"]),
                  ("https://192.0.2.10:8006", "demo-pve-secret", "vms"))
            kept = _damaged(tmp)
            check(f"{label}: the damaged file is kept as it was",
                  [open(os.path.join(tmp, n), "rb").read() for n in kept], [raw])
            check(f"{label}: and it is reported", "damaged" in (opened.warning or ""))
            check(f"{label}: the next start is normal", (Settings(path).warning, len(_damaged(tmp))),
                  (None, 1))


def test_settings_no_copy():
    print("settings: damaged and no copy")
    with folder() as tmp:
        path = settings_file(tmp, pve="https://192.0.2.10:8006")
        open(path, "w").write("{")
        opened = Settings(path)
        check("safe values are used", opened.config, cfg.default_config())
        check("and it says so", "standard values" in opened.warning)
        opened.change(lambda c: cfg.merge(c, {"ui": {"start_page": "temps"}}))
        check("the message stays after a change", "standard values" in opened.warning)
        check("the damaged file is still there", len(_damaged(tmp)), 1)
        open(path, "w").write("{")
        open(path + ".bak", "w").write("{")
        check("a damaged copy does not stop the start",
              Settings(path).config["proxmox"]["host"], "")


def test_settings_start_writes_nothing():
    print("settings: the start does not write")
    with folder() as tmp:
        path = settings_file(tmp)
        os.chmod(path, 0o600)
        text = json.dumps({"ui": {"start_page": "temps"}, "mine": 1})
        open(path, "w").write(text)
        before = os.stat(path)
        Settings(path)
        after = os.stat(path)
        check("the file is untouched", (after.st_ino, after.st_mtime_ns, open(path).read()),
              (before.st_ino, before.st_mtime_ns, text))
        new = os.path.join(tmp, "new")
        os.mkdir(new)
        fresh = Settings(os.path.join(new, "config.json"))
        check("a new installation starts with standard values and no message",
              (fresh.config, fresh.warning, _names(new)), (cfg.default_config(), None, []))
        looking = settings_file(tmp)
        open(looking, "w").write("{")
        names = _names(tmp)
        Settings(looking, read_only=True)
        check("a command that only looks changes nothing", _names(tmp), names)


def test_settings_missing_file():
    print("settings: the file is missing")
    with folder() as tmp:
        path = settings_file(tmp, pve="https://192.0.2.10:8006")
        Settings(path)
        os.unlink(path)
        opened = Settings(path)
        check("the copy is used", opened.config["proxmox"]["host"], "https://192.0.2.10:8006")
        check("with a message", "missing" in opened.warning)
        check("and the file is back", os.path.exists(path))


def test_settings_unreadable_file():
    print("settings: a file of another user")
    with folder() as tmp:
        path = settings_file(tmp, start_page="vms")
        Settings(path)
        real = cfg.load
        # Root can read everything, so the refusal is simulated.
        def load(name):
            if name == path:
                raise PermissionError(13, "Permission denied")
            return real(name)
        settings_module.config_module.load = load
        try:
            opened = Settings(path)
            check("the copy is used", opened.config["ui"]["start_page"], "vms")
            check("the file is left alone", _damaged(tmp), [])
            refused("and never replaced", SettingsError, lambda: opened.change(lambda c: c),
                    "cannot be read")
        finally:
            settings_module.config_module.load = real


def test_settings_full_disk():
    print("settings: a full disk")
    with folder() as tmp:
        path = settings_file(tmp, start_page="vms")
        opened = Settings(path)
        real = files.write_private

        def full(*args):
            raise OSError(28, "No space left on device")
        files.write_private = full
        try:
            refused("not saved is said", SettingsError,
                    lambda: opened.change(lambda c: cfg.merge(c, {"ui": {"start_page": "temps"}})),
                    "no space left")
            check("the settings in use did not change", opened.config["ui"]["start_page"], "vms")
            check("the start works without space", Settings(path).config["ui"]["start_page"], "vms")
        finally:
            files.write_private = real
        check("the file is complete", cfg.load(path)["ui"]["start_page"], "vms")


def test_settings_change():
    print("settings: changes")
    with folder() as tmp:
        path = settings_file(tmp, start_page="vms")
        opened = Settings(path)
        first = opened.revision
        opened.change(lambda c: cfg.merge(c, {"ui": {"start_page": "temps"}}), first)
        check("saved", cfg.load(path)["ui"]["start_page"], "temps")
        check("the copy is the last good one", cfg.load(path + ".bak")["ui"]["start_page"], "temps")
        check("only the owner can read both",
              {stat.S_IMODE(os.stat(p).st_mode) for p in (path, path + ".bak")}, {0o600})
        check("no temporary files", [n for n in _names(tmp) if n.startswith(".")], [])
        refused("an older revision is refused", Conflict,
                lambda: opened.change(lambda c: cfg.default_config(), first))
        check("and nothing changed", opened.config["ui"]["start_page"], "temps")
        check("the revision survives a restart", Settings(path).revision, opened.revision)

        edited = cfg.merge(opened.config, {"proxmox": {"node": "second"}})
        cfg.save(path, edited)                          # by hand, while the service runs
        opened.change(lambda c: cfg.merge(c, {"ui": {"start_page": "proxmox"}}))
        saved = cfg.load(path)
        check("an edit by hand is not undone", (saved["proxmox"]["node"], saved["ui"]["start_page"]),
              ("second", "proxmox"))
        open(path, "w").write("{ broken by hand")
        opened.change(lambda c: cfg.merge(c, {"ui": {"start_page": "temps"}}))
        check("a broken edit is kept aside, not overwritten",
              [open(os.path.join(tmp, n)).read() for n in _damaged(tmp)], ["{ broken by hand"])
        check("and the change is saved", cfg.load(path)["proxmox"]["node"], "second")


def test_settings_from_the_network():
    print("settings: what a request may change (R3)")
    current = cfg.normalize({
        "http": {"bind": "127.0.0.1", "port": 8080, "allowed_names": ["screen.example.org"]},
        "proxmox": {"host": "https://192.0.2.10:8006", "token_id": "a@pve!b", "token_secret": "s"},
        "fanctl": {"url": "http://192.0.2.10:8899", "token": "fan-key"}})
    changed = cfg.apply_change(current, {
        "http": {"bind": "0.0.0.0", "port": 1, "allowed_names": ["evil.example"]},
        "proxmox": {"host": "https://198.51.100.9", "token_id": "x", "token_secret": "y",
                    "verify_tls": True, "interval": 5}})
    check("address, port and names stay", changed["http"], current["http"])
    check("server and key stay", [changed["proxmox"][k] for k in
                                  ("host", "token_id", "token_secret", "verify_tls")],
          ["https://192.0.2.10:8006", "a@pve!b", "s", False])
    check("the rest is changed", changed["proxmox"]["interval"], 5.0)
    fan = lambda **patch: cfg.apply_change(current, {"fanctl": patch})["fanctl"]["token"]
    check("another fan address drops the key", fan(url="http://198.51.100.9:8899"), "")
    check("the placeholder is not a key", fan(url="http://198.51.100.9:8899", token="set"), "")
    check("a key entered with it counts", fan(url="http://198.51.100.9:8899", token="new"), "new")
    check("the same address keeps the key", fan(url="http://192.0.2.10:8899/", interval=3), "fan-key")
    check("the key can be replaced", fan(token="new"), "new")
    refused("a malformed section is refused", ValueError,
            lambda: cfg.apply_change(current, {"fanctl": "x"}))

    ui = lambda **raw: cfg.normalize({"ui": raw})["ui"]["wake_on_fault"]
    check("a fault wakes the screen by default", ui(), True)
    check("that can be switched off", ui(wake_on_fault=False), False)
    check("anything but yes or no is ignored", ui(wake_on_fault="no"), True)
