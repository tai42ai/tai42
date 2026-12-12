"""Plain tools whose parameters hold ``TemplatedText`` at several depths and in a dataclass, tool calls, an ``Any``."""

from __future__ import annotations

import dataclasses
from typing import Annotated, Any

from pydantic import BaseModel, Field
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolKwargsOf


@tai42_app.tools.tool
def render_items(items: list[TemplatedText], sep: str = "\n") -> str:
    """Render each item and join them."""
    return sep


@tai42_app.tools.tool
def shaped_answer(question: str, response_format: TemplatedText | dict[str, Any] | None = None) -> str:
    """Answer under a forced output shape."""
    return question


@tai42_app.tools.tool
def opaque_payload(payload: Any = None) -> str:
    """Take an opaque payload."""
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
