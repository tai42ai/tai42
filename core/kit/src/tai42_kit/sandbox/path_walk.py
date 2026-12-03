"""A workspace path resolved through a runtime's answers of what is at each path.

The walk reads one component at a time, follows each symbolic link by the path it names, keeps every step inside
the workspace and stops at the first component that is missing or cannot hold the rest. It knows no runtime: it is
given the runtime's answer as a callable.
"""

from __future__ import annotations

import posixpath
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from tai42_contract.sandbox import SandboxPathOutsideWorkspaceError, SandboxRefusedError

from tai42_kit.sandbox.session import PathEntry

# Linux's MAXSYMLINKS: the most symbolic links one path resolution follows.
MAX_SYMBOLIC_LINK_HOPS = 40

# A runtime's answer of what is at one absolute path, ``None`` where nothing is.
PathStat = Callable[[str], Awaitable[PathEntry | None]]

_DIRECTORY = PathEntry("directory", None)


@dataclass(frozen=True, slots=True)
class WalkedPath:
    """A workspace path as the walk resolved it.

    ``path`` is the resolved absolute path, every link on it followed; ``entry`` what is at it, ``None`` where nothing
    is; ``existing_directory`` the deepest directory on it that exists, ``None`` where a non-directory lies on the
    path, so nothing is or can be at it.
    """

    path: str
    entry: PathEntry | None
    existing_directory: str | None


async def walk_workspace_path(path: str, *, root: str, stat: PathStat) -> WalkedPath:
    """``path``, relative to the workspace ``root`` or absolute, resolved through ``stat``'s answers.

    The root is the workspace directory and is never asked. A path or a link target outside ``root`` raises
    :class:`SandboxPathOutsideWorkspaceError`, a walk past :data:`MAX_SYMBOLIC_LINK_HOPS` links
    :class:`SandboxRefusedError`; each names ``path``.
    """
    names = _components_under_root(posixpath.join(root, path), path=path, root=root)
    prefix = root
    entry = _DIRECTORY
    hops = 0
    while names:
        name, rest = names[0], names[1:]
        candidate = posixpath.join(prefix, name)
        found = await stat(candidate)
        if found is None:
            return WalkedPath(path=posixpath.join(candidate, *rest), entry=None, existing_directory=prefix)
        if found.kind == "symlink":
            hops += 1
            if hops > MAX_SYMBOLIC_LINK_HOPS:
                raise SandboxRefusedError(f"path {path!r} follows more than {MAX_SYMBOLIC_LINK_HOPS} symbolic links")
            if found.link_target is None:
                return WalkedPath(path=posixpath.join(candidate, *rest), entry=None, existing_directory=None)
            target = posixpath.join(prefix, found.link_target)
            names = _components_under_root(target, path=path, root=root) + rest
            prefix = root
            entry = _DIRECTORY
            continue
        if rest and found.kind != "directory":
            return WalkedPath(path=posixpath.join(candidate, *rest), entry=None, existing_directory=None)
        prefix, entry, names = candidate, found, rest
    existing = prefix if entry.kind == "directory" else posixpath.dirname(prefix)
    return WalkedPath(path=prefix, entry=entry, existing_directory=existing)


def _components_under_root(absolute: str, *, path: str, root: str) -> list[str]:
    """The components of the normalised ``absolute`` below ``root``; one outside it refuses the caller's ``path``."""
    resolved = posixpath.normpath(absolute)
    if resolved == root:
        return []
    if not resolved.startswith(root + "/"):
        raise SandboxPathOutsideWorkspaceError(path, root)
    return resolved[len(root) + 1 :].split("/")
