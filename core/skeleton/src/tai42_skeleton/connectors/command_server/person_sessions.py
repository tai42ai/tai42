"""A person's command sandboxes as the sandbox ledger holds them: which there are, and their end."""

from __future__ import annotations

import logging

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SandboxSessionInfo

from tai42_skeleton.connectors.command_server.session_identity import command_session_labels, command_workspace_key

logger = logging.getLogger(__name__)


def _is_command_session_of(person: str, info: SandboxSessionInfo) -> bool:
    profile = info.labels.get("profile")
    return (
        profile is not None
        and info.labels == command_session_labels(person, profile)
        and info.workspace_key == command_workspace_key(person, profile)
    )


async def _command_sessions(person: str) -> list[SandboxSessionInfo]:
    """The ledger's command sessions of ``person``, awake or asleep."""
    listed = await tai42_app.sandboxes.require_sandbox().list_sessions()
    return [info for info in listed if _is_command_session_of(person, info)]


async def command_session_ids(person: str) -> list[str]:
    """The ids of ``person``'s command sandboxes, awake or asleep; none where no provider is registered."""
    if tai42_app.sandboxes.sandbox is None:
        return []
    return [info.id for info in await _command_sessions(person)]


async def end_command_sessions(person: str, *, cause: str) -> None:
    """End every command sandbox of ``person`` and remove its disks, each logged with ``cause``.

    A session that cannot be ended raises, the ones before it ended; run again, it ends what is left.
    With no provider registered it raises too: nothing then tells whether the disks are gone.
    """
    for info in await _command_sessions(person):
        await tai42_app.sandboxes.require_sandbox().destroy_session(info.id, remove_workspace=True)
        logger.info(
            "command server: destroyed session %s of %s under sandbox profile %s with its disks: %s",
            info.id,
            person,
            info.labels["profile"],
            cause,
        )
