"""A touchscreen whose browser is started by the desktop.

Besides the screen service there is a second way to start the browser: a line
in the autostart file of a desktop session, as the README of version 1 showed.
Such a page would be opened without the screen's own key and could not change
anything.  So the launcher (kiosk.py) is put in front of the browser there.

Only that one piece of text is inserted, and removing it restores the file
exactly.  Everything happens with the rights of the user who owns the file.
"""

from __future__ import annotations

import os
import re
import stat

from . import files, guard

KEY = ".config/rackdash-kiosk/screen.key"
SCRIPTS = ("labwc/autostart", "wayfire.ini", "lxsession/LXDE-pi/autostart",
           "lxsession/LXDE/autostart", "lxsession/rpd-labwc/autostart", "openbox/autostart")

# env finds the browser by its name, as the desktop did.
_LAUNCHER = "/opt/rackdash/current/bin/rackdash-kiosk --key {key} --port {port} -- /usr/bin/env "
_LINKED = re.compile(r"/opt/rackdash/current/bin/rackdash-kiosk --key \S+ --port \d+ -- /usr/bin/env ")


def _command(port: str) -> re.Pattern:
    """A browser that opens the dashboard of this device, not in a comment."""
    return re.compile(
        r"^(?P<before>(?!\s*#)[^\n]*?)(?<![\w./-])"
        r"(?P<browser>(?:/[\w./-]+/)?(?:chromium-browser|chromium|google-chrome(?:-stable)?)[ \t])"
        rf"(?=(?:\\\n|[^\n])*?http://(?:127\.0\.0\.1|localhost):{port}(?!\d))", re.MULTILINE)


def unlink(text: str) -> str:
    return _LINKED.sub("", text)


def link(text: str, key: str, port: int) -> str:
    """The text with the launcher in front of the browser, or unchanged."""
    # A line that has the launcher is ours, also after a change of the port.
    pattern = _command(r"\d+" if _LINKED.search(text) else str(port))
    launcher = _LAUNCHER.format(key=key, port=port)
    return pattern.sub(lambda m: m["before"] + launcher + m["browser"], unlink(text))


def candidates(home: str) -> list[str]:
    config = os.path.join(home, ".config")
    try:
        entries = sorted(os.listdir(os.path.join(config, "autostart")))
    except OSError:
        entries = []
    return [*(os.path.join(config, "autostart", name) for name in entries if name.endswith(".desktop")),
            *(os.path.join(config, name) for name in SCRIPTS)]


def _replace(path: str, text: str) -> None:
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    files.write_private(path, text)
    os.chmod(path, mode)


def update(home: str, user: str | None, port: int | None, root: str = "") -> list[tuple[str, bool]]:
    """Link (or, without a port, unlink) every start of the dashboard in this
    home folder. Returns the files concerned and whether each was changed."""
    found = []
    with files.acting_as(user):
        for path in candidates(root + home):
            try:
                text = files.read_private(path).decode("utf-8")
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, ValueError) as exc:
                print(f"{path} was not looked at: {exc}")
                continue
            new = unlink(text) if port is None else link(text, os.path.join(home, KEY), port)
            if new != text:
                _replace(path, new)
            if new != text or _LINKED.search(new):
                found.append((path, new != text))
    return found


def ensure_key(access, path: str, user: str | None) -> bool:
    """Give the screen a key unless it has one that works. A new key at each
    update would shut out the page that is open now."""
    with files.acting_as(user):
        try:
            key = files.read_private(path).decode("ascii").strip()
        except (OSError, ValueError):
            key = ""
    if key and any(guard.verify_key(key, stored) for stored in access.extra_hashes()):
        return False
    key = guard.new_key()
    with files.acting_as(user):
        files.write_private(path, key + "\n")
    access.set_kiosk_hash(guard.hash_key(key))
    return True
