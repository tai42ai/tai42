"""What a conflicted (quarantined) preset record refuses, and the one act a displaced one takes."""

from __future__ import annotations

from tai42_skeleton.app import instance
from tai42_skeleton.operations.errors import ConflictError


def refuse_conflicted(name: str) -> None:
    """Raise the ``409`` that names why the conflicted record ``name`` takes no write; nothing for any other name.

    A conflicted record is bound as no tool here and its name may be held by a foreign one. The validate
    dry run answers the same text as its verdict.
    """
    reason = instance.app.preset_manager.quarantine_reason(name)
    if reason is not None:
        raise ConflictError(f"preset {name!r} is conflicted: {reason}")


def renamed_unbound(name: str) -> bool:
    """Whether a rename serves the preset ``name`` as a record bound as no preset: a displaced one, freed by it.

    Raises the ``409`` of :func:`refuse_conflicted` for any other conflicted record.
    """
    if instance.app.preset_manager.displaced_from(name) is not None:
        return True
    refuse_conflicted(name)
    return False
