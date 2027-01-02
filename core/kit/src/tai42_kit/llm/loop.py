"""The model loop: one run of a model over tools, on a thread where its caller gives one.

The stack, in order: the caller's middlewares; the stop after the tools the caller named, where it
named any; the step bound, which raises ``ModelCallLimitExceededError`` before a model request past
``max_steps``; the context overflow, whose summary the summary model writes, the loop's own where
none is given; the tool error handler; the structured rail; the history shaping for the provider,
which every request the loop sends passes, a re-ask of the rail among them; the watch on the loop's
requests, innermost. The system prompt is the instructions, each run's and never entering the
thread, and every request carries every tool with its description and arguments. On a thread, each
tool call of the thread's last model answer that has no tool message is answered as interrupted
before messages are written, and a run given no messages goes on from the thread as it stands. A
run with no thread stores nothing, neither of its own nor in the thread of a run whose tool made it.
"""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator, Collection, Sequence
from dataclasses import dataclass
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ToolErrorMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.messages.ai import UsageMetadata
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from tai42_contract.monitoring import TraceContext

from tai42_kit.llm.cache_mark import system_prompt_content_kwargs
from tai42_kit.llm.middleware import history_middlewares
from tai42_kit.llm.middleware.context_overflow import context_overflow_middlewares
from tai42_kit.llm.model_request_errors import ModelRequestErrorsHandler
from tai42_kit.llm.model_requests import ModelRequestsMiddleware, StepBound
from tai42_kit.llm.platform_tools import on_error
from tai42_kit.llm.recorded_calls import RecordedToolCalls
from tai42_kit.llm.run_trace import bind_run_trace
from tai42_kit.llm.runtime import build_system_message
from tai42_kit.llm.settings import ContextOverflowEffective
from tai42_kit.llm.stop_after import StopAfterTools
from tai42_kit.llm.stream_projection import MODEL_NODE, TOOLS_NODE, LoopEvent, project_loop_stream
from tai42_kit.llm.structured_rail import StructuredOutputRailMiddleware
from tai42_kit.llm.thread_write import write_thread_messages
from tai42_kit.llm.usage import RunUsageCallbackHandler

__all__ = ["INTERRUPTED_TOOL_RESULT", "LoopThread", "ModelLoop", "build_model_loop"]

#: The tool message that answers a tool call a run left without one.
INTERRUPTED_TOOL_RESULT = "the run was interrupted before this tool produced a result"

_GROUPING_NODES = frozenset({MODEL_NODE, TOOLS_NODE})


@dataclass(frozen=True)
class LoopThread:
    """The thread a loop runs on: its saver, its id and, to run from an earlier point, a checkpoint of it."""

    checkpointer: BaseCheckpointSaver[Any]
    thread_id: str
    checkpoint_id: str | None = None


class ModelLoop:
    """One built loop, for one run: :meth:`run` or :meth:`stream`, then :meth:`usage_total`."""

    def __init__(
        self,
        graph: CompiledStateGraph[Any, Any, Any, Any],
        config: RunnableConfig,
        thread: LoopThread | None,
        usage: RunUsageCallbackHandler,
        structured_tool_names: Sequence[str],
        request_errors: ModelRequestErrorsHandler,
        bound: StepBound,
        requests: ModelRequestsMiddleware,
    ) -> None:
        """Bind the compiled ``graph``, its run ``config``, ``thread``, ``usage`` sum and what its requests came to."""
        self.graph = graph
        self._config = config
        self._thread = thread
        self._usage = usage
        self._request_errors = request_errors
        self._bound = bound
        self._requests = requests
        self._structured_tool_names = tuple(structured_tool_names)

    @property
    def config(self) -> RunnableConfig:
        """The run's config, at the checkpoint its last write made where it wrote, else at the thread's given point."""
        return self._at(None)

    async def history(self) -> list[BaseMessage]:
        """The thread's messages at the point the run goes on from.

        At the thread's latest checkpoint, named or not, they hold the results of a cut-off step's finished tools; an
        earlier checkpoint is read as the thread recorded it.
        """
        point = self._at(None)
        configurable = dict(point.get("configurable", {}))
        named = configurable.pop("checkpoint_id", None)
        snapshot = await self.graph.aget_state({**point, "configurable": configurable})
        if named is not None and snapshot.config.get("configurable", {}).get("checkpoint_id") != named:
            snapshot = await self.graph.aget_state(point)
        return snapshot.values.get("messages", [])

    async def write(self, messages: Sequence[BaseMessage]) -> None:
        """Write ``messages`` into the thread in one write, the run then going on from them.

        Each tool call of the thread's last model answer that ``messages`` does not answer keeps the result it has, else
        is answered as interrupted, before ``messages``.
        """
        if self._thread is None:
            raise ValueError("a model loop with no thread has nothing to write into")
        if not messages:
            raise ValueError("a thread write needs at least one message")
        answered = {message.tool_call_id for message in messages if isinstance(message, ToolMessage)}
        results = [result for result in await self._last_step_results() if result.tool_call_id not in answered]
        self._config = self._at(await write_thread_messages(self.graph, self._at(None), [*results, *messages]))

    async def run(self, messages: Sequence[BaseMessage] = (), *, resume: Any = None) -> dict[str, Any]:
        """Run the loop to its end and return the graph's final state.

        On a thread with no ``messages`` the run goes on from the thread as it stands; ``resume`` answers the
        interrupts it stands at.
        """
        graph_input, config = await self._start(messages, resume)
        return await self.graph.ainvoke(graph_input, config)

    async def stream(self, messages: Sequence[BaseMessage] = (), *, resume: Any = None) -> AsyncIterator[LoopEvent]:
        """Run the loop as :meth:`run` does, yielding the events the stream projection reads from its stream."""
        graph_input, config = await self._start(messages, resume)
        items = self.graph.astream(graph_input, config, stream_mode=["updates", "messages"])
        async for event in project_loop_stream(items, structured_tool_names=self._structured_tool_names):
            yield event

    def usage_total(self) -> UsageMetadata:
        """The run's figures, summed; a model response that carried none raises ``UsageFiguresMissingError``."""
        return self._usage.total()

    def model_request_error(self, exc: BaseException) -> BaseException | None:
        """The error one of the run's model requests raised that ``exc`` is or was raised from, if any."""
        return self._request_errors.model_request_error(exc)

    @property
    def requests_made(self) -> int:
        """The model requests that count against the step bound, those made before this run among them."""
        return self._bound.steps_made

    @property
    def first_request_refused(self) -> bool:
        """Whether the provider refused what the run's first request holds (HTTP 400, 413 or 422)."""
        return self._requests.first_refused

    async def _start(self, messages: Sequence[BaseMessage], resume: Any) -> tuple[Any, RunnableConfig]:
        """The graph's input and config for a run; on a thread, ``messages`` written first."""
        if self._thread is None:
            if not messages:
                raise ValueError("a model loop run with no thread needs at least one message")
            if resume is not None:
                raise ValueError("a model loop with no thread has no interrupt to resume")
            return {"messages": list(messages)}, self._config
        if messages:
            await self.write(messages)
        return (Command(resume=resume) if resume is not None else None), self._at(None)

    def _at(self, written: RunnableConfig | None) -> RunnableConfig:
        """The run's config at the checkpoint ``written`` names, else at the thread's given point."""
        configurable = dict(self._config.get("configurable", {}))
        if written is not None:
            configurable.update(written.get("configurable", {}))
        return {**self._config, "configurable": configurable}

    async def _last_step_results(self) -> list[ToolMessage]:
        """A tool message for each tool call of the thread's last model answer: its result, else an interrupted one.

        A step cut off while a tool still ran holds its finished tools' results outside its checkpoint, where a write
        into the thread drops them unless it carries them.
        """
        history = await self.history()
        trailing = itertools.takewhile(lambda message: isinstance(message, ToolMessage), reversed(history))
        results = [message for message in trailing if isinstance(message, ToolMessage)][::-1]
        if len(history) == len(results) or not isinstance(answer := history[-len(results) - 1], AIMessage):
            return []
        answered = {result.tool_call_id for result in results}
        interrupted = [
            ToolMessage(content=INTERRUPTED_TOOL_RESULT, tool_call_id=call["id"], name=call["name"], status="error")
            for call in answer.tool_calls
            if call["id"] is not None and call["id"] not in answered
        ]
        return [*results, *interrupted]


async def build_model_loop(
    llm: BaseChatModel,
    provider: str,
    *,
    tools: Sequence[BaseTool],
    instructions: str,
    max_steps: int,
    system_content_kwargs: dict[str, Any] | None = None,
    rail: StructuredOutputRailMiddleware | None = None,
    thread: LoopThread | None = None,
    middlewares: Sequence[AgentMiddleware[Any, Any, Any]] = (),
    trace: TraceContext | None = None,
    requests_made: int = 0,
    context_overflow: ContextOverflowEffective | None = None,
    summary_llm: BaseChatModel | None = None,
    stop_after: Collection[str] = (),
) -> ModelLoop:
    """The loop of ``llm`` of ``provider`` over ``tools``, bounded at ``max_steps`` model requests.

    ``rail`` serves this loop's one run. ``middlewares`` run before every other of the stack.
    ``trace`` is the lineage the run is recorded under; with none, nothing records it.
    ``requests_made`` are the model requests that count against ``max_steps`` from before this run.
    ``context_overflow`` is how the history is kept within the model's budget; with none, as the installation says.
    ``summary_llm`` writes the summary of a history too long; with none, ``llm`` does.
    ``stop_after`` names the tools a step of which ends the run, as :class:`StopAfterTools` says.
    """
    system_prompt = build_system_message(
        instructions, system_prompt_content_kwargs(provider, instructions, system_content_kwargs)
    )
    bound = StepBound(max_steps, requests_made)
    requests = ModelRequestsMiddleware(answer_tools=rail.tool_names if rail is not None else ())
    tool_calls = RecordedToolCalls(tools)
    stack: list[AgentMiddleware[Any, Any, Any]] = [
        *middlewares,
        # After the caller's, which may still pause the run on a tool's result.
        *([StopAfterTools(stop_after)] if stop_after else []),
        bound,
        *await context_overflow_middlewares(
            llm,
            system_prompt=instructions,
            settings=context_overflow or ContextOverflowEffective.installation(),
            summary_model=summary_llm,
            tool_calls=tool_calls,
        ),
        ToolErrorMiddleware(on_error),
        *([rail] if rail is not None else []),
        *history_middlewares(provider),
        requests,
    ]
    graph = create_agent(
        llm,
        tools=list(tools),
        system_prompt=system_prompt,
        middleware=stack,
        response_format=rail.strategy if rail is not None else None,
        # ``None`` would take the saver and the thread of a graph this one runs inside.
        checkpointer=thread.checkpointer if thread is not None else False,
    )
    usage = RunUsageCallbackHandler()
    request_errors = ModelRequestErrorsHandler()
    configurable: dict[str, Any] = {}
    if thread is not None:
        configurable["thread_id"] = thread.thread_id
        if thread.checkpoint_id is not None:
            configurable |= {"checkpoint_ns": "", "checkpoint_id": thread.checkpoint_id}
    config = bind_run_trace(
        {"configurable": configurable, "callbacks": [usage, request_errors]},
        trace,
        grouping_nodes=_GROUPING_NODES,
        tool_calls=tool_calls,
    )
    structured_tool_names = rail.tool_names if rail is not None else ()
    return ModelLoop(
        graph, RunnableConfig(**config), thread, usage, structured_tool_names, request_errors, bound, requests
    )
