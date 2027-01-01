"""The runner of the pinned Node programs, over a made-up tools directory."""

from __future__ import annotations

from pathlib import Path

import pytest

from _whole_repo_checks import node_tools


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(node_tools, "NODE_TOOLS", tmp_path)
    (tmp_path / "node_modules" / ".bin").mkdir(parents=True)
    return tmp_path


def _install(tools: Path, name: str, script: str) -> None:
    path = tools / "node_modules" / ".bin" / name
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(0o755)


def test_a_tool_runs_in_the_directory_given_and_its_output_is_returned(tools: Path) -> None:
    _install(tools, "sample", 'pwd; echo "$1"')
    work = tools / "work"
    work.mkdir()
    assert node_tools.run_node_tool("sample", "an argument", cwd=work) == f"{work}\nan argument\n"


def test_a_tool_sees_the_environment_given_beside_its_own(tools: Path) -> None:
    _install(tools, "sample", 'echo "$SAMPLE"; test -n "$PATH"')
    assert node_tools.run_node_tool("sample", cwd=tools, env={"SAMPLE": "given"}) == "given\n"


def test_an_exit_code_the_caller_does_not_accept_is_an_error_with_the_output(tools: Path) -> None:
    _install(tools, "sample", "echo found; echo broken >&2; exit 3")
    assert node_tools.run_node_tool("sample", cwd=tools, accepted=(0, 3)) == "found\n"
    with pytest.raises(node_tools.NodeToolError, match=r"(?s)exited 3:.*found.*broken"):
        node_tools.run_node_tool("sample", cwd=tools, accepted=(0, 1))


def test_a_tool_that_is_not_installed_names_the_install_command(tools: Path) -> None:
    with pytest.raises(node_tools.NodeToolError, match="npm ci --prefix scripts/whole-repo-checks"):
        node_tools.run_node_tool("sample", cwd=tools)


def test_a_script_runs_with_node_and_its_failure_is_an_error(tools: Path) -> None:
    (tools / "sample.mjs").write_text("console.log(process.argv[2]); process.exit(Number(process.argv[3]))")
    assert node_tools.run_node_script("sample.mjs", "seen", "0", cwd=tools) == "seen\n"
    with pytest.raises(node_tools.NodeToolError, match="exited 1"):
        node_tools.run_node_script("sample.mjs", "seen", "1", cwd=tools)
