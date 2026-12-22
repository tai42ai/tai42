"""The sessions operation: the session's acts, the agent templates, the installed kinds and skills, and their doors.

The package imports its operation modules so their declarations register with the package: the
session's open, fork and acts (``session_open``, ``session_fork``, ``session_acts``), the kinds listing (``kinds``), the
installed skills listing (``installed_skills``), the template family's reads, writes and share acts
(``template_reads``, ``template_writes``, ``template_ownership``).
"""

from __future__ import annotations

from tai42_skeleton.operations.sessions.installed_skills import list_skills
from tai42_skeleton.operations.sessions.kinds import list_agent_kinds
from tai42_skeleton.operations.sessions.session_acts import (
    close_session,
    get_session,
    list_sessions,
    move_session_version,
    rewind_session,
    send_session_input,
    stop_session,
)
from tai42_skeleton.operations.sessions.session_fork import fork_session
from tai42_skeleton.operations.sessions.session_open import open_session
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
    "close_session",
    "create_agent",
    "delete_agent",
    "fork_session",
    "get_agent",
    "get_agent_defaults",
    "get_agent_version",
    "get_session",
    "list_agent_kinds",
    "list_agent_versions",
    "list_agents",
    "list_sessions",
    "list_skills",
    "move_session_version",
    "open_session",
    "rename_agent",
    "rewind_session",
    "rollback_agent",
    "save_agent_version",
    "send_session_input",
    "set_agent_version_tags",
    "share_agent",
    "stop_session",
    "unshare_agent",
    "validate_agent",
]
