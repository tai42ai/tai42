"""The sessions operation: the agent templates, the installed agent kinds and the agents family's door.

The package imports its operation modules so their declarations register with the package: the
kinds listing (``kinds``), the template family's reads, writes and share acts (``template_reads``,
``template_writes``, ``template_ownership``).
"""

from __future__ import annotations

from tai42_skeleton.operations.sessions.kinds import list_agent_kinds
from tai42_skeleton.operations.sessions.template_ownership import (
    agent_template_registration,
    share_agent,
    unshare_agent,
)
from tai42_skeleton.operations.sessions.template_reads import (
    get_agent,
    get_agent_defaults,
    get_agent_version,
    list_agent_versions,
    list_agents,
)
from tai42_skeleton.operations.sessions.template_writes import (
    create_agent,
    delete_agent,
    rename_agent,
    rollback_agent,
    save_agent_version,
    set_agent_version_tags,
    validate_agent,
)

__all__ = [
    "agent_template_registration",
    "create_agent",
    "delete_agent",
    "get_agent",
    "get_agent_defaults",
    "get_agent_version",
    "list_agent_kinds",
    "list_agent_versions",
    "list_agents",
    "rename_agent",
    "rollback_agent",
    "save_agent_version",
    "set_agent_version_tags",
    "share_agent",
    "unshare_agent",
    "validate_agent",
]
