"""Agent contract: the :class:`Agent` ABC + its neutral streamed-event vocabulary.

Re-exports the ``Agent`` interface (its ``PresetSpec`` input, ``AddressedMemory`` answer, the
``TOOL_NAME_MAX_LEN`` / ``PRESET_NAME_PATTERN`` laws and ``AgentInterruptedError`` error)
alongside the ``StreamEvent`` types an agent's ``astream`` yields and ``run`` drains, and the
terminal rule (``AgentTerminals``) that picks a run's answer from them.
"""

from __future__ import annotations

from tai42_contract.agent.base import (
    PRESET_NAME_PATTERN,
    TOOL_NAME_MAX_LEN,
    AddressedMemory,
    Agent,
    AgentInterruptedError,
    AgentTerminals,
    AnswerEvent,
    PresetSpec,
)
from tai42_contract.agent.events import (
    AsksFinal,
    InterruptFinal,
    MessageDelta,
    MessageFinal,
    ReasoningStep,
    RecursionLimitFinal,
    RunUsage,
    StreamEvent,
    StructuredFinal,
    StructuredOutputUnresolvedFinal,
    SuspendedFinal,
    ToolCallStep,
    ToolResultStep,
    final_event_for_value,
)

# The ambient in-process session-thread door: a logic-free channel both the skeleton
# run-tool binding (reader) and a contract-facing plugin (writer) reach through the one
# package they share.
from tai42_contract.agent.session_thread import (
    agent_session_thread,
    get_agent_session_thread,
    reset_agent_session_thread,
    set_agent_session_thread,
)

__all__ = [
    "PRESET_NAME_PATTERN",
    "TOOL_NAME_MAX_LEN",
    "AddressedMemory",
    "Agent",
    "AgentInterruptedError",
    "AgentTerminals",
    "AnswerEvent",
    "AsksFinal",
    "InterruptFinal",
    "MessageDelta",
    "MessageFinal",
    "PresetSpec",
    "ReasoningStep",
    "RecursionLimitFinal",
    "RunUsage",
    "StreamEvent",
    "StructuredFinal",
    "StructuredOutputUnresolvedFinal",
    "SuspendedFinal",
    "ToolCallStep",
    "ToolResultStep",
    "agent_session_thread",
    "final_event_for_value",
    "get_agent_session_thread",
    "reset_agent_session_thread",
    "set_agent_session_thread",
]
