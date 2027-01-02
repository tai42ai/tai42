"""The state and the state template as owned kinds: their registrations over the states store.

Each write draws the row a new version, a template's its attached states' too, and evicts the jq library.
"""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.ownership import OwnedKindRegistration, RecordOutOfReachError
from tai42_contract.states.ownership import (
    STATE_KIND,
    STATE_TEMPLATE_KIND,
    StateOwnership,
    StateTemplateOwnership,
)
from tai42_kit.ownership import records_to_remove, whole_store_registration

from tai42_skeleton.jq_library.places import template_file_id
from tai42_skeleton.jq_library.removal import library_files_removed
from tai42_skeleton.states.db import states_store_configured
from tai42_skeleton.states.store.store import PostgresStatesStore


async def rewrite_state_ownership(name: str, ownership: StateOwnership) -> None:
    """Store ``name``'s ownership; a state that no longer stands is out of reach."""
    if not await PostgresStatesStore().write_declaration_ownership(name, ownership):
        raise RecordOutOfReachError(STATE_KIND, name)


async def rewrite_state_template_ownership(name: str, ownership: StateTemplateOwnership) -> None:
    """Store ``name``'s ownership; a template that no longer stands is out of reach."""
    if not await PostgresStatesStore().write_template_ownership(name, ownership):
        raise RecordOutOfReachError(STATE_TEMPLATE_KIND, name)


async def _states() -> list[tuple[str, StateOwnership]]:
    return await PostgresStatesStore().list_declaration_ownership() if states_store_configured() else []


async def _templates() -> list[tuple[str, StateTemplateOwnership]]:
    return await PostgresStatesStore().list_template_ownership() if states_store_configured() else []


async def _remove_states_of(owner: str, names: Sequence[str]) -> list[str]:
    """Delete each state of ``names`` that is ``owner``'s, whatever holds it; answer the names gone."""
    leaving = records_to_remove(owner, names, await _states())
    if leaving and states_store_configured():
        await PostgresStatesStore().remove_declarations(leaving)
    return list(leaving)


async def _remove_templates_of(owner: str, names: Sequence[str]) -> list[str]:
    """Delete each template of ``names`` that is ``owner``'s, its jq file with it; answer the names gone."""
    leaving = records_to_remove(owner, names, await _templates())
    if leaving and states_store_configured():
        async with library_files_removed([template_file_id(name) for name in leaving]):
            await PostgresStatesStore().remove_templates(leaving)
    return list(leaving)


def state_registration() -> OwnedKindRegistration:
    """The state kind's registration with the ownership registry."""
    return whole_store_registration(
        STATE_KIND,
        read_all=_states,
        rewrite=lambda name, _as_read, ownership: rewrite_state_ownership(name, ownership),
        remove_with_owner=_remove_states_of,
        share_route="/api/states/{name}/share",
    )


def state_template_registration() -> OwnedKindRegistration:
    """The state template kind's registration with the ownership registry."""
    return whole_store_registration(
        STATE_TEMPLATE_KIND,
        read_all=_templates,
        rewrite=lambda name, _as_read, ownership: rewrite_state_template_ownership(name, ownership),
        remove_with_owner=_remove_templates_of,
        share_route="/api/state-templates/{name}/share",
    )


__all__ = [
    "rewrite_state_ownership",
    "rewrite_state_template_ownership",
    "state_registration",
    "state_template_registration",
]
