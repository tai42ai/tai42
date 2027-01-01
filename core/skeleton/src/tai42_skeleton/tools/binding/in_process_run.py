"""A tool's run in process: the body one attempt runs, and the answer made of its return once the attempts are over.

A preset runs as a direct call of its base does: its body is its base's on the arguments the preset makes of its
caller's, decided for the bound identity on those arguments where they are made. Its output stage is applied to the
reduced return, so what a reduction or a stage refuses fails no attempt.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import without_injected_parameters
from fastmcp.tools.base import Tool, ToolResult
from fastmcp.tools.function_tool import FunctionTool
from fastmcp.utilities.types import get_cached_typeadapter
from pydantic import ValidationError
from tai42_contract.interactions import ParkSignal, RunEnd
from tai42_contract.presets import PresetOutputStage
from tai42_contract.tools import FailureState, note_failure_state

from tai42_skeleton.exceptions.exceptions import ToolInputRefusedError
from tai42_skeleton.tools.binding.argument_refusal import arguments_refused
from tai42_skeleton.tools.binding.arguments import _validation_wrapper
from tai42_skeleton.tools.binding.call_connection import (
    CONNECTION_ARGUMENT,
    preset_connection_of,
    takes_the_seams_connection,
)
from tai42_skeleton.tools.binding.preset_tool import PresetTool
from tai42_skeleton.tools.context_bridge import bridge_context
from tai42_skeleton.tools.failed_result import is_failed_result
from tai42_skeleton.tools.run_value import content_form, tool_run_value
from tai42_skeleton.tools.stage_frames import preset_frame
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError, staged_value

type InProcessBody = Callable[[Mapping[str, Any]], Awaitable[Any]]

#: Converts the files a preset's arguments name, its owner given; answers what the preset's map reads of them.
type PresetFileConverter = Callable[[PresetTool, Mapping[str, Any], str], Awaitable[dict[str, Any]]]

_preset_file_converter: PresetFileConverter | None = None


def install_preset_file_converter(converter: PresetFileConverter) -> None:
    """Install the converter of the files a preset's caller hands it."""
    global _preset_file_converter
    _preset_file_converter = converter


def preset_file_converter() -> PresetFileConverter:
    """The installed converter of a preset's files; raises while none is installed."""
    if _preset_file_converter is None:
        raise RuntimeError("preset_file_converter is not installed: the build of the process app installs it")
    return _preset_file_converter


# Whether the innermost dispatch runs a plain function's body off the loop. An extension branch over a preset runs the
# preset inside its own body, where the dispatch is ambient.
_offloads_plain_functions: ContextVar[bool] = ContextVar("tai42_offloads_plain_functions", default=False)


@contextmanager
def offloading_plain_functions(offload: bool) -> Iterator[None]:
    """One dispatch, whose in-process bodies run a plain (non-coroutine) function on a worker thread if ``offload``."""
    token = _offloads_plain_functions.set(offload)
    try:
        yield
    finally:
        _offloads_plain_functions.reset(token)


def in_process_body(name: str, tool: Tool, fastmcp: FastMCP) -> InProcessBody:
    """The body of ``tool``, which a call dispatches as ``name``, as one attempt runs it on the call's arguments.

    A plain (non-coroutine) function runs where the dispatch says (:func:`offloading_plain_functions`).
    """
    if isinstance(tool, PresetTool):
        return _preset_body(tool, in_process_body(name, tool.parent_tool, fastmcp))
    if not isinstance(tool, FunctionTool):
        raise RuntimeError(f"Tool {name!r} has no callable body and cannot be run directly.")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
    return _function_body(name, tool, fastmcp)


def _preset_body(tool: PresetTool, base_body: InProcessBody) -> InProcessBody:
    """The body of the preset ``tool``: ``base_body`` on the arguments it makes, under the preset's frames.

    A preset with conversions first converts its caller's files, as its caller, once in each attempt.
    The bound identity's call of the base is authorized on those arguments before anything runs on them.
    """
    # Imported here: ``authz`` reaches back into this package.
    from tai42_skeleton.authz.execution import authorize_bound_dispatch

    async def run_preset(arguments: Mapping[str, Any]) -> Any:
        owner: str | None = None
        converted: dict[str, Any] = {}
        if tool.conversions:
            # Imported here: the presets reach back into this package.
            from tai42_skeleton.presets.ownership import stored_ownership

            owner = (await stored_ownership(tool.name)).owner
            converted = await preset_file_converter()(tool, arguments, owner)
        base_arguments = await tool.base_arguments(arguments, converted, owner)
        await authorize_bound_dispatch(tool.parent_tool.name, base_arguments)
        try:
            connection = await preset_connection_of(tool, base_arguments) or nullcontext()
        except Exception:
            # Whatever it raised, the base's body has not begun.
            note_failure_state(FailureState.NEVER_REACHED)
            raise
        with connection, preset_frame(tool.name, tool.stage):
            return await base_body(base_arguments)

    return run_preset


def _function_body(name: str, tool: FunctionTool, fastmcp: FastMCP) -> InProcessBody:
    """The body of the function ``tool``: its arguments validated, then its ``fn`` run.

    The ``connection`` argument the connector seam added is no argument of the function's.
    """
    # ``without_injected_parameters`` strips the fastmcp Context / ``Depends``
    # params from the signature AND, when called, resolves and injects them
    # before invoking ``fn``. Validation runs against that stripped signature,
    # and invocation goes through this same wrapper — calling the raw ``fn``
    # would bypass injection (a ctx tool raises TypeError; a Depends tool
    # receives the unresolved sentinel object).
    resolved_fn = without_injected_parameters(tool.fn)
    # A coroutine tool runs on the loop and is never offloaded: its author keeps CPU
    # work off the loop through ``tai42_app.compute``. Only a sync callable is
    # offloaded, and only when the dispatch opted in. ``iscoroutinefunction`` tracks the
    # wrapped async-ness through ``without_injected_parameters``.
    plain = not inspect.iscoroutinefunction(resolved_fn)
    # The injecting wrapper runs a plain function on a worker thread, whatever the dispatch says.
    threaded_by_injection = resolved_fn is not tool.fn and not inspect.iscoroutinefunction(tool.fn)
    seams_connection = takes_the_seams_connection(tool)

    async def run_function(arguments: Mapping[str, Any]) -> Any:
        if seams_connection:
            arguments = {name: value for name, value in arguments.items() if name != CONNECTION_ARGUMENT}
        offload = plain and _offloads_plain_functions.get()
        # A stable per-(resolved_fn, offload) wrapper: fastmcp caches
        # ``resolved_fn``, so this reuses one makefun wrapper across calls and
        # ``get_cached_typeadapter`` below hits its process-global LRU instead of
        # thrashing it with a per-call throwaway.
        safe_wrapper = _validation_wrapper(resolved_fn, offload)
        # In-process Context bridge: this invocation has no connected client, so
        # an injected ``ctx.elicit()`` routes to the interactions ``ask``
        # waiter and ``ctx.sample()`` falls back to the platform LLM. Under a live
        # request context the tool's Context stands for the client's own, so a
        # capable client still resolves in-client. ``asyncio.to_thread`` copies
        # contextvars into the offload thread, so the pushed context reaches the
        # sync path too.
        with bridge_context(fastmcp):
            type_adapter = get_cached_typeadapter(safe_wrapper)
            # The wrapper is async, so the validation alone runs here and the body under the await below.
            try:
                result = type_adapter.validate_python(arguments)
            except ValidationError as exc:
                raise arguments_refused(name, inspect.signature(safe_wrapper), arguments, exc) from exc
            if inspect.isawaitable(result):
                try:
                    result = await result
                except ToolInputRefusedError as exc:
                    raise ToolArgumentsRefusedError(name, str(exc)) from exc
            # A generator is read here once, by the attempt whose body it is; every reader of the return sees its list.
            # A plain one's body runs as it is read, so it is read where its function ran.
            if (offload or threaded_by_injection) and inspect.isgenerator(result):
                return await asyncio.to_thread(list, result)
            return await FunctionTool._materialize_generator(result)

    return run_function


def _passes_the_stages(returned: Any) -> bool:
    """Whether a body's return is a park signal, a ``RunEnd`` its own stages shaped, or a failed call's result."""
    return is_failed_result(returned) or isinstance(returned, ParkSignal | RunEnd)


def _stages(tool: Tool) -> list[PresetOutputStage]:
    """The stage of each preset ``tool`` is made of that has one, the outermost first."""
    stages: list[PresetOutputStage] = []
    while isinstance(tool, PresetTool):
        if tool.stage is not None:
            stages.append(tool.stage)
        tool = tool.parent_tool
    return stages


async def _run_preset_stages(tool: Tool, returned: Any, value: Any) -> Any:
    """``value``, the reduced return of ``tool``'s body, with the stage of each preset ``tool`` is made of applied.

    The innermost preset's stage is first. ``returned`` is the return ``value`` was reduced from, which says what no
    stage shapes. A refusal raises the tool error of the stage's words.
    """
    if _passes_the_stages(returned):
        return value
    for stage in reversed(_stages(tool)):
        value = await staged_value(stage, value)
    return value


def output_mapped(tool: Tool, returned: Any) -> bool:
    """Whether an output map of a preset in ``tool``'s chain made the answer a value of its own, not ``returned``'s."""
    return not _passes_the_stages(returned) and any(stage.output_map is not None for stage in _stages(tool))


async def in_process_answer(name: str, tool: Tool, returned: Any) -> Any:
    """What a call of ``tool`` dispatched as ``name`` answers of its body's return: reduced once, then staged."""
    return await _run_preset_stages(tool, returned, tool_run_value(name, returned))


async def preset_return(tool: PresetTool, returned: Any) -> Any:
    """What the preset ``tool`` returns to an extension that wraps it, its body having returned ``returned``.

    A return no stage reads is handed on as it is, as a wrapped base hands its own. One the stages read is handed on as
    the value they passed, since the reduction may have used up what it holds: the mapped value where an output map made
    one, else the return's JSON, each content block it returned kept as the block and a ``ToolResult`` as itself.
    """
    if _passes_the_stages(returned) or not _stages(tool):
        return returned
    value = await in_process_answer(tool.name, tool, returned)
    return value if output_mapped(tool, returned) else _handed_on(returned, value)


def checked_return(name: str, returned: Any, check: Callable[[Any], None]) -> Any:
    """What an extension of the tool ``name`` hands on of ``returned``, its value passed by ``check``.

    What no preset stage reads is no answer to check, and is handed on as it is.
    """
    if _passes_the_stages(returned):
        return returned
    value = tool_run_value(name, returned)
    check(value)
    return _handed_on(returned, value)


def _handed_on(returned: Any, value: Any) -> Any:
    """``value``, reduced from ``returned``, as a return: each content block kept, a ``ToolResult`` as itself."""
    return returned if isinstance(returned, ToolResult) else content_form(returned, value)


__all__ = [
    "InProcessBody",
    "checked_return",
    "in_process_answer",
    "in_process_body",
    "install_preset_file_converter",
    "offloading_plain_functions",
    "output_mapped",
    "preset_file_converter",
    "preset_return",
]
