"""In-process FastMCP Context bridge for the ``run_tool`` path.

An in-process caller (agent, webhook-triggered run, scheduled backend) invokes a
tool with no connected MCP client, so what a tool's injected Context asks of its
client session would dead-end. :class:`PlatformBridgeContext` routes it through the
platform's own machinery — elicit through the interactions ``ask`` channel, sample
through the platform LLM, a log line to the server's log, session state to the run —
while inheriting every other Context capability unchanged.

:func:`bridge_context` pushes this context for each in-process invocation unless a
live request context is active: that one (a real client, possibly
elicitation/sampling capable) wins, so a capable client still resolves in-client. Its
:class:`LiveClientContext` does what the request's own does, and marks the attempt whose
elicitation the client's person is asked.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, override
from uuid import uuid4

from fastmcp.server.context import Context, set_context
from fastmcp.server.dependencies import get_context
from fastmcp.server.sampling import SamplingResult
from fastmcp.server.sampling.run import prepare_messages
from mcp.types import ClientCapabilities, ElicitationCapability, SamplingMessage, TextContent
from tai42_contract.tools import note_person_waited

from tai42_skeleton.interactions.elicit_bridge import resolve_elicit
from tai42_skeleton.tools.sampling_bridge import platform_sample
from tai42_skeleton.tools.sampling_settings import sampling_settings

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from fastmcp import FastMCP
    from mcp.types import LoggingLevel


logger = logging.getLogger(__name__)

_LOG_LEVELS: dict[LoggingLevel, int] = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "notice": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
    "alert": logging.CRITICAL,
    "emergency": logging.CRITICAL,
}


class PlatformBridgeContext(Context):
    """A FastMCP Context for the in-process caller path, where no client session exists.

    ``elicit`` routes to ``ask``, ``sample`` falls back to the platform LLM, a log line goes to the server's log.
    Session state lives as long as the outermost in-process call, whose nested calls share it and its session id.
    Every other Context capability is inherited unchanged.

    A fresh context is pushed per in-process invocation (one per ``bridge_context``
    push), so ``_sample_calls`` is naturally invocation-scoped: it bounds how many
    ``ctx.sample()`` calls one tool invocation may make through the bridge.
    """

    def __init__(self, fastmcp: FastMCP, *, caller: PlatformBridgeContext | None = None) -> None:
        """Open an invocation's context, in the session of the in-process ``caller`` it is nested in, else its own."""
        super().__init__(fastmcp)
        self._sample_calls = 0
        self._own_session_id = str(uuid4())
        if caller is not None:
            self._own_session_id = caller._own_session_id
            self._request_state = caller._request_state

    @property
    def session_id(self) -> str:
        """The id of the in-process session: one per outermost call."""
        return self._own_session_id

    async def log(
        self,
        message: str,
        level: LoggingLevel | None = None,
        logger_name: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """Write the tool's log line to the server's log, at the level the tool named."""
        source = f" ({logger_name})" if logger_name else ""
        details = f" {dict(extra)}" if extra else ""
        logger.log(_LOG_LEVELS[level or "info"], "tool log%s: %s%s", source, message, details)

    async def set_state(self, key: str, value: Any, *, serializable: bool = True) -> None:
        """Keep ``value`` for the rest of the session, in memory: no later run can reach the session."""
        del serializable
        await super().set_state(key, value, serializable=False)

    async def elicit(
        self,
        message: str,
        response_type: Any = None,
        *,
        response_title: str | None = None,
        response_description: str | None = None,
    ) -> Any:
        """Route an elicitation through the platform's ``ask`` channel.

        The accepted result's ``meta`` (``_meta`` on the wire) carries the message the answering
        reply quoted under :data:`~tai42_contract.interactions.ELICIT_META_REPLY_TO`, or ``None``;
        the elicitation is answered in the inbox and not on a channel, so it reads ``None``.
        """
        return await resolve_elicit(
            message,
            response_type,
            response_title=response_title,
            response_description=response_description,
        )

    @override
    async def sample(
        self,
        messages: str | Sequence[str | SamplingMessage],
        *,
        system_prompt: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        model_preferences: Any = None,
        tools: Any = None,
        result_type: Any = None,
        mask_error_details: bool | None = None,
        tool_concurrency: int | None = None,
    ) -> SamplingResult[Any]:
        """Sample the platform LLM, bounded by the per-invocation ``ctx.sample()`` call budget.

        The result's history is the messages sent and the answer.
        """
        self._sample_calls += 1
        budget = sampling_settings().max_calls_per_invocation
        if self._sample_calls > budget:
            raise RuntimeError(
                f"ctx.sample() call budget exhausted: {self._sample_calls} calls in one tool "
                f"invocation (TAI_SAMPLING_MAX_CALLS_PER_INVOCATION={budget})"
            )
        sent = prepare_messages(messages)
        text = await platform_sample(
            sent,
            system_prompt=system_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            result_type=result_type,
        )
        answer = SamplingMessage(role="assistant", content=TextContent(type="text", text=text))
        return SamplingResult(text=text, result=text, history=[*sent, answer])


class LiveClientContext(Context):
    """The live request's Context, whose elicitation marks the attempt as one that waited for a person.

    It stands in the request's own session and shares its state.
    """

    def __init__(self, live: Context) -> None:
        """Stand for ``live``, the Context of the request in flight."""
        super().__init__(live.fastmcp, live._session, task_id=live.task_id, origin_request_id=live.origin_request_id)
        self._request_state = live._request_state

    async def elicit(self, message: str, response_type: Any = None, **wording: Any) -> Any:
        """Elicit from the client; one that takes no elicitation refuses it, and nobody was waited for."""
        if self.session.check_client_capability(ClientCapabilities(elicitation=ElicitationCapability())):
            await note_person_waited()
        return await super().elicit(message, response_type, **wording)


@contextmanager
def bridge_context(fastmcp: FastMCP) -> Iterator[None]:
    """Push a :class:`PlatformBridgeContext` for an in-process tool invocation, a nested one included.

    So what the tool asks of its Context reaches the platform's machinery. A live
    request context (a real, possibly capable client) wins, as its :class:`LiveClientContext`.
    """
    try:
        active = get_context()
    except RuntimeError:
        active = None

    if active is None or isinstance(active, PlatformBridgeContext):
        pushed: Context = PlatformBridgeContext(fastmcp, caller=active)
    else:
        pushed = LiveClientContext(active)
    with set_context(pushed):
        yield
