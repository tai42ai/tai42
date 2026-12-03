"""A workspace path walked component by component through a runtime's answers of what is at each path."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.sandbox import SandboxPathOutsideWorkspaceError, SandboxRefusedError

from tai42_kit.sandbox.path_walk import MAX_SYMBOLIC_LINK_HOPS, WalkedPath, walk_workspace_path
from tai42_kit.sandbox.session import PathEntry

_ROOT = "/ws"
_DIRECTORY = PathEntry("directory", None)
_FILE = PathEntry("file", None)


def _link(target: str | None) -> PathEntry:
    return PathEntry("symlink", target)


class _ScriptedStat:
    """A runtime's answers from a map of absolute paths; a path it does not hold is nothing. Each ask is kept."""

    def __init__(self, entries: dict[str, PathEntry]) -> None:
        self._entries = entries
        self.asked: list[str] = []

    async def __call__(self, path: str) -> PathEntry | None:
        self.asked.append(path)
        return self._entries.get(path)


async def _walk(path: str, entries: dict[str, PathEntry]) -> tuple[WalkedPath, list[str]]:
    stat = _ScriptedStat(entries)
    walked = await walk_workspace_path(path, root=_ROOT, stat=stat)
    return walked, stat.asked


async def test_a_plain_path_asks_once_per_component_and_lands_under_its_parent() -> None:
    entries = {"/ws/a": _DIRECTORY, "/ws/a/b": _DIRECTORY, "/ws/a/b/c.txt": _FILE}
    walked, asked = await _walk("a/b/c.txt", entries)
    assert walked == WalkedPath(path="/ws/a/b/c.txt", entry=_FILE, existing_directory="/ws/a/b")
    assert asked == ["/ws/a", "/ws/a/b", "/ws/a/b/c.txt"]


async def test_a_directory_is_its_own_existing_directory() -> None:
    walked, _ = await _walk("a", {"/ws/a": _DIRECTORY})
    assert walked == WalkedPath(path="/ws/a", entry=_DIRECTORY, existing_directory="/ws/a")


async def test_an_absolute_path_inside_the_root_walks_as_its_relative_form() -> None:
    walked, _ = await _walk("/ws/a/../b.txt", {"/ws/b.txt": _FILE})
    assert walked == WalkedPath(path="/ws/b.txt", entry=_FILE, existing_directory="/ws")


async def test_a_missing_component_stops_the_walk_with_the_deepest_directory_that_exists() -> None:
    walked, asked = await _walk("a/x/y.txt", {"/ws/a": _DIRECTORY})
    assert walked == WalkedPath(path="/ws/a/x/y.txt", entry=None, existing_directory="/ws/a")
    assert asked == ["/ws/a", "/ws/a/x"]


@pytest.mark.parametrize("target", ["a/f.txt", "/ws/a/f.txt", "./a/../a/f.txt"])
async def test_a_link_to_a_file_resolves_to_its_target(target: str) -> None:
    entries = {"/ws/l": _link(target), "/ws/a": _DIRECTORY, "/ws/a/f.txt": _FILE}
    walked, _ = await _walk("l", entries)
    assert walked == WalkedPath(path="/ws/a/f.txt", entry=_FILE, existing_directory="/ws/a")


async def test_a_relative_link_target_is_read_from_the_link_s_directory() -> None:
    entries = {"/ws/a": _DIRECTORY, "/ws/a/l": _link("../f.txt"), "/ws/f.txt": _FILE}
    walked, _ = await _walk("a/l", entries)
    assert walked == WalkedPath(path="/ws/f.txt", entry=_FILE, existing_directory="/ws")


async def test_a_link_on_an_inner_component_carries_the_rest_of_the_path_to_its_target() -> None:
    entries = {"/ws/d": _link("a"), "/ws/a": _DIRECTORY, "/ws/a/f.txt": _FILE}
    walked, _ = await _walk("d/f.txt", entries)
    assert walked == WalkedPath(path="/ws/a/f.txt", entry=_FILE, existing_directory="/ws/a")


async def test_a_put_through_a_link_to_a_directory_lands_in_its_target() -> None:
    walked, _ = await _walk("d/new.txt", {"/ws/d": _link("a"), "/ws/a": _DIRECTORY})
    assert walked == WalkedPath(path="/ws/a/new.txt", entry=None, existing_directory="/ws/a")


async def test_a_dangling_link_resolves_to_its_missing_target() -> None:
    walked, _ = await _walk("l/x.txt", {"/ws/l": _link("gone")})
    assert walked == WalkedPath(path="/ws/gone/x.txt", entry=None, existing_directory="/ws")


async def test_a_link_to_a_link_is_followed_to_the_end() -> None:
    entries = {"/ws/one": _link("two"), "/ws/two": _link("/ws/f.txt"), "/ws/f.txt": _FILE}
    walked, _ = await _walk("one", entries)
    assert walked == WalkedPath(path="/ws/f.txt", entry=_FILE, existing_directory="/ws")


@pytest.mark.parametrize("target", ["../etc", "/etc", "/ws/../etc", "/ws2"])
async def test_a_link_out_of_the_workspace_is_refused_naming_the_caller_s_path_with_no_further_ask(
    target: str,
) -> None:
    with pytest.raises(SandboxPathOutsideWorkspaceError) as refused:
        await _walk("l/passwd", {"/ws/l": _link(target)})
    assert (refused.value.path, refused.value.root) == ("l/passwd", _ROOT)


async def test_a_link_out_of_the_workspace_asks_nothing_past_it() -> None:
    stat = _ScriptedStat({"/ws/l": _link("/etc")})
    with pytest.raises(SandboxPathOutsideWorkspaceError):
        await walk_workspace_path("l/passwd", root=_ROOT, stat=stat)
    assert stat.asked == ["/ws/l"]


@pytest.mark.parametrize("path", ["../x", "/etc/passwd", "/ws/../etc", "/ws2/x", "a/../../x"])
async def test_a_path_outside_the_workspace_is_refused_before_any_ask(path: str) -> None:
    stat = _ScriptedStat({})
    with pytest.raises(SandboxPathOutsideWorkspaceError) as refused:
        await walk_workspace_path(path, root=_ROOT, stat=stat)
    assert refused.value.path == path
    assert stat.asked == []


async def test_a_link_whose_target_the_runtime_could_not_read_is_a_dead_end() -> None:
    walked, _ = await _walk("l/x.txt", {"/ws/l": _link(None)})
    assert walked == WalkedPath(path="/ws/l/x.txt", entry=None, existing_directory=None)


@pytest.mark.parametrize("kind", ["file", "other"])
async def test_a_component_under_a_non_directory_is_a_dead_end(kind: str) -> None:
    entries = {"/ws/f": PathEntry(kind, None)}  # type: ignore[arg-type]
    walked, asked = await _walk("f/x/y.txt", entries)
    assert walked == WalkedPath(path="/ws/f/x/y.txt", entry=None, existing_directory=None)
    assert asked == ["/ws/f"]


async def test_a_link_through_a_file_is_a_dead_end() -> None:
    walked, _ = await _walk("l", {"/ws/l": _link("f/inner"), "/ws/f": _FILE})
    assert walked == WalkedPath(path="/ws/f/inner", entry=None, existing_directory=None)


@pytest.mark.parametrize("path", [".", "", "/ws", "a/.."])
async def test_the_workspace_root_is_never_asked(path: str) -> None:
    walked, asked = await _walk(path, {})
    assert walked == WalkedPath(path=_ROOT, entry=_DIRECTORY, existing_directory=_ROOT)
    assert asked == []


async def test_a_link_to_the_root_walks_to_the_root() -> None:
    walked, _ = await _walk("rootlink", {"/ws/rootlink": _link(".")})
    assert walked == WalkedPath(path=_ROOT, entry=_DIRECTORY, existing_directory=_ROOT)


async def test_a_link_loop_is_refused_past_the_kernel_s_hop_bound() -> None:
    stat = _ScriptedStat({"/ws/a": _link("b"), "/ws/b": _link("a")})
    with pytest.raises(SandboxRefusedError) as refused:
        await asyncio.wait_for(walk_workspace_path("a", root=_ROOT, stat=stat), 1)
    assert str(refused.value) == f"path 'a' follows more than {MAX_SYMBOLIC_LINK_HOPS} symbolic links"
    assert len(stat.asked) == MAX_SYMBOLIC_LINK_HOPS + 1


async def test_a_chain_of_links_at_the_hop_bound_resolves() -> None:
    entries = {f"/ws/l{n}": _link(f"l{n + 1}") for n in range(MAX_SYMBOLIC_LINK_HOPS)}
    entries[f"/ws/l{MAX_SYMBOLIC_LINK_HOPS}"] = _FILE
    walked, _ = await _walk("l0", entries)
    assert walked.path == f"/ws/l{MAX_SYMBOLIC_LINK_HOPS}"
