"""The session's contract: the record its readers receive, the one input shape, and the template it is built from."""

from __future__ import annotations

from tai42_contract.sessions.inputs import EMPTY_INPUT_REFUSAL, MediaRef, SessionInput, input_is_empty
from tai42_contract.sessions.record import (
    SESSION_KIND,
    ExpiryCause,
    ForkedFrom,
    SessionOrigin,
    SessionOriginKind,
    SessionOriginRecord,
    SessionRecord,
    SessionState,
)
from tai42_contract.sessions.record_fire import HandedInput, RecordInputFire
from tai42_contract.sessions.stored_folder import StoredFolder
from tai42_contract.sessions.template import (
    AGENT_TEMPLATE_DOCUMENT_KIND,
    AGENT_TEMPLATE_KIND,
    AgentTemplate,
    AgentTemplateBody,
    AgentTemplateOwnership,
    TemplateEnvironment,
    TemplateTools,
    is_tool_pattern,
    tools_entry_refusal,
)

__all__ = [
    "AGENT_TEMPLATE_DOCUMENT_KIND",
    "AGENT_TEMPLATE_KIND",
    "EMPTY_INPUT_REFUSAL",
    "SESSION_KIND",
    "AgentTemplate",
    "AgentTemplateBody",
    "AgentTemplateOwnership",
    "ExpiryCause",
    "ForkedFrom",
    "HandedInput",
    "MediaRef",
    "RecordInputFire",
    "SessionInput",
    "SessionOrigin",
    "SessionOriginKind",
    "SessionOriginRecord",
    "SessionRecord",
    "SessionState",
    "StoredFolder",
    "TemplateEnvironment",
    "TemplateTools",
    "input_is_empty",
    "is_tool_pattern",
    "tools_entry_refusal",
]
