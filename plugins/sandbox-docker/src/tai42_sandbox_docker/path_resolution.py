"""How a workspace path resolves in the container, read from the engine's stat of each component.

The module does no I/O: a resolution is given the engine's stat and the workspace's root in the container. A
symbolic link whose target the engine cannot evaluate, a non-directory lying on it, is read as a non-directory on
the path.
"""

from __future__ import annotations

import base64
import json
import posixpath
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from tai42_contract.sandbox import SandboxError, SandboxPathOutsideWorkspaceError
from tai42_kit.sandbox import resolve_workspace_path
from tai42_kit.sandbox.session_marker import check_not_marker_through_link

# The archive response header carrying the path's stat, base64 JSON: its ``mode`` a Go ``os.FileMode`` of the
# path's last component, never followed, its inner components followed by the kernel; its ``linkTarget``, for a
# symbolic link, the link's ultimate target in the container.
PATH_STAT_HEADER = "X-Docker-Container-Path-Stat"
# Go ``io/fs`` ``ModeDir`` and ``ModeSymlink``.
_GO_MODE_DIR = 1 << 31
_GO_MODE_SYMLINK = 1 << 27


@dataclass(frozen=True, slots=True)
class PathStat:
    """The engine's stat of an archive path: its Go mode and, for a symbolic link, its target."""

    mode: int
    link_target: str

    @classmethod
    def of_header(cls, header: str) -> PathStat:
        """The stat the engine's ``X-Docker-Container-Path-Stat`` header carries."""
        stat = json.loads(base64.b64decode(header))
        return cls(mode=int(stat["mode"]), link_target=str(stat["linkTarget"]))

    @property
    def is_directory(self) -> bool:
        """Whether the path is a directory."""
        return bool(self.mode & _GO_MODE_DIR)

    @property
    def is_symbolic_link(self) -> bool:
        """Whether the path is a symbolic link."""
        return bool(self.mode & _GO_MODE_SYMLINK)


@dataclass(frozen=True, slots=True)
class NotADirectoryOnPath:
    """The engine found a non-directory on the path below a directory: nothing exists or can exist at or under it."""


# The engine's stat of a container path's last component; ``None`` where it does not exist.
EngineStat = Callable[[str], Awaitable[PathStat | NotADirectoryOnPath | None]]


@dataclass(frozen=True, slots=True)
class ResolvedPath:
    """A file verb's path as the container resolves it.

    ``stat`` is its last component's, ``None`` where it does not exist; ``base`` the deepest existing directory
    on it, where a put extracts, ``None`` where a non-directory lies on it, so nothing below that can exist.
    """

    path: str
    stat: PathStat | None
    base: str | None


async def resolve_path(target: str, path: str, stat: EngineStat, *, root: str) -> ResolvedPath:
    """``target`` as the container resolves it under the workspace ``root``.

    One its links resolve to the platform's marker is refused.
    """
    resolved = await _walk(target, path, stat, root)
    check_not_marker_through_link(resolved.path, named=target, root=root, path=path)
    return resolved


async def _walk(target: str, path: str, stat: EngineStat, root: str) -> ResolvedPath:
    """``target`` resolved component by component, each link on it followed; a link out of the workspace is refused.

    Each prefix's kind is read before a component is resolved below it, so every prefix a component is resolved
    under is an existing directory. The engine's stat names a link's ultimate target, so a link's target is
    stat'ed once for its kind; a link whose target lies under a non-directory is a non-directory on the path.
    Every refusal names ``path``.
    """
    names = [name for name in target.removeprefix(root).split("/") if name]
    prefix = root
    kind = await stat(root) if not names else None
    if isinstance(kind, NotADirectoryOnPath):
        return ResolvedPath(path=root, stat=None, base=None)
    for index, name in enumerate(names):
        rest = names[index + 1 :]
        kind = await stat(posixpath.join(prefix, name))
        if isinstance(kind, NotADirectoryOnPath):
            return ResolvedPath(path=posixpath.join(prefix, name, *rest), stat=None, base=None)
        if kind is None:
            return ResolvedPath(path=posixpath.join(prefix, name, *rest), stat=None, base=prefix)
        if kind.is_symbolic_link:
            prefix = _link_target_in_workspace(kind.link_target, path, root)
            kind = await stat(prefix)
            if isinstance(kind, NotADirectoryOnPath):
                return ResolvedPath(path=posixpath.join(prefix, *rest), stat=None, base=None)
            if kind is None:
                base = await _existing_directory(posixpath.dirname(prefix), stat, root)
                return ResolvedPath(path=posixpath.join(prefix, *rest), stat=None, base=base)
            if kind.is_symbolic_link:
                raise changed_under(path, prefix)
        else:
            prefix = posixpath.join(prefix, name)
        if rest and not kind.is_directory:
            return ResolvedPath(path=posixpath.join(prefix, *rest), stat=None, base=None)
    return ResolvedPath(path=prefix, stat=kind, base=posixpath.dirname(prefix))


async def _existing_directory(directory: str, stat: EngineStat, root: str) -> str:
    """The deepest of ``directory`` and its parents that exists, the workspace ``root`` at the shallowest."""
    while directory != root and await stat(directory) is None:
        directory = posixpath.dirname(directory)
    return directory


def _link_target_in_workspace(link_target: str, path: str, root: str) -> str:
    """The target a link on ``path`` resolves to, refused where it leaves the workspace ``root``."""
    try:
        return resolve_workspace_path(link_target, root=root, contain_absolute=True)
    except SandboxPathOutsideWorkspaceError as escape:
        raise SandboxPathOutsideWorkspaceError(path, root) from escape


def changed_under(path: str, target: str) -> SandboxError:
    """The error of ``path`` resolved to ``target``, a link again: a workspace changed between two requests.

    The engine's stat names a link's ultimate target, so a link found at a target is a change, never a chain.
    """
    return SandboxError(f"sandbox path {path!r} resolved to {target!r}, which is a symbolic link again")
