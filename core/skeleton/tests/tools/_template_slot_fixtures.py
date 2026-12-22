"""Plain tools holding ``TemplatedText`` at several depths and in a dataclass, tool calls and untyped values.

``render_prompt`` renders its ``system_prompt`` through the template store, so a missing stored id fails the run.
"""

from __future__ import annotations

import dataclasses
from typing import Annotated, Any

from pydantic import BaseModel, Field, JsonValue
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolKwargsOf
from tai42_kit.utils.render import render_templated_text


@tai42_app.tools.tool
def render_items(items: list[TemplatedText], sep: str = "\n") -> str:
    """Render each item and join them."""
    return sep


class PromptSection(BaseModel):
    """A section of a prompt: its own text and the sections under it."""

    system_prompt: TemplatedText | None = None
    sections: list[PromptSection] = []


@tai42_app.tools.tool
async def render_prompt(
    user_message: TemplatedText | None = None,
    system_prompt: TemplatedText | None = None,
    sections: list[PromptSection] | None = None,
    max_steps: Annotated[int, Field(ge=1)] = 4,
) -> str:
    """Render the system prompt."""
    system = await render_templated_text(system_prompt) if system_prompt is not None else ""
    return f"system={system}"


@tai42_app.tools.tool
def shaped_answer(question: str, response_format: TemplatedText | dict[str, Any] | None = None) -> str:
    """Answer under a forced output shape."""
    return question


@tai42_app.tools.tool
def opaque_payload(payload: Any = None) -> str:
    """Take an opaque payload."""
    return "ok"


class JudgedQuestion(BaseModel):
    """A question over JSON content."""

    instructions: str | dict[str, JsonValue] | list[JsonValue]
    criteria: JsonValue = None


@tai42_app.tools.tool
def judge_state(state: JsonValue, questions: dict[str, JudgedQuestion]) -> str:
    """Judge a JSON state against the questions."""
    return "ok"


class HandlerSpec(BaseModel):
    """A tool to call and the kwargs of that call."""

    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


@tai42_app.tools.tool
def dispatch_handler(handler: HandlerSpec) -> str:
    """Call the handler's tool."""
    return "ok"


@tai42_app.tools.tool
def call_with(
    tool: str | None = None, tool_kwargs: Annotated[dict[str, Any] | None, ToolKwargsOf("tool")] = None
) -> str:
    """Call ``tool`` with ``tool_kwargs``."""
    return "ok"


class ListedHandler(BaseModel):
    """A tool to call and kwargs typed as a list."""

    tool: str | None = None
    tool_kwargs: Annotated[list[Any], ToolKwargsOf("tool")] = Field(default_factory=list)


@tai42_app.tools.tool
def dispatch_listed(h: ListedHandler) -> str:
    """Call the listed handler's tool."""
    return "ok"


@tai42_app.tools.tool
def call_marked_in_union(
    tool: str | None = None, tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] | None = None
) -> str:
    """Call ``tool`` with ``tool_kwargs``, the mark inside the parameter's type."""
    return "ok"


@tai42_app.tools.tool
def call_without_tool(tool_kwargs: Annotated[dict[str, Any] | None, ToolKwargsOf("tool")] = None) -> str:
    """Take marked kwargs with no ``tool`` parameter beside them."""
    return "ok"


@dataclasses.dataclass
class DataclassSpec:
    """A templated text held in a dataclass."""

    prompt: TemplatedText


@tai42_app.tools.tool
def render_dataclass(spec: DataclassSpec) -> str:
    """Render the spec's prompt."""
    return "ok"
