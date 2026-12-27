"""Private files, also in folders that belong to somebody else: a name that is
exchanged for a link never reaches the file behind the link."""

from __future__ import annotations

import os
import stat

from testkit import check, folder, refused, settings_file

from rackdash import files
from rackdash.access import AccessFile
from rackdash.settings import Settings


def _state(path):
    info = os.lstat(path)
    return (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), info.st_ino,
            open(path, "rb").read())


class _AsRoot:
    """The code believes to be root, and the owner of the folder is another
    user. Every change of owner or mode is recorded; one by name fails."""

    def __enter__(self):
        self.real = {name: getattr(os, name) for name in
                     ("geteuid", "chown", "chmod", "lchown", "fchown", "fsync")}
        self.changed: list = []

        def by_name(*args, **options):
            raise AssertionError(f"an owner or mode was changed by name: {args}")
        os.geteuid = lambda: 0
        os.chown = os.chmod = os.lchown = by_name
        os.fchown = lambda descriptor, uid, gid: self.changed.append(
            (os.fstat(descriptor).st_ino, uid, gid))
        return self

    def __exit__(self, *exc):
        for name, value in self.real.items():
            setattr(os, name, value)


def test_files_exchanged_for_links():
    print("files: a name exchanged for a link")
    with folder() as tmp:
        shared, victim = os.path.join(tmp, "shared"), os.path.join(tmp, "victim")
        os.mkdir(shared)
        open(victim, "w").write("belongs to somebody else")
        os.chmod(victim, 0o644)
        before = _state(victim)
        path = os.path.join(shared, "config.json")

        os.symlink(victim, path)
        with _AsRoot() as root:
            files.write_private(path, "new")
        check("target is a link: the victim is unchanged", _state(victim), before)
        check("the link was replaced by the file", (os.path.islink(path), open(path).read()),
              (False, "new"))
        check("the owner was set on the new file itself",
              root.changed, [(os.stat(path).st_ino, os.stat(shared).st_uid, os.stat(shared).st_gid)])
        check("the mode as well", stat.S_IMODE(os.stat(path).st_mode), 0o600)

        # In the worst moment: written, but not yet renamed.
        with _AsRoot() as root:
            swapped = []

            def swap(descriptor):
                root.real["fsync"](descriptor)
                for name in os.listdir(shared):
                    if name.startswith(".new-"):
                        os.unlink(os.path.join(shared, name))
                        os.symlink(victim, os.path.join(shared, name))
                        swapped.append(name)
            os.fsync = swap
            files.write_private(path, "newer")
        check("the temporary file was exchanged", len(swapped), 1)
        check("temporary file is a link: the victim is unchanged", _state(victim), before)

        real, elsewhere = files.secrets.token_hex, os.path.join(shared, ".new-known")
        os.symlink(victim, elsewhere)
        files.secrets.token_hex = lambda count: "known"
        try:
            refused("a guessed temporary name is refused", FileExistsError,
                    lambda: files.write_private(path, "x"))
        finally:
            files.secrets.token_hex = real
        check("and the victim is unchanged", _state(victim), before)

        linked = os.path.join(tmp, "linked")
        os.symlink(shared, linked)
        refused("a folder that is a link is refused", OSError,
                lambda: files.write_private(os.path.join(linked, "config.json"), "x"))


def test_files_reading_links():
    print("files: links and pipes are not read")
    with folder() as tmp:
        victim, path = os.path.join(tmp, "victim"), settings_file(tmp, start_page="vms")
        Settings(path)
        open(victim, "w").write('{"ui": {"start_page": "temps"}, "key_hash": "x"}')
        before = _state(victim)
        for name in (path, path + ".bak"):
            os.unlink(name)
            os.symlink(victim, name)
        opened = Settings(path)
        check("settings and copy", opened.config["ui"]["start_page"], "overview")
        check("with a message", "cannot be read" in opened.warning)
        check("keys and certificate", AccessFile(path).key_hash(), None)
        check("the file behind the links is unchanged", _state(victim), before)
        os.unlink(path)
        os.mkfifo(path)
        refused("a pipe does not block", OSError, lambda: files.read_private(path), "regular")

        # A damaged copy put back over a link, as after a repair by hand.
        os.unlink(path)
        open(path, "w").write("{")
        os.unlink(path + ".bak")
        os.symlink(victim, path + ".bak")
        with _AsRoot():
            opened = Settings(path)
            opened.change(lambda c: c)
        check("the copy replaces the link", (os.path.islink(path + ".bak"), _state(victim)),
              (False, before))


def test_files_as_the_user():
    print("files: in a home folder with the rights of its owner")
    calls, real = [], {n: getattr(os, n) for n in ("geteuid", "seteuid", "setegid", "setgroups")}
    entry = files.pwd.getpwuid(os.getuid())
    try:
        os.geteuid = lambda: 0
        for name in ("seteuid", "setegid", "setgroups"):
            setattr(os, name, lambda value, name=name: calls.append((name, value)))
        with files.acting_as(entry.pw_name):
            inside = list(calls)
        check("root gives up its rights first, the user last",
              [inside[1], inside[2]], [("setegid", entry.pw_gid), ("seteuid", entry.pw_uid)])
        check("and takes them back afterwards", calls[3], ("seteuid", 0))
        refused("an unknown user is an error", KeyError,
                lambda: files.acting_as("no-such-user-here").__enter__())
    finally:
        for name, value in real.items():
            setattr(os, name, value)
