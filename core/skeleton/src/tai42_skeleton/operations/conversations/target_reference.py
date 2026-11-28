"""The registry reference a conversation write checks its target against.

An ``agent`` target resolves on the agent registry and a ``tool`` target on the tool registry.
A ``session`` target is refused: this deployment holds nothing a session id could resolve to
or run.
"""

from __future__ import annotations

from tai42_contract.conversations import ConversationTargetKind

from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.operations.reference_check import RegistryReference


def conversation_target_reference(
    label: str, target_kind: ConversationTargetKind, target_name: str
) -> RegistryReference:
    """The reference ``target_name`` must resolve on, or ``NotSupportedError`` for a ``session`` target."""
    match target_kind:
        case "agent" | "tool":
            return RegistryReference(f"{label} {target_kind}", target_name, target_kind)
        case "session":
            raise NotSupportedError(f"{label} session {target_name!r}: this deployment serves no session target")
