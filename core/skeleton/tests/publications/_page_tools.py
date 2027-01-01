"""The tools a published page calls in the tests of its door, one per way a run ends."""

from __future__ import annotations

from typing import Any

from fastmcp.tools.base import ToolResult
from tai42_contract.access_control import acting_identity, acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.secrets import SecretValue
from tai42_contract.tools import TOOL_META_PAUSES

from tai42_skeleton.app.writer_exit import current_writer_exit_scope
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.states.context import current_state_context


@tai42_app.tools.tool
def page_whoami() -> dict[str, Any]:
    """Whom the run acts for, what it acts as and the door it entered through."""
    context = current_state_context()
    return {
        "principal": acting_principal(),
        "acting": acting_identity() is not None,
        "door": None if context is None else context.door,
    }


@tai42_app.tools.tool
def page_double(number: int) -> int:
    """Twice ``number``."""
    return number * 2


@tai42_app.tools.tool(tier="fenced")
def page_fenced() -> str:
    """Return a word, for an administrator alone."""
    return "fenced"


@tai42_app.tools.tool
def page_nothing() -> None:
    """Return nothing."""


@tai42_app.tools.tool
def page_secret() -> dict[str, Any]:
    """Return a secret beside a plain value."""
    return {"token": SecretValue("tok-4242-xyzzy"), "plain": 1}


@tai42_app.tools.tool
def page_refuses_value() -> None:
    """Refuse the call as a bad request."""
    raise BadRequestError("the value is out of range")


@tai42_app.tools.tool
def page_conflicts() -> None:
    """Refuse the call as a conflict."""
    raise ConflictError("the entry is taken")


@tai42_app.tools.tool
def page_breaks() -> None:
    """Fail."""
    raise RuntimeError("the upstream is gone")


@tai42_app.tools.tool
def page_answers_failed() -> ToolResult:
    """Return a failed call's result."""
    return ToolResult(content="the item is gone", is_error=True)


@tai42_app.tools.tool
def page_changes_configuration() -> None:
    """Ask for the writer's exit a configuration change is held under."""
    current_writer_exit_scope("a configuration change")


@tai42_app.tools.tool(meta={TOOL_META_PAUSES: True})
def page_asks() -> SuspendedInteraction:
    """Pause on a question."""
    return SuspendedInteraction(interaction_id="q-1")


@tai42_app.tools.tool
async def page_calls(tool_name: str, arguments: dict[str, Any]) -> Any:
    """Run ``tool_name`` on ``arguments`` inside this run."""
    return await tai42_app.tools.run_tool(tool_name, arguments)
