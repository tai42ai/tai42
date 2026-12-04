"""A workspace path resolved through a runtime's answers of what is at each path.

The walk reads one component at a time, follows each symbolic link by the path it names, steps up on ``..`` from
the directory it has resolved, refuses a loop when a link comes round again with the same names left, and stops at
the first component that cannot hold the rest. Above the workspace it
walks only the root's own ancestors, unasked: a component off them, or a walk ending above the root, is outside the
workspace. It knows no runtime: it is given the runtime's answer as a callable.
"""

from __future__ import annotations

import posixpath
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from tai42_contract.sandbox import SandboxError, SandboxPathOutsideWorkspaceError, SandboxRefusedError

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

    ``root`` is the workspace directory, an absolute path with no symbolic link on it; it and its ancestors are never
    asked. Past a missing component nothing is asked: every component under it is missing. A ``..`` steps up from
    the path resolved so far, at the filesystem root staying there. Each link is followed one hop at a time by its
    own target as ``stat`` answers it. A path resolving outside ``root``, or reaching a link outside it, raises
    :class:`SandboxPathOutsideWorkspaceError`, a walk past :data:`MAX_SYMBOLIC_LINK_HOPS` links, or back at a link
    with the same names left, :class:`SandboxRefusedError`; each names ``path``. A link answered with no target
    raises :class:`SandboxError`.
    """
    names, position = _split_with_walk_origin(path, base=_Position.at_root(root))
    links = _LinkFollower(path)
    while names:
        name, names = names[0], names[1:]
        if name in ("", "."):
            continue
        if name == "..":
            position.step_up()
            continue
        candidate = posixpath.join(position.prefix, name)
        if position.above_root:
            position.step_toward_root(candidate, path)
            continue
        if position.entry is None:
            position.step_into(candidate, None)
            continue
        if position.entry.kind == "directory":
            found = await stat(candidate)
            if found is None or found.kind != "symlink":
                position.step_into(candidate, found)
                continue
            position, names = links.follow(candidate, found.link_target, position=position, rest=names)
            continue
        return WalkedPath(path=posixpath.join(candidate, *names), entry=None, existing_directory=None)
    if position.above_root:
        raise SandboxPathOutsideWorkspaceError(path, root)
    return WalkedPath(path=position.prefix, entry=position.entry, existing_directory=position.existing)


@dataclass(slots=True)
class _Position:
    """Where the walk stands: inside the workspace ``root``, or on one of its ancestors.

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

    @classmethod
    def at_filesystem_root(cls, root: str) -> _Position:
        """The position at ``/``, the first of the workspace ``root``'s ancestors."""
        return cls(root=root, prefix="/", existing="/", entry=_DIRECTORY)

    @property
    def above_root(self) -> bool:
        """Whether ``prefix`` is an ancestor of the root."""
        return self.prefix != self.root and not self.prefix.startswith(self.root.rstrip("/") + "/")

    def step_up(self) -> None:
        """Step to the parent of ``prefix``; the filesystem root is its own parent."""
        self.prefix = posixpath.dirname(self.prefix)
        if len(self.existing) > len(self.prefix):
            self.existing = self.prefix
        self.entry = _DIRECTORY if self.prefix == self.existing else None

    def step_toward_root(self, candidate: str, path: str) -> None:
        """Step from an ancestor of the root to ``candidate``; one off the root's ancestors refuses ``path``."""
        if candidate != self.root and not self.root.startswith(candidate + "/"):
            raise SandboxPathOutsideWorkspaceError(path, self.root)
        self.step_into(candidate, _DIRECTORY)

    def step_into(self, candidate: str, found: PathEntry | None) -> None:
        """Step to ``candidate``, a component under ``prefix``; ``found`` is what is at it, no link, or ``None``."""
        self.prefix, self.entry = candidate, found
        if found is not None and found.kind == "directory":
            self.existing = candidate


@dataclass(slots=True)
class _LinkFollower:
    """The symbolic links one walk of the caller's ``path`` follows.

    They are counted against :data:`MAX_SYMBOLIC_LINK_HOPS` and refused where one comes round again with the same
    names left after it: the walk is then back in a state it was in, a route that never ends.
    """

    path: str
    hops: int = 0
    followed: set[tuple[str, tuple[str, ...]]] = field(default_factory=set)

    def follow(
        self, link: str, target: str | None, *, position: _Position, rest: list[str]
    ) -> tuple[_Position, list[str]]:
        """The position and names the walk goes on from after ``link``, its ``target`` as the runtime answered it.

        A relative target's components go in front of ``rest`` at ``position``, the link's directory; an absolute
        one's at the filesystem root. A hop past the limit, or ``link`` followed again with the same ``rest``, refuses
        ``path`` as following too many links; a link answered with no target is the runtime's failure.
        """
        self.hops += 1
        state = (link, tuple(rest))
        if state in self.followed or self.hops > MAX_SYMBOLIC_LINK_HOPS:
            raise SandboxRefusedError(f"path {self.path!r} follows too many symbolic links")
        self.followed.add(state)
        if target is None:
            raise SandboxError(f"the runtime answered the symbolic link {link!r} with no target")
        names, start = _split_with_walk_origin(target, base=position)
        return start, names + rest


def _split_with_walk_origin(path: str, *, base: _Position) -> tuple[list[str], _Position]:
    """The components of ``path`` and where they are walked from: ``/``, or ``base`` for a relative one."""
    if path.startswith("/"):
        return path.split("/"), _Position.at_filesystem_root(base.root)
    return path.split("/"), base
