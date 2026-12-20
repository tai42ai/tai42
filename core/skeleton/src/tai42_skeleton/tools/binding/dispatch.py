"""The one ``run_tool`` seam every tool call goes through — dispatch gate, dispatch scope, retry, and the call."""

import inspect
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any

from fastmcp.server.dependencies import without_injected_parameters
from fastmcp.tools.base import Tool
from fastmcp.tools.function_tool import FunctionTool
from fastmcp.tools.tool_transform import TransformedTool
from fastmcp.utilities.types import get_cached_typeadapter
from pydantic import ValidationError
from tai42_contract.connectors.call import bound_call_connection
from tai42_contract.interactions import ParkSignal
from tai42_contract.tools import UndeclaredPauseError
from tai42_kit.utils.unset import without_unset

from tai42_skeleton.runs.connections_used import note_connection_used
from tai42_skeleton.tools.binding.argument_refusal import arguments_refused
from tai42_skeleton.tools.binding.arguments import _validation_wrapper
from tai42_skeleton.tools.binding.call_connection import resolve_call_connection, tool_body
from tai42_skeleton.tools.binding.door_call import DoorCall
from tai42_skeleton.tools.binding.resolution import _ResolutionMixin
from tai42_skeleton.tools.binding.transformed_run import TransformedRun, run_transformed_tool_with_result
from tai42_skeleton.tools.context_bridge import bridge_context
from tai42_skeleton.tools.dispatch_gate import enforce_dispatch_gate
from tai42_skeleton.tools.dispatch_scope import DispatchScope, dispatch_scope
from tai42_skeleton.tools.nested_call import recording_a_nested_call
from tai42_skeleton.tools.retry import dispatch_with_retry
from tai42_skeleton.tools.run_value import naming_unencodable_leaf, refuse_unencodable, tool_return_value


class _DispatchMixin(_ResolutionMixin):
    """Runs a tool through the one execution seam every door's call goes through.

    Gate, scope, identity authorization, resolution, retry, and result serialization.
    """

    async def run_tool(
        self,
        key: str,
        arguments: dict[str, Any],
        *,
        offload_sync: bool = False,
        continues_chain: Sequence[str] | None = None,
        extras: Mapping[str, Any] | None = None,
        door_call: DoorCall | None = None,
    ) -> Any:
        """Validate ``arguments`` against ``key``'s signature and invoke it.

        The one seam every tool call goes through, whichever door makes it, in this order: the
        dispatch gate (a caller door's call with no caller logged in, the preset's use, the tier
        fence); the dispatch scope
        (:func:`dispatch_scope`: the door admission and the runs-index row of an outermost
        dispatch, attribution, the turn budget); the bound execution identity's authorization on
        the arguments about to be fired; the resolution of the acting principal's connection of the
        connector the tool's item ships or uses, bound to the call; the retry policy around the
        invocation; the recording of the result, each attempt and the connection on the run's row. A
        nested call is recorded whole, a refusal of the gate among it, as one entry of its run's row
        (:func:`recording_a_nested_call`).

        ``door_call`` is the door's own form of the invocation and of its result
        (:class:`~tai42_skeleton.tools.binding.door_call.DoorCall`) — the MCP ``tools/call`` edge's,
        the client-tool handle's; without one the in-process body runs here and its raw result is
        returned. With ``offload_sync`` set AND the resolved tool function being a plain
        (non-coroutine) callable, the in-process sync call runs on a worker thread via
        ``asyncio.to_thread`` instead of inline on the event loop — a blocking sync tool then
        cannot starve the loop. ``asyncio.to_thread`` copies the current contextvars into the
        thread, so ``without_injected_parameters``' ctx/``Depends`` resolution still sees the
        active context.

        ``continues_chain`` and ``extras`` are in-process seam keywords ONLY (no request model, MCP
        argument, or tool argument sets them), forwarded to :func:`dispatch_scope`:
        ``continues_chain`` SETS the call chain rather than pushing ``key`` (a continuation runner
        restores a parked run's chain); ``extras`` is set on the ``tool_call_frame`` this dispatch
        opens, ambient and read-only for that frame.
        """
        # A synthesized signature (a mounted MCP tool's, a branch runner's) defaults its
        # optionals to ``UNSET``, and a re-dispatch through it by name (e.g. a chain
        # TRANSFORMER) carries that marker for every optional the caller omitted. Dropped
        # first so only supplied arguments reach the authorization, the tool and its own defaults.
        arguments = without_unset(arguments)

        async def dispatch() -> Any:
            return await self._dispatch(
                key,
                arguments,
                offload_sync=offload_sync,
                continues_chain=continues_chain,
                extras=extras,
                door_call=door_call,
            )

        return await recording_a_nested_call(key, arguments, dispatch, reduced=door_call is None)

    async def _dispatch(
        self,
        key: str,
        arguments: dict[str, Any],
        *,
        offload_sync: bool,
        continues_chain: Sequence[str] | None,
        extras: Mapping[str, Any] | None,
        door_call: DoorCall | None,
    ) -> Any:
        """Gate, scope, authorize and run one dispatch of ``key`` on ``arguments`` (:meth:`run_tool`)."""
        # The dispatch gate is enforced before the scope and the invoked-tool deposit, so a
        # refused run has no visible effect — no run opens, no row; a detached fire resolves its
        # bound execution identity inside the scope, so its refusal is a recorded failed run.
        await enforce_dispatch_gate(self._app, key)
        async with dispatch_scope(
            self._app,
            key,
            arguments,
            run_kind=self.run_kind,
            continues_chain=continues_chain,
            extras=extras,
        ) as scope:
            # Execution-identity seam: decided at INVOCATION, before the tool is resolved, on
            # the exact arguments this call fires. With no identity bound it is a contextvar
            # read and the path below is untouched.
            execution_identity = self._bound_execution_identity()
            if execution_identity is not None:
                await self._authorize_execution_dispatch(execution_identity, key, arguments)
            if door_call is not None:
                door_tool = await self.resolve_door_target(key)
                with await self._call_connection(door_tool, arguments):
                    return await self._run_door_call(key, door_tool, arguments, door_call, scope)
            mcp_tool = await self._resolve_run_target(key)
            with await self._call_connection(mcp_tool, arguments):
                return await self._run_in_process(key, mcp_tool, arguments, offload_sync=offload_sync, scope=scope)

    async def _call_connection(self, tool: Tool | None, arguments: dict[str, Any]) -> AbstractContextManager[None]:
        """Resolve the acting principal's connection of the connector ``tool``'s item names, noted on the run's row.

        Resolved after the gate, on every door; the returned context binds it for the call alone, and binds
        none where the item names no connector, so a nested call never reads its caller's connection.
        """
        fn = None if tool is None else tool_body(tool)
        connection = None if fn is None else await resolve_call_connection(self._require_manifest(), fn, arguments)
        if connection is not None:
            note_connection_used(connection)
        return bound_call_connection(connection)

    async def _run_door_call(
        self, key: str, tool: Tool | None, arguments: dict[str, Any], door_call: DoorCall, scope: DispatchScope
    ) -> Any:
        """Run the door's own form of the call under the tool's retry policy, and settle its result on ``scope``."""
        policy = None if tool is None else self._retry_policy_for(key, tool)
        result = await dispatch_with_retry(
            key, policy, lambda: door_call.invoke(arguments), on_attempt=scope.note_attempt
        )
        await self._refuse_an_undeclared_park(key, parked=door_call.parked(result))
        await door_call.settle(scope, result)
        return result

    async def _run_in_process(
        self, key: str, mcp_tool: Tool, arguments: dict[str, Any], *, offload_sync: bool, scope: DispatchScope
    ) -> Any:
        """Run the tool's in-process body and observe its result on ``scope``.

        The run's value is reduced and refused when no JSON encoder can render it (a lone UTF-16
        surrogate, a leaf the reduction cannot render) inside :meth:`_dispatch_tool`, so the
        innermost tool that produced the bad leaf is named (a nested dispatch raises before its
        parent re-walks). A leaf a transformed tool's own reduction cannot render is named here.
        The raise unwinds the scope before ``observe``, so no state binding update applies and the
        row records the failure.
        """
        with naming_unencodable_leaf(key):
            result = await self._dispatch_tool(key, mcp_tool, arguments, offload_sync=offload_sync, scope=scope)
        await self._refuse_an_undeclared_park(key, parked=isinstance(result, ParkSignal))
        scope.observe(result)
        return result

    async def _refuse_an_undeclared_park(self, key: str, *, parked: bool) -> None:
        """Refuse a park signal from ``key`` when it does not declare it can pause.

        Raised inside the scope, so the row records ``error`` and no binding update applies —
        never a park a caller would resume into a second run.
        """
        if parked and not await self.pauses(key):
            raise UndeclaredPauseError(key)

    async def _dispatch_tool(
        self, key: str, mcp_tool: Tool, arguments: dict[str, Any], *, offload_sync: bool, scope: DispatchScope
    ) -> Any:
        """Invoke ``key``'s resolved tool's in-process body, each attempt recorded on ``scope``.

        Arguments already stripped of the ``UNSET`` marker and authorized, and the call's connection
        bound (:meth:`run_tool`).

        A tool that DECLARED a retry policy has its invocation re-fired through
        :func:`dispatch_with_retry` — inside the runs-index record and attribution
        stamp (one row, one logical dispatch, whatever the attempt count) and after
        the resolution in :meth:`run_tool`, which runs ONCE per dispatch: every attempt
        re-fires the same resolved target.

        Returns the run's value, made of the answer once the attempts are over, so its refusal fails no
        attempt: a callable's return, and a transformed tool's value its run left unreduced, reduced
        and checked by :func:`tool_return_value`; a value its run reduced, checked by
        :func:`refuse_unencodable`.
        """
        retry_policy = self._retry_policy_for(key, mcp_tool)
        if isinstance(mcp_tool, TransformedTool):
            # A prebuilt transformed tool (e.g. a preset) has no plain callable to
            # validate against: its typed contract lives on the object, so it runs
            # through its own schema-validating ``run``.
            fastmcp = self._app.fastmcp

            async def run_transformed_attempt() -> TransformedRun:
                return await run_transformed_tool_with_result(fastmcp, mcp_tool, arguments)

            run = await dispatch_with_retry(key, retry_policy, run_transformed_attempt, on_attempt=scope.note_attempt)
            if not run.reduced:
                return tool_return_value(key, run.value)
            refuse_unencodable(key, run.value)
            return run.value
        if not isinstance(mcp_tool, FunctionTool):
            raise RuntimeError(f"Tool {key!r} has no callable body and cannot be run directly.")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour

        # ``without_injected_parameters`` strips the fastmcp Context / ``Depends``
        # params from the signature AND, when called, resolves and injects them
        # before invoking ``fn``. Validation runs against that stripped signature,
        # and invocation goes through this same wrapper — calling the raw ``fn``
        # would bypass injection (a ctx tool raises TypeError; a Depends tool
        # receives the unresolved sentinel object).
        resolved_fn = without_injected_parameters(mcp_tool.fn)
        # A coroutine tool runs on the loop and is never offloaded: its author keeps CPU
        # work off the loop through ``tai42_app.compute``. Only a sync callable is
        # offloaded, and only when the caller opted in. ``iscoroutinefunction`` tracks the
        # wrapped async-ness through ``without_injected_parameters``.
        offload = offload_sync and not inspect.iscoroutinefunction(resolved_fn)

        # A stable per-(resolved_fn, offload) wrapper: fastmcp caches
        # ``resolved_fn``, so this reuses one makefun wrapper across calls and
        # ``get_cached_typeadapter`` below hits its process-global LRU instead of
        # thrashing it with a per-call throwaway.
        safe_wrapper = _validation_wrapper(resolved_fn, offload)

        async def run_validated_adapter(args):
            type_adapter = get_cached_typeadapter(safe_wrapper)
            # The wrapper is async, so the validation alone runs here and the body under the await below.
            try:
                result = type_adapter.validate_python(args)
            except ValidationError as exc:
                raise arguments_refused(key, inspect.signature(safe_wrapper), args, exc) from exc
            if inspect.isawaitable(result):
                return await result
            return result

        async def run_function_attempt() -> Any:
            # In-process Context bridge: this invocation has no connected client, so
            # an injected ``ctx.elicit()`` routes to the interactions ``ask``
            # waiter and ``ctx.sample()`` falls back to the platform LLM. The bridge
            # no-ops when a live request context is already active, so a capable
            # client still resolves in-client. ``asyncio.to_thread`` copies
            # contextvars into the offload thread, so the pushed context reaches the
            # sync path too.
            with bridge_context(self._app.fastmcp):
                return await run_validated_adapter(arguments)

        return tool_return_value(
            key, await dispatch_with_retry(key, retry_policy, run_function_attempt, on_attempt=scope.note_attempt)
        )
