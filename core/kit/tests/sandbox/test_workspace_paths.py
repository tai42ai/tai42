"""A session's workspace-relative path resolved against its workspace root."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    SandboxError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
)

from tai42_kit.sandbox.workspace_paths import (
    resolve_host_transfer_path,
    resolve_host_workspace_path,
    resolve_workspace_path,
)


def test_a_relative_path_resolves_under_the_workspace_root() -> None:
    assert resolve_workspace_path("sub/./nested.txt", root="/workspace") == "/workspace/sub/nested.txt"
    assert resolve_workspace_path("sub/..", root="/workspace") == "/workspace"


def test_an_absolute_path_is_returned_as_given() -> None:
    assert resolve_workspace_path("/etc/passwd", root="/workspace") == "/etc/passwd"


@pytest.mark.parametrize("path", ["../etc/passwd", "sub/../../x", "..", "../workspace2/x"])
def test_a_relative_path_that_escapes_the_root_raises(path: str) -> None:
    with pytest.raises(SandboxError, match=r"^path '.*' escapes the workspace root '/workspace'$"):
        resolve_workspace_path(path, root="/workspace")


def test_a_contained_absolute_path_inside_the_root_resolves() -> None:
    assert resolve_workspace_path("/workspace/a/../b", root="/workspace", contain_absolute=True) == "/workspace/b"
    assert resolve_workspace_path("a.txt", root="/workspace", contain_absolute=True) == "/workspace/a.txt"


@pytest.mark.parametrize("path", ["/etc/passwd", "/workspace/../etc", "/workspace2/x", "/home/user/.ssh"])
def test_a_contained_absolute_path_outside_the_root_raises(path: str) -> None:
    with pytest.raises(SandboxError, match="escapes the workspace root"):
        resolve_workspace_path(path, root="/workspace", contain_absolute=True)


# -- a host directory's path, as the host resolves it -----------------------------------------


@pytest.fixture
def host_root(tmp_path: Path) -> str:
    root = tmp_path / "ws"
    (root / "dir").mkdir(parents=True)
    (root / "dir" / "in.txt").write_bytes(b"in")
    (root / SESSION_MARKER_NAME).write_bytes(b"")
    return os.path.realpath(root)


def test_a_host_path_resolves_through_its_links_under_the_root(host_root: str) -> None:
    os.symlink("dir", os.path.join(host_root, "dirlink"))
    assert resolve_host_workspace_path("dirlink/in.txt", root=host_root) == os.path.join(host_root, "dir", "in.txt")
    assert resolve_host_workspace_path(f"{host_root}/dir", root=host_root) == os.path.join(host_root, "dir")


@pytest.mark.parametrize("path", ["../x", "/etc/passwd", "outside/x"])
def test_a_host_path_resolving_outside_the_root_is_refused_naming_the_path(host_root: str, path: str) -> None:
    os.symlink("/", os.path.join(host_root, "outside"))
    with pytest.raises(SandboxPathOutsideWorkspaceError) as raised:
        resolve_host_workspace_path(path, root=host_root)
    assert raised.value.path == path


def test_a_transfer_through_a_link_to_the_marker_is_refused(host_root: str) -> None:
    os.symlink(".", os.path.join(host_root, "rootlink"))
    with pytest.raises(SandboxPlatformPathError):
        resolve_host_transfer_path(f"rootlink/{SESSION_MARKER_NAME}", root=host_root)


def test_a_transfer_naming_the_marker_itself_passes(host_root: str) -> None:
    marker = os.path.join(host_root, SESSION_MARKER_NAME)
    assert resolve_host_transfer_path(SESSION_MARKER_NAME, root=host_root) == marker
