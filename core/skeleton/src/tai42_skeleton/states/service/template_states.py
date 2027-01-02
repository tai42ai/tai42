"""What a template's owner is told of the states it is attached on: their own by name, those of others as a count."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.states.errors import StatesError, TemplateInUseError
from tai42_contract.states.ownership import STATE_TEMPLATE_KIND
from tai42_kit.utils.render import SchemaBodyError

from tai42_skeleton.ownership.check import acting_owns

if TYPE_CHECKING:
    from tai42_skeleton.states.store.store import PostgresStatesStore

logger = logging.getLogger(__name__)


async def own_states(store: PostgresStatesStore, states: Collection[str]) -> frozenset[str]:
    """Those of ``states`` the acting principal owns."""
    if not states:
        return frozenset()
    named = set(states)
    ownership = await store.list_declaration_ownership()
    return frozenset(name for name, owned in ownership if name in named and acting_owns(owned))


def attached_refusal(template: str, states: Collection[str], own: Collection[str]) -> TemplateInUseError:
    """The refusal of deleting ``template`` while it is attached on ``states``, ``own`` those the caller owns."""
    places: list[str] = []
    remedies: list[str] = []
    others = len(states) - len(own)
    if own:
        places.append(f"on your state(s) {', '.join(sorted(own))}")
        remedies.append("detach yours")
    if others:
        places.append(f"on {others} state(s) of others")
        remedies.append("their owners detach theirs")
    return TemplateInUseError(
        f"{STATE_TEMPLATE_KIND.noun.one} {template} is attached {' and '.join(places)} — {'; '.join(remedies)}"
    )


def others_refuse(template: str, act: str, others: int) -> str:
    """What the caller is told of ``template``, which cannot be ``act`` for ``others`` states of others."""
    return f"{STATE_TEMPLATE_KIND.noun.one} {template} cannot be {act}: {others} state(s) of others refuse it"


class OthersRefusals:
    """The states of others that refuse a template's replace, counted; a state in ``own`` refuses it at once, named."""

    def __init__(self, template: str) -> None:
        """Count the refusals of ``template``'s replace; every state is another's until ``own`` says otherwise."""
        self.own: frozenset[str] = frozenset()
        self._template = template
        self._refused: set[str] = set()

    @contextmanager
    def judging(self, state: str) -> Iterator[None]:
        """Run the block that judges ``state``: another's refusal ends the block and is counted for :meth:`refuse`."""
        try:
            yield
        except (StatesError, SchemaBodyError, HeldNameGoneError):
            if state in self.own:
                raise
            self.count(state)

    def count(self, state: str) -> None:
        """Count another's ``state`` for :meth:`refuse`, logging the refusal being handled."""
        logger.warning("the replace of state template %r is refused by state %r", self._template, state, exc_info=True)
        self._refused.add(state)

    def refusal(self) -> TemplateInUseError | None:
        """The refusal naming how many states of others refuse, where one does."""
        if not self._refused:
            return None
        return TemplateInUseError(others_refuse(self._template, "replaced", len(self._refused)))

    def refuse(self) -> None:
        """Raise :meth:`refusal`, where there is one."""
        refusal = self.refusal()
        if refusal is not None:
            raise refusal
