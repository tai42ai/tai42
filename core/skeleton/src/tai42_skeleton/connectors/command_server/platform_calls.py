"""The calls a command server makes of the platform's tools over the stream of the call it answers.

A server in its owner's session may send ``tai42/tools/call`` while it answers a ``tools/call``, naming that
call by the id its ``_meta`` carried. The named tool runs as the key the owner set on the server's record, as
a run of its own under the door ``code`` that inherits nothing of the carrying call's run, and ends with the
carrying call at the latest. A wait for a person in it is the carrying call's wait too.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final, Literal

import anyio
import mcp.types
from mcp import ClientSession
from mcp.shared.session import RequestResponder
from pydantic import RootModel, model_serializer
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.errors import FailedCallResultError
from tai42_contract.monitoring import TokenUsage
from tai42_contract.secrets import unwrap_secrets
from tai42_contract.states import StateContext
from tai42_contract.tools import (
    PersonWait,
    carried_person_wait,
    collect_nested_dispatch_usage,
    get_run_delivery_id,
    tool_call_frame,
)
from tai42_kit.utils.error_text import error_text, failure_text
from tai42_kit.utils.uncancellable_wait import finish_through_cancellation

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.connectors.command_server.asking import OwnerAsking
from tai42_skeleton.runs.connections_used import noting_call_connection
from tai42_skeleton.runs.nested_calls import nested_call_entry, recorded_digest, recorded_error, recorded_result
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.binding.door_call import FailureNotingCall

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from fastmcp.tools.base import Tool

logger = logging.getLogger(__name__)

#: The door every call a command server makes of a platform tool enters through.
CODE_DOOR: Final = DoorDeclaration(
    name="code",
    identity="record",
    thread="one-shot",
    may_start=("tool-run", "model-call"),
    studio_page=None,
    owner=__name__,
)


class PlatformCallParams(mcp.types.RequestParams):
    """The tool a server calls, its arguments, and the id of the call it answers meanwhile."""

    name: str
    arguments: dict[str, Any]
    call: str


class PlatformCallRequest(mcp.types.Request[PlatformCallParams, Literal["tai42/tools/call"]]):
    """A server's call of a platform tool."""

    method: Literal["tai42/tools/call"] = "tai42/tools/call"
    params: PlatformCallParams


class PlatformCallResult(mcp.types.Result):
    """What the called tool returned."""

    value: Any

    @model_serializer
    def _with_its_value(self) -> dict[str, Any]:
        # The session leaves out a field that is ``None``, and a tool may return none.
        return {"value": self.value}


class _ServerRequest(RootModel[mcp.types.ServerRequestType | PlatformCallRequest]):
    """A request of a command server: a standard one, or a call of a platform tool."""


class CallNotInFlightError(Exception):
    """A server's call names no call in flight on its stream, or one that ended before it."""

    def __init__(self, call_id: str) -> None:
        """Name the call ``call_id``."""
        super().__init__(f"call {call_id} is not in flight")


class CallPausedError(Exception):
    """The tool a server called paused, and nothing resumes it."""

    def __init__(self, name: str) -> None:
        """Name the tool ``name``."""
        super().__init__(f"{name} paused: a code tool's call is not resumed")


# What the running server's call used so far, the calls made under it included.
_usage: ContextVar[list[TokenUsage] | None] = ContextVar("tai42_platform_call_usage", default=None)


def enclosing_usage() -> list[TokenUsage] | None:
    """The usage of the server's call this code runs inside; ``None`` outside one."""
    return _usage.get()


class _PlatformToolCall(FailureNotingCall):
    """The in-process call of the tool a server called, what it uses added to ``usage`` beside its run's row."""

    def __init__(self, name: str, fastmcp: FastMCP, usage: list[TokenUsage]) -> None:
        super().__init__(name, fastmcp)
        self._usage = usage

    async def invoke(self, tool: Tool, arguments: dict[str, Any]) -> Any:
        """Run ``tool``'s body once."""
        with self._collecting():
            return await super().invoke(tool, arguments)

    async def answer(self, tool: Tool, returned: Any) -> Any:
        """The run's value of ``returned``."""
        with self._collecting():
            return await super().answer(tool, returned)

    @contextmanager
    def _collecting(self) -> Iterator[None]:
        with collect_nested_dispatch_usage() as used:
            try:
                yield
            finally:
                self._usage.extend(used)


class CarryingCall:
    """A call of an owner's server, and the platform calls the server makes under it."""

    def __init__(
        self,
        call_id: str,
        asking: OwnerAsking,
        *,
        principal: str | None,
        entries: list[dict[str, Any]] | None,
        usage: list[TokenUsage] | None,
        person_wait: PersonWait | None,
    ) -> None:
        """Describe the call ``call_id`` of the server of ``asking``.

        ``principal`` is whom the calling run acts as, ``entries`` that run's nested calls, ``None`` where no
        row records them, ``usage`` that of the platform call it runs inside, ``None`` outside one, and
        ``person_wait`` the mark of the attempt that makes the call, ``None`` outside one.
        """
        self.call_id = call_id
        self._asking = asking
        self._principal = principal
        self._entries = entries
        self._enclosing_usage = usage
        self._person_wait = person_wait
        self._running: set[asyncio.Task[Any]] = set()

    async def run(self, name: str, arguments: dict[str, Any]) -> Any:
        """The result of the platform's tool ``name`` on ``arguments``, run as the owner's key.

        Raises :class:`CallNotInFlightError` where the carrying call ended first.
        """
        task = spawn_root_task(self._run(name, arguments), name=f"code-call-{self.call_id}")
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError:
            self._cancel(task)
            raise
        if task.cancelled():
            raise CallNotInFlightError(self.call_id)
        return task.result()

    async def end(self) -> None:
        """Cancel every platform call still running and wait for each to end, through a cancellation."""
        running = list(self._running)
        if not running:
            return
        for task in running:
            self._cancel(task)
        await finish_through_cancellation(asyncio.wait(running), what=f"the end of the calls under {self.call_id}")

    def _cancel(self, task: asyncio.Task[Any]) -> None:
        task.cancel(str(CallNotInFlightError(self.call_id)))

    async def _run(self, name: str, arguments: dict[str, Any]) -> Any:
        """Run ``name`` and add its entry to the calling run's nested calls, however it ends.

        The entry's digest is of the arguments as recorded; the dispatch takes them as given.
        """
        # Imported here: the access-control store runs through the app, whose doors import this module.
        from tai42_skeleton.access_control.management import shown_principal_name
        from tai42_skeleton.app.instance import build_app
        from tai42_skeleton.runs.chokepoint import summed_usage

        owner = self._asking.server.owner
        ran_as = None if owner == self._principal else await shown_principal_name(owner)
        digest: str | None = None
        usage: list[TokenUsage] = []
        _usage.set(usage)
        outcome: dict[str, Any] = {}
        with noting_call_connection() as used:
            try:
                digest = recorded_digest(name, await build_app()._tool_binding.recorded_arguments(name, arguments))
                with carried_person_wait(self._person_wait):
                    value = await self._dispatch(name, arguments, usage)
                outcome = recorded_result(name, value)
                return unwrap_secrets(value)
            except BaseException as exc:
                outcome = recorded_error(exc)
                raise
            finally:
                if self._enclosing_usage is not None:
                    self._enclosing_usage.extend(usage)
                if self._entries is not None:
                    self._entries.append(
                        nested_call_entry(
                            call_id=None,
                            name=failure_text(name),
                            arguments_digest=digest,
                            outcome=outcome,
                            attempts=[],
                            cost_usd=summed_usage(usage).cost_usd,
                            connection=used.record,
                            principal=ran_as,
                        )
                    )

    async def _dispatch(self, name: str, arguments: dict[str, Any], usage: list[TokenUsage]) -> Any:
        """Dispatch ``name`` as the outermost run of the door ``code``; one that pauses is taken down whole."""
        # Imported here: each runs through the app, whose doors import this module.
        from tai42_skeleton.authz.execution import bind_execution_identity
        from tai42_skeleton.interactions.kill import kill_run_if_pending

        asking = self._asking
        async with bind_execution_identity(
            asking.runs_as,
            bound_fingerprint=asking.runs_as_fingerprint,
            door=CODE_DOOR.name,
            owner=asking.server.owner,
        ):
            with state_context(StateContext(door=CODE_DOOR.name, candidates=None, thread=None)), tool_call_frame():
                run_delivery_id = get_run_delivery_id()
                assert run_delivery_id is not None  # noqa: S101 the frame opened above binds it
                try:
                    return await _run_to_its_end(name, arguments, usage)
                except (asyncio.CancelledError, CallPausedError) as ended:
                    await finish_through_cancellation(
                        kill_run_if_pending(run_delivery_id, reason=error_text(ended)),
                        what=f"taking down the run of {name}",
                    )
                    raise


async def _run_to_its_end(name: str, arguments: dict[str, Any], usage: list[TokenUsage]) -> Any:
    """The result of ``name`` on ``arguments``, run once here; a pause and a failed call's result are raised."""
    # Imported here: the app's doors import this module.
    from tai42_skeleton.app.instance import build_app

    app = build_app()
    call = _PlatformToolCall(name, app.fastmcp, usage)
    returned = await app._tool_binding.run_tool(name, arguments, offload_sync=True, door_call=call)
    outcome = await tai42_app.interactions.normalise_started(returned)
    if outcome.kind in ("asks", "parked"):
        raise CallPausedError(name)
    if call.failure is not None:
        raise FailedCallResultError(name, call.failure.text, call.failure.kind)
    return outcome.result


class CommandServerSession(ClientSession):
    """The client session over a command server's stream, answering the server's calls of the platform's tools.

    Each is run off the receive loop, which goes on reading the stream meanwhile.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Construct the library's session, taking a server's call of a platform tool beside the standard requests."""
        super().__init__(*args, **kwargs)
        self._receive_request_type = _ServerRequest
        self._carrying: dict[str, CarryingCall] = {}

    @asynccontextmanager
    async def in_flight(self, call: CarryingCall) -> AsyncIterator[None]:
        """Take the server's calls under ``call`` for the block; those still running at its exit are ended first."""
        self._carrying[call.call_id] = call
        try:
            yield
        finally:
            del self._carrying[call.call_id]
            await call.end()

    async def _received_request(self, responder: RequestResponder[Any, Any]) -> None:
        request = responder.request.root
        if isinstance(request, PlatformCallRequest):
            self._task_group.start_soon(self._answer, responder, request.params)
        else:
            await super()._received_request(responder)

    async def _called(self, params: PlatformCallParams) -> Any:
        """The result of the tool ``params`` calls, under the call in flight they name."""
        carrying = self._carrying.get(params.call)
        if carrying is None:
            raise CallNotInFlightError(params.call)
        return await carrying.run(params.name, params.arguments)

    async def _answer(self, responder: RequestResponder[Any, Any], params: PlatformCallParams) -> None:
        """Answer one call of a platform tool with its result, or with the text of what refused or failed it."""
        answer: PlatformCallResult | mcp.types.ErrorData
        with responder:
            try:
                answer = PlatformCallResult(value=await self._called(params))
            except Exception as exc:
                answer = mcp.types.ErrorData(code=mcp.types.INTERNAL_ERROR, message=error_text(exc))
            try:
                await responder.respond(answer)
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                logger.info("the server that called %r ended before its answer", params.name)


__all__ = ["CODE_DOOR", "CarryingCall", "CommandServerSession", "enclosing_usage"]
