"""A code tool's record as one sandbox launch: the member's code beside the runner that serves it.

The runner is a file of the package, read as data and never imported here.
"""

from __future__ import annotations

import importlib.metadata
import json
import re
from collections.abc import Sequence
from importlib import resources
from typing import Final

from tai42_contract.connectors.providers import LaunchPrepare, McpServerDescriptor
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_kit.sandbox import sandbox_settings

_RUNNER: Final = "tai42_code_tool.py"
_CODE: Final = "tool.py"
_PINNED: Final = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?==[A-Za-z0-9.!+_-]+")
_BLOCK_END: Final = "\n# ///\n"


def _script_block(packages: Sequence[str]) -> str:
    dependencies = [f"fastmcp=={importlib.metadata.version('fastmcp')}", *packages]
    lines = [
        "# /// script",
        '# requires-python = ">=3.13"',
        "# dependencies = [",
        *(f"#     {json.dumps(dependency)}," for dependency in dependencies),
        "# ]",
    ]
    return "\n".join(lines) + _BLOCK_END


def filled_runner(runner: str, packages: Sequence[str]) -> str:
    """``runner`` with the script block it opens with written for the platform's fastmcp and ``packages``."""
    _, _, body = runner.partition(_BLOCK_END)
    return _script_block(packages) + body


def shipped_runner() -> str:
    """The text of the runner the package ships."""
    return resources.files("tai42_skeleton.code_tools").joinpath("runner", _RUNNER).read_text(encoding="utf-8")


def code_launch(record: CustomConnectorRecord) -> McpServerDescriptor:
    """The launch of the code tool ``record``; a package that is not pinned raises ``ValueError``."""
    packages = record.definition.get("packages", [])
    for line in packages:
        if _PINNED.fullmatch(line) is None:
            raise ValueError(f"connector {record.name}: package {line} must be pinned as name==version")
    return McpServerDescriptor(
        type="sandbox",
        command="uv",
        args=["run", "--frozen", "--script", _RUNNER, _CODE],
        env={"TAI42_CODE_TOOL_RESULT_MAX_BYTES": str(sandbox_settings().exec_output_max_bytes)},
        files={_CODE: record.definition["code"], _RUNNER: filled_runner(shipped_runner(), packages)},
        prepare=LaunchPrepare(command=["uv", "lock", "--script", _RUNNER], keeps=[_RUNNER, f"{_RUNNER}.lock"]),
    )


__all__ = ["code_launch", "filled_runner", "shipped_runner"]
