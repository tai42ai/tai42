"""Binds registered tools as framework-neutral :class:`~tai42_contract.tools.ClientTool` handles.

An in-process agent engine drives a bound tool through its handle: the handle carries the full
registered name, the description and the argument schema the MCP edge advertises, and its
``invoke`` dispatches the tool through the one ``run_tool`` seam (the gate, the dispatch scope,
the execution-identity gate, the retry, the undeclared-park refusal) in the handle's own form:
argument validation, park detection, what the handle hands of the result
(:mod:`~tai42_skeleton.tools.binding.client_result`), and the seam's refusal of the call and the
tool's own failure as a model-visible :class:`~tai42_contract.tools.ClientToolError`; every other
error, the ask park seam's caller-ask refusal among them, propagates raw. A transformed tool runs
its own transform, which validates its arguments. The adaptation to any one engine's tool type
lives with that engine.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, cast

from fastmcp import FastMCP
from fastmcp.server.dependencies import without_injected_parameters
from fastmcp.tools.base import Tool
from fastmcp.tools.function_tool import FunctionTool
from fastmcp.tools.tool_transform import TransformedTool
from fastmcp.utilities.types import get_cached_typeadapter
from makefun import create_function
from pydantic import ValidationError
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.interactions import CallerAskNoLanding, ResumeBuffered, RunTerminalFailed, SuspendedInteraction
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.tools import ClientTool, ClientToolError, UndeclaredPauseError
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.llm.models import check_tool_name
from tai42_kit.utils.data import makefun_func_name
from tai42_kit.utils.unset import without_unset

from tai42_skeleton.operations.errors import ForbiddenError, PermissionDeniedError
from tai42_skeleton.runs.recorded_values import error_text
from tai42_skeleton.tools.binding.argument_refusal import arguments_refused
from tai42_skeleton.tools.binding.branch import _BranchBindingMixin
from tai42_skeleton.tools.binding.client_result import handed_function_result, handed_transformed_result
from tai42_skeleton.tools.binding.dispatch import _DispatchMixin
from tai42_skeleton.tools.binding.errors import ToolArgumentsRefusedError, UnknownToolError
from tai42_skeleton.tools.binding.schema import _resolved_signature
from tai42_skeleton.tools.binding.transformed_run import TransformedRun, run_transformed_tool_with_result
from tai42_skeleton.tools.context_bridge import bridge_context
from tai42_skeleton.tools.dispatch_scope import DispatchScope
from tai42_skeleton.tools.tool_errors import tool_error_words

logger = logging.getLogger(__name__)

# The seam's refusals of a call before the tool's body runs: the tier fence, the caller's reach
# (a no-caller dispatch, a preset out of reach or disabled), the identity's authorization, the call's
# connection, the tool no longer registered under its name, and the arguments its signature does not take.
_SEAM_REFUSALS = (
    ForbiddenError,
    PermissionDeniedError,
    RecordOutOfReachError,
    RecordDisabledError,
    ConnectionRefusedByResolverError,
    UnknownToolError,
    ToolArgumentsRefusedError,
)


@dataclass(frozen=True)
class BoundClientTool:
    """A registered tool bound for in-process use; implements :class:`~tai42_contract.tools.ClientTool`."""

    name: str
    description: str
    input_schema: dict[str, Any]
    _call: Callable[[Mapping[str, Any]], Awaitable[Any]] = field(repr=False)

    async def invoke(self, arguments: Mapping[str, Any]) -> Any:
        """Run the tool once with ``arguments``."""
        return await self._call(arguments)


@lru_cache(maxsize=2048)
def _argument_validator(resolved_fn: Callable[..., Any]) -> Callable[..., dict[str, Any]]:
    """A stable wrapper presenting ``resolved_fn``'s signature that returns the validated arguments.

    Validated through fastmcp's process-global ``get_cached_typeadapter`` over the same resolved
    signature the ``run_tool`` seam validates against, so a call is accepted or refused exactly as
    there. Keyed on ``resolved_fn`` (fastmcp's process-cached ``without_injected_parameters`` wrapper),
    so one wrapper serves every call.
    """

    def collect(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    return create_function(
        _resolved_signature(resolved_fn),
        cast(Callable[[Any], Any], collect),
        func_name=makefun_func_name(resolved_fn.__name__),
    )


def _validated_arguments(tool_name: str, target: Callable[..., Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """``arguments`` validated against ``target``'s signature."""
    validator = _argument_validator(target)
    try:
        return get_cached_typeadapter(validator).validate_python(arguments)
    except ValidationError as exc:
        raise arguments_refused(tool_name, inspect.signature(validator), arguments, exc) from exc


async def _invoke_tool_body(target: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
    """Invoke the tool BODY with ``kwargs``, awaiting an awaitable return."""
    result = target(**kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result


def _body_failure_error(tool_name: str, exc: Exception) -> ClientToolError:
    """The model-visible :class:`ClientToolError` for the tool body's OWN failure ``exc``.

    A driver's FAILED terminal RAISES :class:`RunTerminalFailed` carrying the outcome WHOLE: an
    agent loop reads a tool failure as TEXT, so the whole opaque outcome is rendered as JSON text
    (the contract helper, reading no key inside it, naming no engine). A platform refusal the body
    met answers the refusal's words; a tool error it raised answers its own words. Neither is logged
    as a failure. Any other body failure becomes the generic named tool error.
    """
    if isinstance(exc, RunTerminalFailed):
        return ClientToolError(tool_name, failed_outcome_text(exc.outcome))
    words = tool_error_words(exc)
    if words is not None:
        return ClientToolError(tool_name, words)
    text = error_text(exc)
    logger.warning("in-process tool %r failed: %s", tool_name, text, exc_info=exc)
    return ClientToolError(tool_name, f"Error calling tool {tool_name!r}: {text}")


class _ClientToolCall:
    """One client-tool handle's call in the handle's own form, as the ``run_tool`` seam dispatches it.

    Remembers the body's own last failure, so the handle maps that failure — and nothing of the
    seam around it (the gate, the identity gate, validation, the park refusal) — to a model-visible
    tool error once the seam's retry has spent its attempts; and what the handle hands of the run
    that settled, :attr:`handed`. An undeclared park and the ask park seam's caller-ask refusal
    (:class:`~tai42_contract.interactions.CallerAskNoLanding`) met in the body are no failure of
    its own: both propagate raw.
    """

    def __init__(self, binding: _ClientToolsMixin, tool_obj: Tool, bound_run: _ClientBody) -> None:
        """Bind the handle's tool, the registration the handle was built over, and its run."""
        self._binding = binding
        self._tool_obj = tool_obj
        self._bound_run = bound_run
        self._run = bound_run
        self._made: Any = None
        self.body_failure: Exception | None = None
        self.handed: Any = None

    async def invoke(self, arguments: dict[str, Any]) -> Any:
        """Run the tool body once on ``arguments``.

        Under a bound identity the tool is re-resolved from the name LIVE, so the registration
        decided about is the one that runs — a handle outlives an agent turn, and a preset re-based
        or deleted mid-turn would otherwise run its stale body; a vanished registration fails
        loudly as an unknown tool.
        """
        binding = self._binding
        run = (
            binding._client_body(await binding._resolve_run_target(self._tool_obj.name))
            if binding._bound_execution_identity() is not None
            else self._bound_run
        )
        self._run = run
        kwargs = await run.prepare(arguments)
        try:
            made = await run.body(kwargs)
        except (UndeclaredPauseError, CallerAskNoLanding):
            # An undeclared park refused by a dispatch inside the body is a registration fault, and the
            # ask park seam's caller-ask refusal ends the run that asked: each propagates raw, never as
            # a tool error the model could route around.
            raise
        except Exception as exc:
            # A transformed tool's own run refuses its arguments; one of another tool is a call the body made.
            if not (isinstance(exc, ToolArgumentsRefusedError) and exc.tool_name == self._tool_obj.name):
                self.body_failure = exc
            raise
        self._made = made
        return run.value(made)

    def parked(self, result: Any) -> bool:
        """Whether ``result`` is one of the contract's two park signals."""
        return isinstance(result, (SuspendedInteraction, ResumeBuffered))

    async def settle(self, scope: DispatchScope, result: Any) -> None:
        """Make what the handle hands of the run, refusing what it cannot hand, then record ``result`` on ``scope``."""
        if not self.parked(result):
            self.handed = self._run.hand(self._made)
        scope.observe(result)


@dataclass(frozen=True)
class _ClientBody:
    """A client tool's run.

    ``prepare`` validates the supplied arguments and ``body`` runs the tool on them; of what the body
    made, ``value`` reads the run's value, the ``run_tool`` seam's, and ``hand`` what the handle hands.
    """

    prepare: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
    body: Callable[[dict[str, Any]], Awaitable[Any]]
    value: Callable[[Any], Any]
    hand: Callable[[Any], Any]


class _ClientToolsMixin(_DispatchMixin, _BranchBindingMixin):
    """Binds registered tools as framework-neutral handles an in-process agent engine invokes."""

    async def get_client_tools(self, names: list[str] | None = None) -> list[ClientTool]:
        """The framework-neutral handles of the tools named in ``names`` (all when ``None``).

        An unknown name raises :class:`UnknownToolError`; a name longer than a bound tool name may be
        raises ``ToolNameTooLongError`` (never truncated). Each handle advertises the tool's
        ``parameters`` — the schema the MCP edge advertises, injected Context/``Depends`` parameters
        stripped — and its description.
        """
        tools = await self.get_tools()
        for name in names or []:
            if name not in tools:
                raise UnknownToolError(name)
        handles: list[ClientTool] = []
        for name, tool_obj in tools.items():
            if names and name not in names:
                continue
            check_tool_name(name)
            handles.append(
                BoundClientTool(
                    name=name,
                    description=tool_obj.description or "",
                    input_schema=tool_obj.parameters,
                    _call=self._client_call(tool_obj),
                )
            )
        return handles

    def _client_call(self, tool_obj: Tool) -> Callable[[Mapping[str, Any]], Awaitable[Any]]:
        """The call one handle's ``invoke`` runs: a dispatch of the tool through the ``run_tool`` seam.

        The seam gates, scopes, authorizes and retries it and refuses an undeclared park; the
        handle's own form (:class:`_ClientToolCall`) validates the arguments, runs the body, detects
        a park and makes what it hands of the result. The body's own failure and the seam's refusal
        of the call before the body runs (:data:`_SEAM_REFUSALS`, in the seam's own words, chained
        from its error) reach the model as a :class:`ClientToolError`; every other error of the seam
        propagates raw, the ask park seam's caller-ask refusal among them. A park signal is
        returned as it is. The model never sees a secret value: the engine feeds a result to the
        model, its checkpoint and its trace, so a wrapped secret is masked before it leaves here.
        """
        name = tool_obj.name
        # Built at bind, so a registration no handle can run is refused before the engine holds it.
        bound_run = self._client_body(tool_obj)

        async def call(arguments: Mapping[str, Any]) -> Any:
            door_call = _ClientToolCall(self, tool_obj, bound_run)
            try:
                result = await self.run_tool(name, without_unset(arguments), door_call=door_call)
            except Exception as exc:
                if exc is door_call.body_failure:
                    raise _body_failure_error(name, exc) from exc
                if isinstance(exc, _SEAM_REFUSALS):
                    raise ClientToolError(name, str(exc)) from exc
                raise
            return result if door_call.parked(result) else door_call.handed

        return call

    def _client_body(self, tool_obj: Tool) -> _ClientBody:
        """The run of ``tool_obj``: its argument validation, its body, its value and what the handle hands.

        A ``FunctionTool`` runs as :func:`_function_client_body` says, a ``TransformedTool`` as
        :func:`_transformed_client_body` says. Anything else raises loudly.
        """
        fastmcp = self._app.fastmcp
        if isinstance(tool_obj, TransformedTool):
            return _transformed_client_body(fastmcp, tool_obj)
        if not isinstance(tool_obj, FunctionTool):
            raise TypeError(
                f"cannot bind {type(tool_obj).__name__} {tool_obj.name!r} as a client tool: "
                "expected a FunctionTool or TransformedTool"
            )
        return _function_client_body(fastmcp, tool_obj)


def _transformed_client_body(fastmcp: FastMCP, tool: TransformedTool) -> _ClientBody:
    """The run of the transformed ``tool``: through :func:`run_transformed_tool_with_result`.

    Its own transform is the one validator of its arguments; the handle hands what
    :func:`handed_transformed_result` makes of the run.
    """

    async def keep(supplied: dict[str, Any]) -> dict[str, Any]:
        return supplied

    async def run_transformed(kwargs: dict[str, Any]) -> TransformedRun:
        return await run_transformed_tool_with_result(fastmcp, tool, kwargs)

    def transformed_value(made: TransformedRun) -> Any:
        return made.value

    def hand_transformed(made: TransformedRun) -> Any:
        return handed_transformed_result(tool.name, made)

    return _ClientBody(prepare=keep, body=run_transformed, value=transformed_value, hand=hand_transformed)


def _function_client_body(fastmcp: FastMCP, tool: FunctionTool) -> _ClientBody:
    """The run of the function ``tool``: its ``fn`` with the fastmcp-injected Context/``Depends`` params stripped.

    The arguments validate against the real user parameters and the injected ones resolve at call
    time; the body runs under ``bridge_context`` so an injected ``ctx.elicit()`` /
    ``ctx.sample()`` resolves through the platform bridges. The run's value is the body's return;
    the handle hands what :func:`handed_function_result` makes of it.
    """
    target = without_injected_parameters(tool.fn)
    tool_name = tool.name

    async def validate(supplied: dict[str, Any]) -> dict[str, Any]:
        return _validated_arguments(tool_name, target, supplied)

    async def run_function(kwargs: dict[str, Any]) -> Any:
        with bridge_context(fastmcp):
            return await _invoke_tool_body(target, kwargs)

    def function_value(made: Any) -> Any:
        return made

    def hand_function(made: Any) -> Any:
        return handed_function_result(tool, made)

    return _ClientBody(prepare=validate, body=run_function, value=function_value, hand=hand_function)
