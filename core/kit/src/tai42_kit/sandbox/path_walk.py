"""A workspace path resolved through a runtime's answers of what is at each path.

The walk reads one component at a time, follows each symbolic link by the path it names, steps up on ``..`` from
the directory it has resolved, keeps every step inside the workspace and stops at the first component that cannot
hold the rest. It knows no runtime: it is given the runtime's answer as a callable.
"""

from __future__ import annotations

import posixpath
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from tai42_contract.sandbox import SandboxError, SandboxPathOutsideWorkspaceError, SandboxRefusedError

from tai42_kit.sandbox.session import PathEntry, UnfollowableLink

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

    The root is the workspace directory and is never asked. Past a missing component nothing is asked: every
    component under it is missing. A ``..`` steps up from the path resolved so far. A path or a link target
    reaching outside ``root`` raises :class:`SandboxPathOutsideWorkspaceError`, a walk past
    :data:`MAX_SYMBOLIC_LINK_HOPS` links or through a link the runtime found never ending
    :class:`SandboxRefusedError`; each names ``path``. A link answered with no target raises
    :class:`SandboxError`.
    """
    names = _components_under_root(path, path=path, root=root) if path.startswith("/") else path.split("/")
    position = _Position.at_root(root)
    hops = 0
    while names:
        name, names = names[0], names[1:]
        if name in ("", "."):
            continue
        if name == "..":
            position.step_up(path)
            continue
        candidate = posixpath.join(position.prefix, name)
        if position.entry is None:
            position.step_into(candidate, None)
            continue
        if position.entry.kind != "directory":
            return WalkedPath(path=posixpath.join(candidate, *names), entry=None, existing_directory=None)
        found = await stat(candidate)
        if found is None or found.kind != "symlink":
            position.step_into(candidate, found)
            continue
        hops += 1
        if hops > MAX_SYMBOLIC_LINK_HOPS:
            raise _too_many_links(path)
        followed = _link_target_components(found.link_target, link=candidate, path=path, root=root)
        if followed is None:
            return WalkedPath(path=posixpath.join(candidate, *names), entry=None, existing_directory=None)
        components, from_root = followed
        names = components + names
        if from_root:
            position = _Position.at_root(root)
    return WalkedPath(path=position.prefix, entry=position.entry, existing_directory=position.existing)


@dataclass(slots=True)
class _Position:
    """Where the walk stands inside the workspace ``root``.

    ``prefix`` is the path resolved so far, ``existing`` the deepest directory on it that exists, ``entry`` what is
    at ``prefix``, ``None`` past what exists.
    """

    root: str
    prefix: str
    existing: str
    entry: PathEntry | None

    @classmethod
    def at_root(cls, root: str) -> _Position:
        """The position at the workspace ``root``."""
        return cls(root=root, prefix=root, existing=root, entry=_DIRECTORY)

    def step_up(self, path: str) -> None:
        """Step to the parent of ``prefix``; a step above the root refuses the caller's ``path`` as outside."""
        if self.prefix == self.root:
            raise SandboxPathOutsideWorkspaceError(path, self.root)
        self.prefix = posixpath.dirname(self.prefix)
        if len(self.existing) > len(self.prefix):
            self.existing = self.prefix
        self.entry = _DIRECTORY if self.prefix == self.existing else None

    def step_into(self, candidate: str, found: PathEntry | None) -> None:
        """Step to ``candidate``, a component under ``prefix``; ``found`` is what is at it, no link, or ``None``."""
        self.prefix, self.entry = candidate, found
        if found is not None and found.kind == "directory":
            self.existing = candidate


def _link_target_components(
    target: str | UnfollowableLink | None, *, link: str, path: str, root: str
) -> tuple[list[str], bool] | None:
    """The components the ``link``'s answered ``target`` puts in front of the rest, and whether they start at the root.

    ``None`` where a non-directory lies on the link's way. A target the runtime found never ending refuses ``path``
    as following too many links, an absolute one outside ``root`` as outside the workspace; a link answered with no
    target is the runtime's failure.
    """
    if target is UnfollowableLink.TOO_MANY_LINKS:
        raise _too_many_links(path)
    if target is UnfollowableLink.CROSSES_NON_DIRECTORY:
        return None
    if target is None:
        raise SandboxError(f"the runtime answered the symbolic link {link!r} with no target")
    if target.startswith("/"):
        return _components_under_root(target, path=path, root=root), True
    return target.split("/"), False


def _too_many_links(path: str) -> SandboxRefusedError:
    return SandboxRefusedError(f"path {path!r} follows too many symbolic links")


def _components_under_root(absolute: str, *, path: str, root: str) -> list[str]:
    """The components of the absolute ``absolute`` below ``root``; one not under it refuses the caller's ``path``."""
    if absolute == root:
        return []
    if not absolute.startswith(root + "/"):
        raise SandboxPathOutsideWorkspaceError(path, root)
    return absolute[len(root) + 1 :].split("/")
