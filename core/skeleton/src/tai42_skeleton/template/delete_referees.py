"""The template-delete referee registry, the body behind ``app.storage.register_template_delete_referee``.

A referee is asked nothing: it answers every stored template id its owner's rows name, each with
one ``ReferenceHolder`` per place that names it, and changes nothing.
:meth:`TemplateDeleteRefereeRegistry.held_templates` is the gather the delete check reads.
Built closed and opened, emptied, on every ``start()``: the platform's referees re-register from
their startup and reload handlers and a plugin's from its module import. A gather on a closed
registry refuses, since no start armed the readers of what holds a stored file. A second
registration of one referee raises.
"""

from __future__ import annotations

from tai42_contract.tools import ReferenceHolder, TemplateDeleteReferee

from tai42_skeleton.template.errors import StoredFileHoldUnreadableError
from tai42_skeleton.template.referee_answers import checked_held
from tai42_skeleton.tools.provider_registry import ProviderRegistry


class TemplateDeleteRefereeRegistry(ProviderRegistry[TemplateDeleteReferee]):
    """The process-wide registry of template-delete referees, closed until a start opens it."""

    noun = "template delete referee"

    def __init__(self) -> None:
        """Start closed, with no registered referees."""
        super().__init__()
        self._open = False

    async def held_templates(self) -> dict[str, list[ReferenceHolder]]:
        """Every stored template id a referee holds, with its holders from every referee.

        Ids in the order the first referee naming each answers them, referees in registration
        order; one id's holders from several referees concatenated in registration order; an id
        answered with no holder is not held. An answer that is not a dict of ids to lists of
        ``ReferenceHolder`` is the referee's bug and raises ``TypeError`` naming the referee. A
        closed registry raises :class:`StoredFileHoldUnreadableError` and asks no referee.
        """
        if not self._open:
            raise StoredFileHoldUnreadableError
        held: dict[str, list[ReferenceHolder]] = {}
        for referee in self.all():
            for template_id, holders in checked_held(referee, await referee()).items():
                if holders:
                    held.setdefault(template_id, []).extend(holders)
        return held

    def open(self) -> None:
        """Clear every registered referee and open the registry (called on each ``start()``)."""
        self.reset()
        self._open = True


__all__ = ["TemplateDeleteRefereeRegistry"]
