"""The process-wide delete referee registry — the body behind ``app.tools.register_delete_referee``.

A holder of resources keyed on the names of one kind (tool names, or an owned kind's) registers an
async referee for that kind that, given the set of names a delete removes, answers, keyed by name,
one ``ReferenceHolder`` per reference the delete would strand, and changes nothing (a preview calls
it too). EVERY referee of a kind is asked once, for all the names of that kind the delete removes
together, and whoever asks decides what to do with the answer: for tools any holder VETOES the
delete, and cleanup belongs in a delete cascade. A referee raising fails the gather loudly (never
read as nothing held).

Reset on every ``start()`` (like the rename-referee registry) so a reload re-imports the
tool modules and re-registers cleanly. Registering the same provider object twice for one kind
raises loudly — a double registration is a bug, never a silent duplicate consult.
"""

from __future__ import annotations

from tai42_contract.tools import ToolDeleteReferee


class ToolDeleteRefereeRegistry:
    """The process-wide registry of delete referees, by the kind whose names each answers."""

    def __init__(self) -> None:
        """Start with no registered referees."""
        self._referees: dict[str, list[ToolDeleteReferee]] = {}

    def register(self, provider: ToolDeleteReferee, kind: str) -> None:
        """Register ``provider`` as a delete referee of ``kind``, raising on a double registration."""
        referees = self._referees.setdefault(kind, [])
        if provider in referees:
            raise ValueError(f"this delete referee is already registered for the kind {kind!r}")
        referees.append(provider)

    def of_kind(self, kind: str) -> list[ToolDeleteReferee]:
        """Every delete referee registered for ``kind``, in registration order."""
        return list(self._referees.get(kind, ()))

    def reset(self) -> None:
        """Clear every registered referee (called on each ``start()``)."""
        self._referees.clear()
