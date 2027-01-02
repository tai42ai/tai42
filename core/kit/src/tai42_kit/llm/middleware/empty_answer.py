"""Middleware that leaves an answer that says nothing out of an outgoing request."""

from typing import override

from langchain_core.messages import AIMessage, AnyMessage

from tai42_kit.llm.middleware.outgoing_messages import OutgoingMessagesMiddleware


def says_nothing(message: AnyMessage) -> bool:
    """Whether ``message`` is an assistant message with no content and no tool call, parsed or not."""
    return (
        isinstance(message, AIMessage)
        and not message.content
        and not message.tool_calls
        and not message.invalid_tool_calls
    )


def without_empty_answers(messages: list[AnyMessage]) -> list[AnyMessage] | None:
    """The messages without the assistant messages that say nothing, or ``None`` where there is none.

    Never mutates the input messages.
    """
    kept = [message for message in messages if not says_nothing(message)]
    return kept if len(kept) < len(messages) else None


class EmptyAnswerMiddleware(OutgoingMessagesMiddleware):
    """Leave every assistant message that says nothing out of the outgoing request.

    A provider may refuse an assistant message with nothing in it, and such a message carries
    nothing for the model. The thread keeps the answer.
    """

    @override
    def outgoing(self, messages: list[AnyMessage]) -> list[AnyMessage] | None:
        """The messages without the answers that say nothing, or ``None`` where there is none."""
        return without_empty_answers(messages)
