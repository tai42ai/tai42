"""The delete-only stance of a conflicted (quarantined) preset record."""

from __future__ import annotations

from tai42_skeleton.app import instance
from tai42_skeleton.operations import ConflictError


def refuse_conflicted(name: str) -> None:
    """Raise the ``409`` every act but a delete answers on a conflicted record ``name``.

    A conflicted record was never registered and its name may be held by a foreign tool, so a
    write, a rename and the rename preview refuse it, and the validate dry run answers it as its
    verdict; only its delete is served.
    """
    if instance.app.preset_manager.is_quarantined(name):
        raise ConflictError(f"preset {name!r} is conflicted and is delete-only")
