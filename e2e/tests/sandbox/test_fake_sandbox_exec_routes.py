"""The fake provider's exec routes: an argv that starts with a routed prefix runs the script named for it."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import SandboxError, SandboxSessionSpec, SandboxStreamChunk, SandboxStreamExit

from tai42_e2e_fixtures.sandbox_runner import EXEC_ROUTES_SETTING, resolve_launch

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

# A stand-in program: it prints its arguments, a variable of the exec's, and what it reads on stdin.
_SCRIPT = """\
import os, sys
print(sys.argv[1:], os.environ.get("ACME"), os.environ.get("SANDBOX_FAKE_EXEC_ROUTES"), sys.stdin.read())
"""


def _route(monkeypatch: pytest.MonkeyPatch, routes: object) -> None:
    monkeypatch.setenv(EXEC_ROUTES_SETTING, json.dumps(routes))


def test_a_routed_prefix_runs_its_script_with_the_words_after_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _route(monkeypatch, {"python3 -m engine.main": "/scripts/engine.py"})
    assert resolve_launch(["python3", "-m", "engine.main", "start", "--now"]) == [
        sys.executable,
        "/scripts/engine.py",
        "start",
        "--now",
    ]
    assert resolve_launch(["python3", "-m", "engine.main"]) == [sys.executable, "/scripts/engine.py"]


def test_the_longer_of_two_prefixes_routes_the_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    _route(monkeypatch, {"engine": "/all.py", "engine start": "/start.py"})
    assert resolve_launch(["engine", "start", "x"]) == [sys.executable, "/start.py", "x"]
    assert resolve_launch(["engine", "stop"]) == [sys.executable, "/all.py", "stop"]


def test_a_prefix_is_whole_words_written_as_a_shell_line(monkeypatch: pytest.MonkeyPatch) -> None:
    _route(monkeypatch, {"'/opt/the engine' start": "/start.py"})
    assert resolve_launch(["/opt/the engine", "start"]) == [sys.executable, "/start.py"]
    assert resolve_launch(["/opt/the engine", "started"]) == ["/opt/the engine", "started"]
    assert resolve_launch(["/opt/the engine"]) == ["/opt/the engine"]


@pytest.mark.parametrize("routed", [True, False])
def test_an_argv_no_route_takes_spawns_as_without_routes(monkeypatch: pytest.MonkeyPatch, routed: bool) -> None:
    if routed:
        _route(monkeypatch, {"engine": "/engine.py"})
    else:
        monkeypatch.delenv(EXEC_ROUTES_SETTING, raising=False)
    assert resolve_launch(["sh", "-c", "true"]) == ["sh", "-c", "true"]
    assert resolve_launch(["python3", "-c", "pass"]) == [sys.executable, "-c", "pass"]


@pytest.mark.parametrize(
    ("raw", "refusal"),
    [
        ("{", f"{EXEC_ROUTES_SETTING} is not JSON: "),
        ("[]", f"{EXEC_ROUTES_SETTING} is not a JSON object from an argv prefix to a script"),
        ('{"": "/x.py"}', f"{EXEC_ROUTES_SETTING} holds a prefix with no words"),
        ('{"\'a": "/x.py"}', f'{EXEC_ROUTES_SETTING} holds the prefix "\'a", no shell line: No closing quotation'),
        ('{"a": ""}', f"{EXEC_ROUTES_SETTING} names no script for the prefix 'a'"),
        ('{"a": 1}', f"{EXEC_ROUTES_SETTING} names no script for the prefix 'a'"),
    ],
)
def test_a_setting_that_holds_no_routes_refuses_every_exec(
    monkeypatch: pytest.MonkeyPatch, raw: str, refusal: str
) -> None:
    monkeypatch.setenv(EXEC_ROUTES_SETTING, raw)
    with pytest.raises(SandboxError) as raised:
        resolve_launch(["true"])
    assert str(raised.value).startswith(refusal)


async def test_both_exec_doors_run_the_routed_script(
    fake_sandbox: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = tmp_path / "stand_in.py"
    script.write_text(_SCRIPT, encoding="utf-8")
    _route(monkeypatch, {"engine run": str(script)})
    env = {"ACME": SecretStr("value")}
    session = await fake_sandbox.create_session(
        SandboxSessionSpec(image="host", workspace_key="routes", durability="ephemeral", ttl_seconds=60)
    )
    try:
        result = await session.exec(["engine", "run", "one"], env=env, stdin=b"typed", timeout_seconds=30)
        assert (result.exit_code, result.stdout) == (0, "['one'] value None typed\n")

        handle = await session.exec_start(["engine", "run", "two"], env=env, timeout_seconds=30)
        await handle.write_stdin(b"typed")
        await handle.close_stdin()
        items = [item async for item in handle.output]
        await handle.kill()
        printed = b"".join(item.data for item in items if isinstance(item, SandboxStreamChunk))
        assert printed == b"['two'] value None typed\n"
        assert items[-1] == SandboxStreamExit(exit_code=0)
    finally:
        await session.destroy()
