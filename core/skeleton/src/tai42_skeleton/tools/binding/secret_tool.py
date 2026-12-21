"""The FastMCP tool subclass that reveals wrapped secrets (and re-emits the suspended-interaction marker)."""

import inspect
import json
from collections.abc import Callable
from typing import Any

import mcp.types
from fastmcp.decorators import get_fastmcp_meta
from fastmcp.tools.base import ToolResult, _convert_to_single_content_block
from fastmcp.tools.function_tool import FunctionTool
from makefun import create_function
from tai42_contract.interactions import ParkSignal, ResumeBuffered, ResumeHandedOff, RunEnd, SuspendedInteraction
from tai42_contract.secrets import contains_secrets, mask_secrets, unwrap_secrets
from tai42_kit.interactions.park_marker import (
    resume_buffered_marker,
    resume_handed_off_marker,
    suspended_interaction_marker,
)
from tai42_kit.media import holds_media_content
from tai42_kit.utils.data import makefun_func_name

from tai42_skeleton.tools.binding.refusal_tool import _RefusalAsToolErrorTool
from tai42_skeleton.tools.binding.schema import _parse_tool_function, _refuse_var_positional, _resolved_signature
from tai42_skeleton.tools.reveal_gate import InprocessRevealGate, inprocess_reveal_gate, note_secret_reveal
from tai42_skeleton.tools.run_value import serialize_tool_result, tool_result_structured_value


def _carry_out(gate: InprocessRevealGate, raw_value: Any) -> Any:
    """Stow on ``gate`` what FastMCP's serialization of ``raw_value`` would lose, and return what it may serialize.

    The ``ToolResult`` made of the returned value is never the dispatch's value where something was stowed.
    """
    if isinstance(raw_value, ParkSignal | RunEnd):
        # Each is read by TYPE: flattened to a plain dict, a park would pass for a terminal result and its later
        # answer strand, and a run's end would be shaped as another's.
        gate.typed_return = serialize_tool_result(raw_value)
        gate.has_typed_return = True
        return mask_secrets(gate.typed_return.result) if isinstance(raw_value, RunEnd) else raw_value
    if contains_secrets(raw_value):
        gate.payload = raw_value
        gate.has_payload = True
        return mask_secrets(raw_value)
    return raw_value


def _carries_value(block: mcp.types.ContentBlock, value: Any) -> bool:
    """Whether ``block`` is a text block whose text is ``value`` or parses as JSON to it."""
    if not isinstance(block, mcp.types.TextContent):
        return False
    if block.text == value:
        return True
    try:
        return json.loads(block.text) == value
    except ValueError:
        return False


class _SecretRevealingTool(_RefusalAsToolErrorTool):
    """A FastMCP tool that reveals wrapped secrets in its return before the MCP ``tools/call`` result is serialized.

    ``convert_result`` has three present-tense modes, keyed on the in-process
    reveal gate:

    * gate unarmed (a genuine MCP ``tools/call`` — main server, sub-MCP, a direct
      tool OR a preset reached FastMCP→``TransformedTool.run``) — REVEAL: the live
      caller gets the real value.
    * gate armed, the return carries a secret (an in-process preset dispatch whose
      forwarding fn re-entered this parent ``run``) — stow the RAW wrapper-bearing
      value on the gate and return a ToolResult of only the placeholder, so the
      dispatch hands its caller the wrapper intact while the ToolResult that flows
      back through the transform carries no leak and cannot crash on serialize.
    * gate armed, no secret — pass the value through unchanged, so a non-secret
      preset keeps the exact ``_tool_result_value`` path with zero drift.

    In every mode a returned ``ToolResult`` that is no error, has structured content and holds a
    media block is led by a text block of its structured value where no text block carries that
    value, so the media's reader reads the structured value beside it.

    The reveal must land here, before FastMCP's own serialization (which has no
    secret-aware step: ``ToolResult`` would drop a ``SecretValue`` — structured
    serialize raises, the text block masks it), not in a result-transforming
    middleware that only sees the already-serialized ``ToolResult``.
    """

    @classmethod
    def from_function(cls, fn: Callable[..., Any], **kwargs: Any) -> FunctionTool:  # pyright: ignore[reportIncompatibleMethodOverride]
        """Build the tool from ``fn`` as FastMCP does, its root as open as ``fn``'s.

        FastMCP refuses a function taking ``**extra``; such a function's tool is assembled by
        FastMCP from the same function without it, then takes ``fn`` and the platform's parse
        of its parameters (:func:`_parse_tool_function`), whose root admits every undeclared
        key as the ``**extra`` annotation says.
        """
        _refuse_var_positional(fn)
        if all(p.kind is not inspect.Parameter.VAR_KEYWORD for p in inspect.signature(fn).parameters.values()):
            return super().from_function(fn, **kwargs)
        signature = _resolved_signature(fn)
        declared = [p for p in signature.parameters.values() if p.kind is not inspect.Parameter.VAR_KEYWORD]
        name = getattr(fn, "__name__", type(fn).__name__)
        closed = create_function(
            func_signature=signature.replace(parameters=declared),
            func_impl=fn,
            func_name=makefun_func_name(name),
            qualname=getattr(fn, "__qualname__", name),
            module_name=fn.__module__,
        )
        closed.__name__ = name
        closed.__doc__ = fn.__doc__
        if (fastmcp_meta := get_fastmcp_meta(fn)) is not None:
            closed.__fastmcp__ = fastmcp_meta  # pyright: ignore[reportFunctionMemberAccess]
        parsed = _parse_tool_function(fn)
        tool = super().from_function(closed, **kwargs)
        return tool.model_copy(update={"fn": parsed.fn, "parameters": parsed.input_schema})

    def convert_result(self, raw_value: Any) -> ToolResult:
        if isinstance(raw_value, mcp.types.CallToolResult) and raw_value.isError:
            # An MCP-mounted tool body returns a whole ``CallToolResult`` only for a dispatch
            # error (auth blocked, upstream unavailable, or a failed remote call): honour its
            # ``isError`` on the wire so the MCP ``tools/call`` edge marks it a tool error rather
            # than a schema-violating success. Without this, FastMCP's serialization would drop
            # the flag and feed the serialized envelope into the tool's advertised output schema,
            # which a strict-schema client then rejects. The framed connector envelope rides the
            # content unchanged, so a client still recovers the code/message from it.
            return ToolResult(
                content=list(raw_value.content),
                structured_content=raw_value.structuredContent,
                is_error=True,
            )
        if isinstance(raw_value, ToolResult):
            return self._led_by_its_structured_value(raw_value)
        gate = inprocess_reveal_gate.get()
        if gate is not None:
            return super().convert_result(_carry_out(gate, raw_value))
        if isinstance(raw_value, SuspendedInteraction):
            # Unarmed MCP edge: an async ask through this tool (or a preset over it)
            # parked the caller and returned this sentinel. FastMCP's own serialization
            # would FLATTEN the pydantic model into ``structured_content`` (its plain
            # fields), dropping the reserved marker key a dispatch edge recognizes a park
            # by — so the park would record ``success``. Emit the same reserved marker the
            # in-graph seam commits, as the result's ``structured_content``, so
            # ``McpToolEdgeMiddleware`` records the park by its interaction id at this
            # edge exactly as the in-process seam records it by the sentinel's TYPE. Built
            # as the ToolResult's structured content directly (never routed through the
            # tool's output_schema) since the marker is a control signal, not the tool's
            # declared output — it must ride the wire top-level, unwrapped, whatever the
            # base tool's return schema. ``McpToolEdgeMiddleware`` advertises it beside the
            # declared output schema of every tool that can pause, so an MCP client's schema
            # validation accepts it.
            marker = suspended_interaction_marker(
                raw_value.interaction_id,
                raw_value.expiry_at,
                raw_value.resume_owner,
                interaction_ids=raw_value.interaction_ids,
                caller_interaction_ids=raw_value.caller_interaction_ids,
            )
            return ToolResult(structured_content=marker)
        if isinstance(raw_value, ResumeBuffered):
            # Unarmed MCP edge: a resume that left sibling asks open returned this partial.
            # Flattened to its plain fields it would read as a terminal result, so it rides the
            # wire as its own reserved marker, emitted and advertised exactly as the
            # suspended-interaction marker above.
            return ToolResult(structured_content=resume_buffered_marker(raw_value.remaining_ids))
        if isinstance(raw_value, ResumeHandedOff):
            return ToolResult(structured_content=resume_handed_off_marker())
        if isinstance(raw_value, RunEnd):
            # Unarmed MCP edge: the caller gets the output alone; whose end it is concerns the platform.
            raw_value = raw_value.result
        if contains_secrets(raw_value):
            # Unarmed MCP edge: this reveal exposes a secret into ``structured_content``.
            # Flag it so the preset output-schema guard redacts any validation failure
            # rather than let the plaintext ride the raised error into fastmcp's logs.
            note_secret_reveal()
        return super().convert_result(unwrap_secrets(raw_value))

    def _led_by_its_structured_value(self, result: ToolResult) -> ToolResult:
        """``result`` led by a text block of its structured value where it holds a media and no text carries it.

        The text block is written as FastMCP writes a returned value as content, by this tool's serializer.
        """
        if result.is_error or result.structured_content is None or not holds_media_content(result.content):
            return result
        value = tool_result_structured_value(result)
        if any(_carries_value(block, value) for block in result.content):
            return result
        lead = _convert_to_single_content_block(value, self.serializer)
        return result.model_copy(update={"content": [lead, *result.content]})
