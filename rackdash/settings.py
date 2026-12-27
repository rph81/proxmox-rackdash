"""The settings file on disk: read safely, never overwrite what cannot be read.

Three files belong together in the settings folder:

``config.json``       the settings in use
``config.json.bak``   the last good copy
``config.json.damaged-<time>``  a file that could not be read, kept as found

Version 1 replaced an unreadable file with standard values at the next start,
which lost the server address and its key.  Here the start never writes the
settings, a damaged file is moved aside and kept, and the last good copy takes
over.  Every such event ends up in `warning`, which the screen shows.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time

from . import config as config_module

LOG = logging.getLogger("rackdash.settings")


class SettingsError(RuntimeError):
    """The settings could not be stored. The ones in use did not change."""


class Conflict(RuntimeError):
    """The settings were changed elsewhere since they were last read."""


def revision_of(cfg: dict) -> str:
    """A short name for exactly these settings; it survives a restart."""
    text = json.dumps(cfg, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


class Settings:
    def __init__(self, path: str, read_only: bool = False):
        """`read_only` is for commands that only look: nothing is moved,
        copied or written then."""
        self.path = path
        self._read_only = read_only
        self.backup = path + ".bak"
        self.warning: str | None = None
        self.warning_since: float | None = None
        self._lock = threading.Lock()
        self._unreadable: str | None = None   # why the file must not be replaced
        self._seen: tuple | None = None       # the file as last read or written
        self._lost = False                    # standard values replaced the settings
        self.config = self._open()

    @property
    def revision(self) -> str:
        return revision_of(self.config)

    # -- reading -----------------------------------------------------------

    def _stamp(self) -> tuple | None:
        try:
            info = os.lstat(self.path)
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size, info.st_ino)

    def _open(self) -> dict:
        self._unreadable = None
        stamp = self._stamp()
        try:
            cfg = config_module.load(self.path)
        except FileNotFoundError:
            return self._from_backup("The settings file was missing.", first_start=True)
        except config_module.Damaged as exc:
            LOG.error("the settings file is damaged: %s", exc)
            kept = None if self._read_only else self._set_aside()
            if kept is None:
                self._unreadable = "the damaged settings file could not be moved aside"
                return self._from_backup("The settings file is damaged.")
            return self._from_backup("The settings file is damaged. It was kept as "
                                     f"{os.path.basename(kept)}.")
        except OSError as exc:
            # Not damaged, only out of reach, for example after it was edited
            # as another user. It is left exactly where it is.
            self._unreadable = f"the settings file cannot be read ({exc.strerror or exc})"
            LOG.error("%s", self._unreadable)
            return self._from_backup("The settings file cannot be read. Check its owner.")
        self._seen = stamp
        self._refresh_backup(cfg)
        return cfg

    def _from_backup(self, reason: str, first_start: bool = False) -> dict:
        self.warning_since = time.time()
        try:
            cfg = config_module.load(self.backup)
        except FileNotFoundError:
            if first_start:
                return config_module.default_config()       # a new installation
            self._lost = True
            self.warning = f"{reason} No earlier copy exists, so standard values are in use."
            return config_module.default_config()
        except (config_module.Damaged, OSError) as exc:
            LOG.error("the last good copy cannot be read either: %s", exc)
            self._lost = True
            self.warning = f"{reason} The last good copy cannot be read either, so " \
                           "standard values are in use."
            return config_module.default_config()
        self.warning = f"{reason} The last good copy is in use."
        LOG.warning("%s", self.warning)
        if self._unreadable is None and not self._read_only:
            try:
                config_module.save(self.path, cfg)
                self._seen = self._stamp()
            except OSError as exc:
                LOG.error("the last good copy could not be put in place: %s", exc)
        return cfg

    def _set_aside(self) -> str | None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for suffix in ("", *(f"-{n}" for n in range(1, 100))):
            target = f"{self.path}.damaged-{stamp}{suffix}"
            if not os.path.lexists(target):
                try:
                    os.rename(self.path, target)
                    return target
                except OSError as exc:
                    LOG.error("the damaged settings file could not be moved: %s", exc)
                    return None
        return None

    def _refresh_backup(self, cfg: dict) -> None:
        """Keep the copy equal to the last file that was read or written well."""
        if self._read_only:
            return
        try:
            if config_module.load(self.backup) == cfg:
                return
        except (config_module.Damaged, OSError):
            pass
        try:
            config_module.save(self.backup, cfg)
        except OSError as exc:
            LOG.error("the copy of the settings could not be written: %s", exc)

    # -- writing -----------------------------------------------------------

    def change(self, apply, revision: str | None = None) -> dict:
        """Store `apply(current settings)` and only then make it current.

        `revision` is the one the change was based on; an older one raises
        `Conflict`.  A file that was edited by hand in the meantime is read
        first, so that this write does not undo the edit.
        """
        with self._lock:
            if self._unreadable is None and self._stamp() != self._seen:
                LOG.info("the settings file was changed on the disk; reading it again")
                self.config = self._open()
            if revision is not None and revision != self.revision:
                raise Conflict("The settings were changed on another device in the meantime.")
            if self._unreadable is not None:
                raise SettingsError(f"Not saved: {self._unreadable}.")
            changed = apply(self.config)
            try:
                config_module.save(self.path, changed)
            except OSError as exc:
                LOG.error("the settings could not be saved: %s", exc)
                raise SettingsError(f"Not saved: {exc.strerror or exc}.") from exc
            self._seen = self._stamp()
            self.config = changed
            if not self._lost:                 # that stays on screen until a restart
                self.warning = None
            self._refresh_backup(changed)
            return changed
