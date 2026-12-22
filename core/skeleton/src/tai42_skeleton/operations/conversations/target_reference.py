"""What a conversation write checks its target against.

An ``agent`` target names an agent template the template store holds, a ``tool`` target a tool
the tool registry serves. A ``session`` target names a session of the principal the write is
for: a route's owner, whose key the route runs as.
"""

from __future__ import annotations

from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.reference_check import RegistryReference
from tai42_skeleton.sessions.store import read_record


def conversation_target_reference(
    label: str, target_kind: ConversationTargetKind, target_name: str
) -> list[RegistryReference]:
    """The registry reference ``target_name`` must resolve on; a ``session`` target names none."""
    match target_kind:
        case "agent" | "tool":
            return [RegistryReference(f"{label} {target_kind}", target_name, target_kind)]
        case "session":
            return []


async def owned_session_target(target_name: str, owner: str) -> SessionRecord:
    """The record of the session ``target_name`` names, refused where not ``owner``'s.

    The refusal is ``400 session <id> is not yours``, naming ``target_name``.
    """
    record = await read_record(target_name)
    if record is None or record.owner != owner:
        raise BadRequestError(f"session {target_name} is not yours", extra={"field": "target_name"})
    return record


async def assert_session_target_owned(target_kind: ConversationTargetKind, target_name: str, owner: str) -> None:
    """Refuse a ``session`` target not of ``owner``, as :func:`owned_session_target` does."""
    if target_kind == "session":
        await owned_session_target(target_name, owner)


__all__ = ["assert_session_target_owned", "conversation_target_reference", "owned_session_target"]
