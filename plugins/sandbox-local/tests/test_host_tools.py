"""The host tools the provider finds, and the refusal naming what the host lacks."""

from __future__ import annotations

from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxError, SandboxNetwork, SandboxRefusedError

from tai42_sandbox_local import host_tools
from tai42_sandbox_local.host_tools import find_entry_tools, find_host_tools

_TOOLS = ("unshare", "nsenter", "setpriv", "pivot_root", "ip", "iptables-restore", "ip6tables-restore", "pasta")


@pytest.fixture
def bin_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A directory with every tool, the only place they are looked for."""
    directory = tmp_path / "bin"
    directory.mkdir()
    for name in _TOOLS:
        (directory / name).touch(0o755)
    monkeypatch.setenv("PATH", str(directory))
    monkeypatch.setattr(host_tools, "_SYSTEM_DIRECTORIES", ())
    return directory


def test_each_tool_is_found_by_its_path(bin_directory: Path) -> None:
    tools = find_host_tools("none")
    found = (
        *(tools.unshare, tools.nsenter, tools.setpriv, tools.pivot_root, tools.ip),
        *(tools.iptables_restore, tools.ip6tables_restore, tools.pasta),
    )
    assert found == tuple(str(bin_directory / name) for name in _TOOLS)


@pytest.mark.parametrize("tier", ["none", "internal", "egress"])
@pytest.mark.parametrize("missing", _TOOLS)
def test_a_missing_tool_is_refused_by_its_name_and_the_tier(
    bin_directory: Path, missing: str, tier: SandboxNetwork
) -> None:
    (bin_directory / missing).unlink()
    with pytest.raises(SandboxRefusedError) as refused:
        find_host_tools(tier)
    assert str(refused.value) == f"the local provider needs {missing} on the host for the {tier} tier"


def test_every_missing_tool_is_named_at_once(bin_directory: Path) -> None:
    (bin_directory / "pasta").unlink()
    (bin_directory / "ip").chmod(0o644)
    with pytest.raises(SandboxRefusedError, match="needs ip, pasta on the host for the none tier"):
        find_host_tools("none")


def test_an_administration_tool_off_the_path_is_found(
    bin_directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = tmp_path / "sbin"
    system.mkdir()
    (bin_directory / "pivot_root").rename(system / "pivot_root")
    monkeypatch.setattr(host_tools, "_SYSTEM_DIRECTORIES", (str(system),))
    assert find_host_tools("none").pivot_root == str(system / "pivot_root")


def test_the_tools_of_an_exec_are_found_where_the_create_finds_them(
    bin_directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = tmp_path / "sbin"
    system.mkdir()
    (bin_directory / "setpriv").rename(system / "setpriv")
    monkeypatch.setattr(host_tools, "_SYSTEM_DIRECTORIES", (str(system),))
    assert find_entry_tools() == (str(bin_directory / "nsenter"), str(system / "setpriv"))


def test_a_tool_of_an_exec_the_host_lost_is_an_error_naming_it(bin_directory: Path) -> None:
    (bin_directory / "nsenter").unlink()
    (bin_directory / "pasta").unlink()
    with pytest.raises(SandboxError) as lost:
        find_entry_tools()
    assert not isinstance(lost.value, SandboxRefusedError)
    assert str(lost.value) == "the host no longer has nsenter, which a session's exec runs"
