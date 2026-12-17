"""The one write of messages into a model loop's thread, with no model run.

The messages land in one ``aupdate_state`` through the graph's ``START`` node, so the next run of
the graph goes on from them. The ``messages`` reducer appends a message whose id the thread does
not hold and puts a message whose id it holds in that message's place.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.constants import START
from langgraph.graph.state import CompiledStateGraph

__all__ = ["thread_line_message", "write_thread_messages"]


def thread_line_message(role: Literal["user", "assistant"], content: str | list[str | dict[str, Any]]) -> BaseMessage:
    """A conversation line as the thread's message: a ``HumanMessage`` for ``user``, an ``AIMessage`` for ``assistant``.

    Any other role raises ``ValueError``.
    """
    if role == "user":
        return HumanMessage(content=content)
    if role == "assistant":
        return AIMessage(content=content)
    raise ValueError(f"a thread line has role user or assistant, not {role!r}")


async def write_thread_messages(
    graph: CompiledStateGraph[Any, Any, Any, Any], config: RunnableConfig, messages: Sequence[BaseMessage]
) -> RunnableConfig:
    """Write ``messages``, in order, into the thread ``config`` names, from the checkpoint it names where it names one.

    Returns the config of the checkpoint the write made. No message raises ``ValueError``.
    """
    if not messages:
        raise ValueError("a thread write needs at least one message")
    return await graph.aupdate_state(config, {"messages": list(messages)}, as_node=START)
