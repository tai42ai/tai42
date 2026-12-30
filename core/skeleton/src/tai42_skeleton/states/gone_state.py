"""The refusal of a state's name that a record holds and no declaration stands under."""

from __future__ import annotations

from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.states.ownership import STATE_KIND
from tai42_kit.ownership import held_name_gone


def gone_state(name: str) -> HeldNameGoneError:
    """The refusal of the state ``name`` a record holds, no declaration standing under it."""
    return HeldNameGoneError(held_name_gone(STATE_KIND.noun.one, name))
