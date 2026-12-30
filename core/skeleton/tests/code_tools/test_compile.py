"""The launch a code tool's record compiles to: the code beside the runner, whose script block names its packages."""

from __future__ import annotations

import importlib.metadata
import tomllib
from unittest.mock import AsyncMock

import pytest
from tai42_contract.connectors.providers import LaunchPrepare, McpServerDescriptor
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.code_tools.compile import code_launch, filled_runner
from tai42_skeleton.connectors.command_server.asking import CommandServer, OwnerAsking
from tai42_skeleton.connectors.command_server.server_process import ServerStart
from tai42_skeleton.connectors.custom.validation import validated_declaration

from ..connectors.command_server._servers import WRITTEN
from ._records import CODE, code_record

_FASTMCP = f"fastmcp=={importlib.metadata.version('fastmcp')}"


def _block(runner: str) -> dict[str, object]:
    """The script block ``runner`` opens with, read as TOML."""
    first, *lines = runner.splitlines()
    assert first == "# /// script"
    held = lines[: lines.index("# ///")]
    return tomllib.loads("\n".join(line.removeprefix("#").removeprefix(" ") for line in held))


@pytest.mark.parametrize("packages", [[], ["httpx==0.28.1", "ruamel.yaml==0.18.6", "torch==2.5.1+cpu"]])
def test_the_script_block_names_the_platform_s_library_then_the_packages(packages: list[str], small_runner: str):
    runner = filled_runner(f"# /// script\n# dependencies = []\n# ///\n{small_runner}", packages)
    assert _block(runner) == {"requires-python": ">=3.13", "dependencies": [_FASTMCP, *packages]}
    assert runner.endswith(f"\n# ///\n{small_runner}")
    assert runner.count("# ///") == 2


def test_the_launch_runs_the_code_under_the_runner_the_write_locks(monkeypatch: pytest.MonkeyPatch, small_runner: str):
    monkeypatch.setenv("TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES", "4096")
    reset_all_settings()
    launch = code_launch(code_record(packages=["httpx==0.28.1"]))
    runner = launch.files["tai42_code_tool.py"]
    assert _block(runner)["dependencies"] == [_FASTMCP, "httpx==0.28.1"]
    assert runner.endswith(small_runner)
    assert launch == McpServerDescriptor(
        type="sandbox",
        command="uv",
        args=["run", "--frozen", "--script", "tai42_code_tool.py", "tool.py"],
        env={"TAI42_CODE_TOOL_RESULT_MAX_BYTES": "4096"},
        files={"tool.py": CODE, "tai42_code_tool.py": runner},
        prepare=LaunchPrepare(
            command=["uv", "lock", "--script", "tai42_code_tool.py"],
            keeps=["tai42_code_tool.py", "tai42_code_tool.py.lock"],
        ),
    )


@pytest.mark.parametrize(
    "line", ["httpx", "httpx>=0.28", "httpx==0.28.*", "httpx == 0.28.1", "httpx==1,<2", "a @ https://x.test/a.whl", ""]
)
def test_a_package_that_is_not_pinned_is_refused(line: str):
    with pytest.raises(ValueError, match="pinned") as caught:
        validated_declaration(code_record(packages=["anyio==4.0.0", line]))
    assert str(caught.value) == f"connector shouts: package {line} must be pinned as name==version"


@pytest.mark.usefixtures("small_runner")
def test_a_start_writes_the_kept_runner_and_lock_over_the_launch_s():
    record = code_record()
    kept = {"tai42_code_tool.py": "the kept runner", "tai42_code_tool.py.lock": "the lock"}
    server = CommandServer(
        title=record.connector_id,
        connector_id=record.connector_id,
        type_id=record.type,
        display_name=record.display_name,
        owner=record.owner,
        launch=code_launch(record),
        profile=record.sandbox_profile,
        call_timeout_seconds=300.0,
        probe_timeout_seconds=15.0,
    )
    start = ServerStart(asking=OwnerAsking(server=server, listed_at=WRITTEN, prepared=kept), spec=AsyncMock())
    assert start.files == {"tool.py": CODE, **kept}
