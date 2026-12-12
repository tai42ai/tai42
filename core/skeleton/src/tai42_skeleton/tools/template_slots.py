"""Where the input a run of a tool validates can name stored references, and the stored ids and tool calls it names.

The annotations are the ones the run validates against: a registered agent's ``ToolInput``
fields, constraints included, else the resolved signature of a registered ``FunctionTool``
(an extension branch's own included). A tool with no Python input to read, or a name the
registry does not serve, answers ``None`` and names nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastmcp.server.dependencies import without_injected_parameters
from fastmcp.tools.function_tool import FunctionTool
from pydantic import TypeAdapter, ValidationError
from tai42_kit.typed_stored_refs import (
    TemplatedTextAt,
    ToolCall,
    field_annotation,
    field_names_stored_refs,
    field_stored_refs,
)

from tai42_skeleton.app import instance
from tai42_skeleton.model_refusals import refusals_text
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.binding.schema import _VAR_PARAM_KINDS, _resolved_signature


async def tool_input_annotations(tool: str) -> Mapping[str, Any] | None:
    """The annotation, constraints included, that a run of ``tool`` validates each input field against.

    ``None`` for a tool with no Python input model to read.
    """
    agent = instance.app.agents.all_agents().get(tool)
    if agent is not None:
        return {name: field_annotation(field) for name, field in agent.ToolInput.model_fields.items()}
    try:
        bound = await instance.app.tools.get_tool(tool)
    except UnknownToolError:
        return None
    if not isinstance(bound, FunctionTool):
        return None
    signature = _resolved_signature(without_injected_parameters(bound.fn))
    return {
        name: param.annotation
        for name, param in signature.parameters.items()
        if param.kind not in _VAR_PARAM_KINDS and param.annotation is not param.empty
    }


async def annotated_stored_refs(tool: str, kwargs: Mapping[str, Any]) -> list[TemplatedTextAt | ToolCall]:
    """Every templated text and tool call ``kwargs`` holds through ``tool``'s input annotations.

    In field, then document order. The kwargs are read as the record of the tool's input, so a tool
    call declared on the input's own fields is read with its tool sibling. Reads only the fields
    given whose annotation names a stored reference. A position of a kind the platform does not
    read, and a tool call the input declares that the platform cannot read — a mark inside a type,
    a marked field that is no mapping, a sibling absent or no string field — are refused before any
    value is read, as ``ValueError``
    "<field> of tool <tool> cannot be read: <position> <fault>". A value the annotation refuses,
    kwargs given with no tool, or a tool sibling holding no tool name is ``ValueError``
    "<field> is not a valid value for tool <tool>: …", quoting no value.
    """
    fields = await tool_input_annotations(tool)
    if fields is None:
        return []
    values: dict[str, Any] = dict(kwargs)
    refs: list[TemplatedTextAt | ToolCall] = []
    for name, annotation in fields.items():
        if name not in kwargs:
            continue
        try:
            names_refs = field_names_stored_refs(fields, name)
        except ValueError as exc:
            raise ValueError(f"{name} of tool {tool!r} cannot be read: {exc}") from exc
        if not names_refs:
            continue
        try:
            values[name] = TypeAdapter(annotation).validate_python(kwargs[name])
            refs.extend(field_stored_refs(fields, values, name, ""))
        except ValidationError as exc:
            raise ValueError(
                f"{name} is not a valid value for tool {tool!r}: {refusals_text(annotation, exc)}"
            ) from exc
        except ValueError as exc:
            raise ValueError(f"{name} is not a valid value for tool {tool!r}: {exc}") from exc
    return refs


__all__ = ["annotated_stored_refs", "tool_input_annotations"]
