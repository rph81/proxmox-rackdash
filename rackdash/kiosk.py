"""Starts the browser of the touchscreen and hands it the screen's own key.

    python3 -m rackdash.kiosk --key FILE --port 8080 -- /usr/bin/chromium --kiosk ...

The key must not appear in the process list, so it cannot be part of the
address on the command line.  Instead the browser is started with a small local
file that only this user can read, and that file opens the dashboard.  The key
is in the part of the address after `#`, which a browser never sends to a
server, so it is not in any log either.  The page exchanges it for a session
and removes it from the address at once.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
import urllib.error
import urllib.request

from . import files

ADDRESS = re.compile(r"(--app=)?http://(127\.0\.0\.1|localhost):\d+(/|$)")

PAGE = """<!doctype html>
<meta charset="utf-8">
<title>rackdash</title>
<style>html {{ background: #000; }}</style>
<script>location.replace("{address}");</script>
"""


def read_key(path: str) -> str:
    """The key, or "" when there is none. The dashboard is shown either way."""
    try:
        with open(path, encoding="ascii") as handle:
            key = handle.read().strip()
    except (OSError, ValueError) as exc:
        print(f"no key for the touchscreen: {exc}", file=sys.stderr)
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        print(f"{path} does not hold a key", file=sys.stderr)
        return ""
    return key


def write_page(folder: str, port: int, key: str) -> str:
    """Write the start page, readable by this user only, and return its path."""
    path = os.path.join(folder, "rackdash-kiosk.html")
    address = f"http://127.0.0.1:{port}/?kiosk=1" + (f"#k={key}" if key else "")
    files.write_private(path, PAGE.format(address=address))
    return path


def wait_for(port: int, seconds: float) -> bool:
    """Wait until the dashboard answers, so that the first picture is not the
    browser's error page. Any answer will do."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + seconds
    while True:
        try:
            opener.open(f"http://127.0.0.1:{port}/healthz", timeout=2).close()
            return True
        except urllib.error.HTTPError:
            return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rackdash-kiosk")
    parser.add_argument("--key", required=True, help="file with the key of the touchscreen")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--wait", type=float, default=60.0)
    parser.add_argument("browser", nargs="+", help="the browser and its options, after --")
    args = parser.parse_args(argv)
    folder = os.environ.get("XDG_RUNTIME_DIR", "")
    if not os.path.isdir(folder):
        print("XDG_RUNTIME_DIR is not set to a folder", file=sys.stderr)
        return 1
    wait_for(args.port, args.wait)
    page = write_page(folder, args.port, read_key(args.key))
    # A start by the desktop still names the address that this file replaces.
    browser = [word for word in args.browser if not ADDRESS.match(word)]
    os.execv(browser[0], [*browser, f"--app=file://{page}"])
    return 0                              # not reached


if __name__ == "__main__":
    sys.exit(main())
