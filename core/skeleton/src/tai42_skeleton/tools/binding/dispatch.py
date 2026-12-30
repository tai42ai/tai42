"""The one ``run_tool`` seam every tool call goes through — dispatch gate, dispatch scope, retry, and the call."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any

from fastmcp.tools.base import Tool
from tai42_contract.errors import FailedCallResultError
from tai42_contract.interactions import ParkSignal
from tai42_contract.tools import FailureState, RetryLevel, UndeclaredPauseError, note_failure_state
from tai42_kit.utils.unset import without_unset

from tai42_skeleton.tools.binding.call_connection import call_connection_of
from tai42_skeleton.tools.binding.door_call import DoorCall, FailureNotingCall, InProcessCall
from tai42_skeleton.tools.binding.in_process_run import offloading_plain_functions
from tai42_skeleton.tools.binding.resolution import _ResolutionMixin
from tai42_skeleton.tools.dispatch_gate import enforce_dispatch_gate
from tai42_skeleton.tools.dispatch_scope import DispatchScope, dispatch_scope
from tai42_skeleton.tools.nested_call import recording_a_nested_call
from tai42_skeleton.tools.retry import dispatch_with_retry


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
        raise_failed_result: bool = False,
        retry: RetryLevel = RetryLevel.NEVER_REACHED,
    ) -> Any:
        """Validate ``arguments`` against ``key``'s signature and invoke it.

        The one seam every tool call goes through, whichever door makes it, in this order: the
        dispatch gate (a caller door's call with no caller logged in, the preset's use, the tier
        fence); the dispatch scope
        (:func:`dispatch_scope`: the door admission and the runs-index row of an outermost
        dispatch, attribution, the turn budget); the bound execution identity's authorization on
        the arguments about to be fired (a preset called by name is authorized in its body, on the
        arguments it makes); the attempts of the invocation at
        ``retry`` (:func:`~tai42_skeleton.tools.retry.dispatch_with_retry`), each with the acting principal's
        connection of the connector the tool's item or MCP server uses, resolved for the attempt and bound to it
        (a preset that chooses the connection itself has it resolved in its body); the
        recording of the result, each attempt and the connection on the run's row. A
        nested call is recorded whole, a refusal of the gate among it, as one entry of its run's row
        (:func:`recording_a_nested_call`).

        Returns the run's value, whichever door calls. ``door_call`` is the door's own form of the call
        (:class:`~tai42_skeleton.tools.binding.door_call.DoorCall`) — the MCP ``tools/call`` edge's,
        the client-tool handle's; without one the call is the in-process one, which adds nothing to the
        value. With ``offload_sync`` set AND the resolved tool function being a plain
        (non-coroutine) callable, the in-process sync call runs on a worker thread via
        ``asyncio.to_thread`` instead of inline on the event loop — a blocking sync tool then
        cannot starve the loop. ``asyncio.to_thread`` copies the current contextvars into the
        thread, so ``without_injected_parameters``' ctx/``Depends`` resolution still sees the
        active context. A plain function a branch over a preset runs follows ``offload_sync`` too,
        whichever door calls the branch.

        ``continues_chain`` and ``extras`` are in-process seam keywords ONLY (no request model, MCP
        argument, or tool argument sets them), forwarded to :func:`dispatch_scope`:
        ``continues_chain`` SETS the call chain rather than pushing ``key`` (a continuation runner
        restores a parked run's chain); ``extras`` is set on the ``tool_call_frame`` this dispatch
        opens, ambient and read-only for that frame.

        ``raise_failed_result`` raises the failure a failed call's result stands for
        (:class:`~tai42_contract.errors.FailedCallResultError`) once the call has settled, its row recorded.
        A door that gives its own ``door_call`` reads the failure there instead.

        ``retry`` says after which failures the invocation is made once more; no outer call's choice is inherited.
        """
        # A synthesized signature (a mounted MCP tool's, a branch runner's) defaults its
        # optionals to ``UNSET``, and a re-dispatch through it by name (e.g. a chain
        # TRANSFORMER) carries that marker for every optional the caller omitted. Dropped
        # first so only supplied arguments reach the authorization, the tool and its own defaults.
        arguments = without_unset(arguments)

        noting = FailureNotingCall(key, self._app.fastmcp) if door_call is None and raise_failed_result else None

        async def dispatch() -> Any:
            result = await self._dispatch(
                key,
                arguments,
                offload_sync=offload_sync,
                continues_chain=continues_chain,
                extras=extras,
                door_call=door_call or noting or InProcessCall(key, self._app.fastmcp),
                retry=retry,
            )
            if noting is not None and noting.failure is not None:
                raise FailedCallResultError(key, noting.failure.text, noting.failure.kind)
            return result

        return await recording_a_nested_call(key, lambda: self.recorded_arguments(key, arguments), dispatch)

    async def _dispatch(
        self,
        key: str,
        arguments: dict[str, Any],
        *,
        offload_sync: bool,
        continues_chain: Sequence[str] | None,
        extras: Mapping[str, Any] | None,
        door_call: DoorCall,
        retry: RetryLevel,
    ) -> Any:
        """Gate, scope, authorize and run one dispatch of ``key`` on ``arguments`` (:meth:`run_tool`)."""
        # Imported here: ``authz`` reaches back into this package.
        from tai42_skeleton.authz.execution import authorize_bound_dispatch

        # The dispatch gate is enforced before the scope and the invoked-tool deposit, so a
        # refused run has no visible effect — no run opens, no row; a detached fire resolves its
        # bound execution identity inside the scope, so its refusal is a recorded failed run.
        admitted = await enforce_dispatch_gate(self._app, key)
        async with dispatch_scope(
            self._app,
            key,
            arguments,
            run_kind=self.run_kind,
            declared_turn_timeout=self.declared_turn_timeout,
            continues_chain=continues_chain,
            extras=extras,
        ) as scope:
            # Execution-identity seam: decided at INVOCATION, before the tool is resolved, on the
            # arguments at hand; a preset's by name in its body, on those it makes. With no identity
            # bound it is a contextvar read and the path below is untouched.
            await authorize_bound_dispatch(key, arguments)
            tool = await self.resolve_door_target(key)

            async def connection() -> AbstractContextManager[None]:
                return await call_connection_of(
                    self._require_manifest(), self._app._mounted_servers, tool, arguments, admitted=admitted
                )

            with offloading_plain_functions(offload_sync):
                return await self._run_door_call(key, tool, arguments, door_call, scope, retry, connection)

    async def _run_door_call(
        self,
        key: str,
        resolved: Tool | None,
        arguments: dict[str, Any],
        door_call: DoorCall,
        scope: DispatchScope,
        retry: RetryLevel,
        connection: Callable[[], Awaitable[AbstractContextManager[None]]],
    ) -> Any:
        """Run the door's call at ``retry``, make the run's value and settle it on ``scope``.

        A second attempt makes the invocation again inside the one row and attribution stamp, on the one
        target the door decided. Each attempt resolves its ``connection`` anew, so the second one reads a credential
        renewed since the first; a refusal of it is that attempt's failure, the tool never reached. The value is made
        of the body's return once the attempts are over, so what it is refused for fails no attempt; the raise unwinds
        the scope before anything is observed, so no state binding update applies and the row records the failure.
        """
        tool = await door_call.target(resolved)

        async def attempt() -> Any:
            try:
                bound = await connection()
            except Exception:
                # Whatever it raised, the tool's body has not begun.
                note_failure_state(FailureState.NEVER_REACHED)
                raise
            with bound:
                return await door_call.invoke(tool, arguments)

        returned = await dispatch_with_retry(key, retry, attempt, on_attempt=scope.note_attempt)
        await self._refuse_an_undeclared_park(key, parked=isinstance(returned, ParkSignal))
        value = await door_call.answer(tool, returned)
        await door_call.settle(scope, tool, returned, value)
        return value

    async def _refuse_an_undeclared_park(self, key: str, *, parked: bool) -> None:
        """Refuse a park signal from ``key`` when it does not declare it can pause.

        Raised inside the scope, so the row records ``error`` and no binding update applies —
        never a park a caller would resume into a second run.
        """
        if parked and not await self.pauses(key):
            raise UndeclaredPauseError(key)
