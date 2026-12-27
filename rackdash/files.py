"""Reading and writing small private files, also as root in a folder that
belongs to somebody else.

The command line runs as root, but the settings folder belongs to the service
and the kiosk key lies in a user's home.  Whoever owns a folder can exchange
any name in it at any moment, for example for a link to another file.  So
nothing here changes an owner or a mode by name: the new file is created
exclusively, prepared through its open descriptor and only then renamed, and
links are never followed when reading.
"""

from __future__ import annotations

import contextlib
import errno
import os
import pwd
import secrets
import stat

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def read_private(path: str) -> bytes:
    """The content of a regular file. A link is refused, not followed."""
    try:
        # Without O_NONBLOCK a named pipe in place of the file would block.
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | _NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OSError(errno.ELOOP, "it is a link, and links are not followed", path) from exc
        raise
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(errno.EINVAL, "it is not a regular file", path)
        return handle.read()


def write_private(path: str, text: str) -> None:
    """Replace `path` in one step with a file only its owner can read.

    A crash or a full disk leaves the old file.  When root does this, the file
    goes to whoever owns the folder; the service could not read it otherwise.
    """
    directory, name = os.path.split(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW)
    temporary = f".new-{secrets.token_hex(8)}"
    try:
        # From here on every name is looked up in this very folder.
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
                             0o600, dir_fd=folder)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                if os.geteuid() == 0:
                    owner = os.fstat(folder)
                    os.fchown(handle.fileno(), owner.st_uid, owner.st_gid)
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary, dir_fd=folder)
            raise
        # The new name is only certain to survive a power cut once the folder
        # itself has been written.
        with contextlib.suppress(OSError):
            os.fsync(folder)
    finally:
        os.close(folder)


@contextlib.contextmanager
def acting_as(user: str | None):
    """Do something with the rights of `user` instead of root's.

    Used for files in a home folder: every part of such a path belongs to the
    user, so root must not walk along it at all.
    """
    if user is None or os.geteuid() != 0:
        yield
        return
    entry = pwd.getpwnam(user)
    groups, group = os.getgroups(), os.getegid()
    try:
        os.setgroups(os.getgrouplist(user, entry.pw_gid))
        os.setegid(entry.pw_gid)
        os.seteuid(entry.pw_uid)
        yield
    finally:
        os.seteuid(0)
        os.setegid(group)
        os.setgroups(groups)
