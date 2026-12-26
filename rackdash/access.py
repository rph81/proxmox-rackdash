"""What only the machine itself may decide: the RackDash key, the key of the
built-in touchscreen and which Proxmox certificate is the right one.

Both live in `access.json` next to the settings.  They are kept apart from
`config.json` for two reasons: nothing that arrives over the network is ever
written here, and the command line can change them while the service runs; the
service notices the new file by itself.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time

from . import config as config_module
from .transport import clean_fingerprint

LOG = logging.getLogger("rackdash.access")


def path_for(config_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(config_path)), "access.json")


class AccessFile:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._stamp: tuple | None = None
        self._data: dict = {}

    def _read(self) -> dict:
        """The current content. An unreadable file permits nothing: no key
        opens the settings and no certificate is accepted."""
        try:
            info = os.stat(self.path)
            stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
        except OSError:
            stamp = None
        with self._lock:
            if stamp == self._stamp:
                return self._data
            data: dict = {}
            if stamp is not None:
                try:
                    with open(self.path, encoding="utf-8") as handle:
                        parsed = json.load(handle)
                    if isinstance(parsed, dict):
                        data = parsed
                    else:
                        LOG.error("%s is malformed", self.path)
                except (OSError, ValueError) as exc:
                    LOG.error("%s cannot be read: %s", self.path, exc)
            self._data, self._stamp = data, stamp
            return data

    def _write(self, **changes) -> None:
        data = {**self._read(), **changes}
        config_module.write_private(self.path, json.dumps(data, indent=2) + "\n")

    # -- the RackDash key ---------------------------------------------------

    def key_hash(self) -> str | None:
        value = self._read().get("key_hash")
        return value if isinstance(value, str) and value else None

    def set_key_hash(self, value: str) -> None:
        self._write(key_hash=value, key_created=int(time.time()))

    # -- the key of the touchscreen -----------------------------------------
    #
    # Its own key, so that nobody has to type one on the screen and so that it
    # can be withdrawn without touching other devices. It gives no rights that
    # the RackDash key does not give.

    def extra_hashes(self) -> list[str]:
        value = self._read().get("kiosk_hash")
        return [value] if isinstance(value, str) and value else []

    def set_kiosk_hash(self, value: str | None) -> None:
        self._write(kiosk_hash=value)

    # -- the Proxmox certificate --------------------------------------------

    def fingerprint(self, host: str) -> str:
        """The stored fingerprint for `host`, or "".

        It is stored together with the address, so that a changed address is
        an unknown server and not one that merely looks different.
        """
        pin = self._read().get("proxmox")
        if not isinstance(pin, dict) or not host or pin.get("host") != host:
            return ""
        return clean_fingerprint(pin.get("sha256"))

    def set_fingerprint(self, host: str, digits: str) -> None:
        self._write(proxmox={"host": host, "sha256": digits, "stored": int(time.time())})
