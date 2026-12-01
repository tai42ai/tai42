"""The session's contract: the record its readers receive, the one input shape, and the template it is built from."""

from __future__ import annotations

from tai42_contract.sessions.inputs import MediaRef, SessionInput
from tai42_contract.sessions.record import (
    SESSION_KIND,
    ExpiryCause,
    ForkedFrom,
    SessionOrigin,
    SessionRecord,
    SessionState,
)
from tai42_contract.sessions.template import (
    AGENT_TEMPLATE_DOCUMENT_KIND,
    AGENT_TEMPLATE_KIND,
    AgentTemplate,
    AgentTemplateBody,
    AgentTemplateOwnership,
    TemplateEnvironment,
    TemplateSkill,
    TemplateTools,
    is_tool_pattern,
)

__all__ = [
    "AGENT_TEMPLATE_DOCUMENT_KIND",
    "AGENT_TEMPLATE_KIND",
    "SESSION_KIND",
    "AgentTemplate",
    "AgentTemplateBody",
    "AgentTemplateOwnership",
    "ExpiryCause",
    "ForkedFrom",
    "MediaRef",
    "SessionInput",
    "SessionOrigin",
    "SessionRecord",
    "SessionState",
    "TemplateEnvironment",
    "TemplateSkill",
    "TemplateTools",
    "is_tool_pattern",
]
