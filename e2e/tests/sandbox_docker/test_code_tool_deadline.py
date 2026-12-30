"""A code tool's call that reaches its deadline, on the real docker provider with the published command image.

The call is ended with its child, and the process it ran under serves the next. The stack's MCP call timeout is short,
so it is a module of its own: two such stacks up at once on one engine end each other's sandboxes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.topology import Infra

from ._code_tool_support import definition_of, make_code_tool
from ._command_support import ask, booted_docker_command_stack, call_refusal

pytestmark = [
    pytest.mark.needs(
        "kind:connectors", "kind:identity", "mutable", "store", "topology:replicas", "process", "helper:docker-engine"
    ),
    pytest.mark.timeout(900),
]

#: The stack's MCP call timeout, longer than a sandbox that is up takes to start a server.
_CALL_SECONDS = 20


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    root = tmp_path_factory.mktemp("code-deadline")
    yield from booted_docker_command_stack(infra, root, TAI_MCP_CALL_TIMEOUT_SECONDS=str(_CALL_SECONDS))


async def test_a_call_that_reaches_its_deadline_is_ended_and_its_process_serves_the_next(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(stack, uniq)
    code = """
    import os
    import time
    from pathlib import Path


    def process() -> dict[str, int]:
        return {"process": os.getppid()}


    def hangs() -> None:
        Path("hung").write_text(str(os.getpid()))
        time.sleep(600)


    def ended() -> dict[str, bool]:
        hung = Path("/proc", Path("hung").read_text())
        ends = time.monotonic() + 5
        while hung.exists() and time.monotonic() < ends:
            time.sleep(0.1)
        return {"ended": not hung.exists()}
    """
    tool = await make_code_tool(stack, uniq, owner, definition_of(code))
    before = await ask(stack, tool.served("process"), owner.token)

    refusal = await call_refusal(stack, tool.served("hangs"), owner.token)

    # The runner and the platform end the call at one moment: either's words may come first.
    runner = f"hangs did not finish within {_CALL_SECONDS} s and was ended"
    platform = f"the tool 'hangs' on MCP '{tool.id}' could not be completed"
    assert runner in refusal or platform in refusal, refusal
    assert await ask(stack, tool.served("ended"), owner.token) == {"ended": True}
    assert await ask(stack, tool.served("process"), owner.token) == before
