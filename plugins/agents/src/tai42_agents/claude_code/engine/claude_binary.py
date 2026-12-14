"""The Claude Code binary the engine runs: the one the Claude Agent SDK bundles."""

from __future__ import annotations

from importlib import resources


def bundled_claude_path() -> str:
    """The path of the SDK's bundled binary.

    Raises:
        FileNotFoundError: The installed SDK bundles none.
    """
    binary = resources.files("claude_agent_sdk") / "_bundled" / "claude"
    if not binary.is_file():
        raise FileNotFoundError(f"the Claude Agent SDK bundles no claude binary at {binary}")
    return str(binary)
