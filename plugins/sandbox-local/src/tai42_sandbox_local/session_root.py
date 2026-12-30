"""The root of a session: the host's filesystem with the session's own disks, /tmp and private directory over it.

The holder builds it in its mount namespace, whose mounts the kernel lets it make, and nothing of it
reaches the host's own tree. Every path of a :class:`RootPlan` is a path of the host. The session's
own mounts are made the shallowest target first, so none of them covers another.
"""

from __future__ import annotations

import ctypes
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Protocol

# <sys/mount.h>
_MS_RDONLY = 1
_MS_NOSUID = 2
_MS_NODEV = 4
_MS_NOEXEC = 8
_MS_REMOUNT = 32
_MS_BIND = 4096
_MS_REC = 16384
_MNT_DETACH = 2

# Where a session's processes find its workspace, its own /tmp tmpfs, and the tmpfs of the platform's own files for it.
# That one stands at the root, where a place for it is made without covering a directory of the host's.
WORKSPACE_MOUNT = "/workspace"
PRIVATE_TMP_MOUNT = "/tmp"  # noqa: S108 - the mount point of the session's own tmpfs
PRIVATE_DIR_MOUNT = "/.tai42"
_RESOLV_CONF = "/etc/resolv.conf"
_PROC = "/proc"


@dataclass(frozen=True)
class DiskMount:
    """A directory of the host mounted in the session's root at ``target``."""

    source: str
    target: str
    read_only: bool = False


@dataclass(frozen=True)
class RootPlan:
    """What a session's root is built from.

    ``mount_point`` is an empty directory the root is built on; ``hidden`` the directory whose
    content the session does not see, except what ``disks`` mounts under it; ``resolver`` the
    address the root's ``/etc/resolv.conf`` names.
    """

    mount_point: str
    hidden: str
    disks: tuple[DiskMount, ...]
    resolver: str


class Mounts(Protocol):
    """The mounts a root is built with."""

    def bind(self, source: str, target: str) -> None:
        """Mount ``source``, with every mount under it, at ``target``."""
        ...

    def make_read_only(self, target: str) -> None:
        """Make the bind mounted at ``target`` read-only."""
        ...

    def tmpfs(self, target: str, mode: int) -> None:
        """Mount an empty ``tmpfs`` of ``mode`` at ``target``."""
        ...

    def proc(self, target: str) -> None:
        """Mount the process filesystem of this process's pid namespace at ``target``."""
        ...


class SystemMounts:
    """The mounts of this process's mount namespace, made with ``mount(2)``."""

    def __init__(self) -> None:
        """Bind the C library's calls."""
        libc = ctypes.CDLL(None, use_errno=True)
        self._mount_call = libc.mount
        self._mount_call.argtypes = (
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_ulong,
            ctypes.c_char_p,
        )
        self._umount_call = libc.umount2
        self._umount_call.argtypes = (ctypes.c_char_p, ctypes.c_int)

    def bind(self, source: str, target: str) -> None:
        """Mount ``source``, with every mount under it, at ``target``."""
        # The kernel refuses a bind that would uncover what a mount inherited from the host hides.
        self._mount(source, target, None, _MS_BIND | _MS_REC, None)

    def make_read_only(self, target: str) -> None:
        """Make the bind mounted at ``target`` read-only."""
        # A remount that drops one of these where the host's mount set it is refused.
        kept = os.statvfs(target).f_flag & (os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC)
        self._mount(None, target, None, _MS_BIND | _MS_REMOUNT | _MS_RDONLY | kept, None)

    def tmpfs(self, target: str, mode: int) -> None:
        """Mount an empty ``tmpfs`` of ``mode`` at ``target``."""
        self._mount("tmpfs", target, "tmpfs", _MS_NOSUID | _MS_NODEV, f"mode={mode:o}")

    def proc(self, target: str) -> None:
        """Mount the process filesystem of this process's pid namespace at ``target``."""
        self._mount("proc", target, "proc", _MS_NOSUID | _MS_NODEV | _MS_NOEXEC, None)

    def detach(self, target: str) -> None:
        """Unmount what is mounted at ``target``, with every mount under it."""
        self._check(self._umount_call(os.fsencode(target), _MNT_DETACH), f"unmounting {target}")

    def _mount(self, source: str | None, target: str, kind: str | None, flags: int, data: str | None) -> None:
        arguments = [None if text is None else os.fsencode(text) for text in (source, target, kind, data)]
        what = f"mounting {source} at {target}" if source is not None else f"making {target} read-only"
        self._check(self._mount_call(*arguments[:3], flags, arguments[3]), what)

    def _check(self, result: int, what: str) -> None:
        if result != 0:
            error = ctypes.get_errno()
            raise OSError(error, f"{what}: {os.strerror(error)}")


@dataclass(frozen=True)
class _OwnMount:
    """One mount of the session's own: its place in the root, and the call that makes it at a path."""

    target: str
    make: Callable[[str], None]
    is_directory: bool = True


class _Root:
    """A root under construction: ``host``'s entries, then the session's own mounts."""

    def __init__(self, mount_point: str, host: str, mounts: Mounts) -> None:
        self._mount_point = mount_point
        self._host = os.path.realpath(host)
        self._mounts = mounts
        # Whether a missing entry may be made in what is mounted at each path: in what is the
        # session's own, never in what is the host's.
        self._own = {"/": True}

    def start(self) -> None:
        """Mount the empty root and bind every entry of the host's but its processes into it."""
        self._mounts.tmpfs(self._mount_point, 0o755)
        self._fill("/", self._host, leaving_out=PurePosixPath(_PROC).name)

    def place(self, own: _OwnMount) -> None:
        """Make ``own``'s mount, its target made present first."""
        target = self.on_host(own.target)
        self._make_present(target, is_directory=own.is_directory)
        own.make(self._path(target))
        self._own[target] = True

    def on_host(self, path: str) -> str:
        """``path`` with the host's symbolic links resolved: in the root being built one would lead out of it."""
        real = os.path.realpath(os.path.join(self._host, path.lstrip("/")))
        return os.path.normpath(os.path.join("/", os.path.relpath(real, self._host)))

    def _path(self, target: str) -> str:
        return os.path.join(self._mount_point, target.lstrip("/"))

    def _make_present(self, target: str, *, is_directory: bool) -> None:
        present = target
        while not os.path.lexists(self._path(present)):
            present = os.path.dirname(present)
        if present == target:
            return
        if not self._is_own(present):
            self._shadow(present)
        path = self._path(target)
        os.makedirs(path if is_directory else os.path.dirname(path), exist_ok=True)
        if not is_directory:
            _make_empty_file(path)

    def _is_own(self, target: str) -> bool:
        while target not in self._own:
            target = os.path.dirname(target)
        return self._own[target]

    def _shadow(self, directory: str) -> None:
        """Cover ``directory`` with a ``tmpfs`` holding the same entries, so an entry can be made in it."""
        path = self._path(directory)
        # The descriptor still names what the tmpfs covers.
        covered = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            self._mounts.tmpfs(path, 0o755)
            self._own[directory] = True
            self._fill(directory, f"{_PROC}/self/fd/{covered}")
        finally:
            os.close(covered)

    def _fill(self, directory: str, source: str, *, leaving_out: str | None = None) -> None:
        """Bind every entry of ``source`` into ``directory`` of the root; a symbolic link is made again as it reads."""
        with os.scandir(source) as entries:
            found = sorted(entries, key=lambda entry: entry.name)
        for entry in found:
            if entry.name == leaving_out:
                continue
            target = os.path.join(directory, entry.name)
            path = self._path(target)
            if entry.is_symlink():
                os.symlink(os.readlink(entry.path), path)
                continue
            if entry.is_dir(follow_symlinks=False):
                os.mkdir(path)
            else:
                _make_empty_file(path)
            self._mounts.bind(entry.path, path)
            self._own.setdefault(target, False)


def build_session_root(plan: RootPlan, mounts: Mounts, *, host: str = "/") -> None:
    """Build the root ``plan`` describes on its mount point, over the filesystem whose root is ``host``."""
    root = _Root(plan.mount_point, host, mounts)

    def bind_disk(disk: DiskMount) -> Callable[[str], None]:
        def make(path: str) -> None:
            mounts.bind(disk.source, path)
            if disk.read_only:
                mounts.make_read_only(path)

        return make

    def bind_resolver(path: str) -> None:
        descriptor, written = tempfile.mkstemp(dir=plan.mount_point)
        with os.fdopen(descriptor, "w", encoding="ascii") as file:
            file.write(f"nameserver {plan.resolver}\n")
        mounts.bind(written, path)
        # The mount keeps the file.
        os.unlink(written)

    own = [
        _OwnMount(_PROC, mounts.proc),
        _OwnMount(PRIVATE_TMP_MOUNT, lambda path: mounts.tmpfs(path, 0o1777)),
        _OwnMount(PRIVATE_DIR_MOUNT, lambda path: mounts.tmpfs(path, 0o1777)),
        _OwnMount(plan.hidden, lambda path: mounts.tmpfs(path, 0o755)),
        *(_OwnMount(disk.target, bind_disk(disk)) for disk in plan.disks),
        _OwnMount(_RESOLV_CONF, bind_resolver, is_directory=False),
    ]
    root.start()
    for mount in sorted(own, key=lambda mount: len(PurePosixPath(root.on_host(mount.target)).parts)):
        root.place(mount)


def _make_empty_file(path: str) -> None:
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC))
