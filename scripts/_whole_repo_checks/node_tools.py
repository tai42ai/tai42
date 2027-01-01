"""Runs the pinned Node tools, and the scripts that stand beside them."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Collection, Mapping
from pathlib import Path

NODE_TOOLS = Path(__file__).resolve().parents[1] / "whole-repo-checks"


class NodeToolError(RuntimeError):
    """A Node program is not installed, or ended with an exit code its caller does not accept."""


def _run(argv: list[str], cwd: Path, accepted: Collection[int], env: Mapping[str, str]) -> str:
    result = subprocess.run(  # noqa: S603 trusted argv, no shell
        argv, cwd=cwd, capture_output=True, text=True, check=False, env={**os.environ, **env}
    )
    if result.returncode not in accepted:
        raise NodeToolError(
            f"{' '.join(argv)} exited {result.returncode}:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result.stdout


def run_node_tool(
    tool: str, *args: str, cwd: Path, accepted: Collection[int] = (0,), env: Mapping[str, str] | None = None
) -> str:
    """Run the pinned ``tool`` in ``cwd``, with ``env`` added to its environment, and return its stdout.

    Raises :class:`NodeToolError` when it is not installed or its exit code is not in ``accepted``.
    """
    executable = NODE_TOOLS / "node_modules" / ".bin" / tool
    if not executable.exists():
        raise NodeToolError(f"{tool} is not installed: run 'npm ci --prefix scripts/whole-repo-checks'")
    return _run([str(executable), *args], cwd, accepted, env or {})


def run_node_script(script: str, *args: str, cwd: Path) -> str:
    """Run ``script``, a file of the tools' own directory, with node in ``cwd`` and return its stdout.

    Raises :class:`NodeToolError` when it exits non-zero.
    """
    return _run(["node", str(NODE_TOOLS / script), *args], cwd, (0,), {})
