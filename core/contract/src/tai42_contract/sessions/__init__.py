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
from tai42_contract.sessions.stored_folder import (
    STORED_FOLDER_ANNOTATION_KEY,
    STORED_FOLDER_ORDINAL_KEY,
    StoredFolder,
    collected_stored_folders,
)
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
    "SESSION_KIND",
    "STORED_FOLDER_ANNOTATION_KEY",
    "STORED_FOLDER_ORDINAL_KEY",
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
    "StoredFolder",
    "TemplateEnvironment",
    "TemplateTools",
    "collected_stored_folders",
    "is_tool_pattern",
    "tools_entry_refusal",
]
