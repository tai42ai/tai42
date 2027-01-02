"""What the service asks of the ownership gate: an act on a state, and the use of the templates attached on it.

A state's act is asked of the acting principal, or of the principal a caller names for a name its record holds. A
state uses its templates with its owner's right, so they are asked of the state's owner, whoever acts. Both are
asked of the rows the door has read already.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from tai42_contract.ownership import HeldNameGoneError, OwnershipAct, PrincipalId, RecordOutOfReachError
from tai42_contract.states.errors import StateNotFoundError
from tai42_contract.states.ownership import STATE_KIND, STATE_TEMPLATE_KIND, StateOwnership, StateTemplateOwnership
from tai42_kit.ownership import held_name_gone

from tai42_skeleton.ownership.check import check_act, check_principal_act, check_principal_acts
from tai42_skeleton.states.gone_state import gone_state
from tai42_skeleton.states.service.base import _StatesServiceBase

if TYPE_CHECKING:
    from tai42_skeleton.states.service.catalog import CatalogSnapshot, StateEntry
    from tai42_skeleton.states.store.declarations import DeclarationScalars


def absent_state(name: str, principal: PrincipalId | None = None) -> RecordOutOfReachError | HeldNameGoneError:
    """The refusal of a state no declaration stands under: as one out of reach, or, held by ``principal``'s, as gone."""
    return RecordOutOfReachError(STATE_KIND, name) if principal is None else gone_state(name)


async def ask_state(
    name: str, ownership: StateOwnership, act: OwnershipAct, *, principal: PrincipalId | None = None
) -> None:
    """Assert ``principal``, or the acting one where ``None``, may do ``act`` on the state ``name``."""
    if principal is None:
        await check_act(ownership, act, name=name)
    else:
        await check_principal_act(principal, ownership, act, name=name)


async def ask_attached_templates(entry: StateEntry, templates: Collection[str] | None = None) -> None:
    """Assert the state's owner may use every template attached on it, or those of ``templates`` alone.

    A template no document stands under raises :class:`HeldNameGoneError`.
    """
    held: list[tuple[str, StateTemplateOwnership]] = []
    for one in entry.attachments:
        if templates is not None and one.template not in templates:
            continue
        if one.attached is None:
            raise HeldNameGoneError(held_name_gone(STATE_TEMPLATE_KIND.noun.one, one.template))
        held.append((one.template, one.attached.ownership))
    await check_principal_acts(entry.ownership.owner, held, OwnershipAct.USE)


async def ask_record_use(name: str, entry: StateEntry, *, principal: PrincipalId | None = None) -> None:
    """Assert ``principal`` may use the state ``name``, and its owner the templates its records are written by."""
    await ask_state(name, entry.ownership, OwnershipAct.USE, principal=principal)
    await ask_attached_templates(entry)


class GatedEntries:
    """The catalog's entries as a door's write reads them: the writer is asked of each state before its first is served.

    The store reads a write's entry under the declaration's lock and before anything of the record, so a refused
    writer is told nothing of it.
    """

    def __init__(self, catalog: CatalogSnapshot, principal: PrincipalId | None = None) -> None:
        """Serve ``catalog``'s entries to ``principal``, the acting one where ``None``."""
        self._catalog = catalog
        self._principal = principal
        self._asked: set[str] = set()

    @property
    def principal(self) -> PrincipalId | None:
        """Whom each state is asked of; ``None``, the acting principal."""
        return self._principal

    async def ask(self, state: str, entry: StateEntry) -> None:
        """Ask the use of ``state`` and of its templates, once."""
        if state not in self._asked:
            await ask_record_use(state, entry, principal=self._principal)
            self._asked.add(state)

    async def write_entry(self, cur: Any, state: str, version: int) -> StateEntry:
        """The catalog's entry at ``version``, once the writer may write by it."""
        entry = await self._catalog.write_entry(cur, state, version)
        await self.ask(state, entry)
        return entry


@contextmanager
def undeclared_refused(state: str, entries: GatedEntries | None) -> Iterator[None]:
    """Refuse a write of the undeclared ``state`` as the door ``entries`` asks for does.

    ``None``, a platform write, raises the store's own refusal.
    """
    try:
        yield
    except StateNotFoundError as exc:
        if entries is None:
            raise
        raise absent_state(state, entries.principal) from exc


class _GateMixin(_StatesServiceBase):
    async def assert_states_usable(self, states: Iterable[str]) -> None:
        """Assert the acting principal may use each of ``states``; refuses an undeclared one."""
        self._ensure_available()
        for state in dict.fromkeys(states):
            await self._asked_scalars(state, OwnershipAct.USE)

    async def assert_templates_usable(self, state: str, templates: Collection[str]) -> None:
        """Assert the owner of ``state`` may use each of ``templates`` attached on it; one not attached is not asked."""
        self._ensure_available()
        await ask_attached_templates(await self._require_declaration(state), templates)

    async def _asked_scalars(
        self, state: str, act: OwnershipAct, *, principal: PrincipalId | None = None
    ) -> DeclarationScalars:
        """The narrow read of ``state``'s declaration, once ``act`` on it is asked; refuses an undeclared one."""
        scalars = await self._store.declaration_scalars(state)
        if scalars is None:
            raise absent_state(state, principal)
        await ask_state(state, scalars.ownership, act, principal=principal)
        return scalars

    async def _used_scalars(self, state: str, principals: Sequence[PrincipalId | None]) -> DeclarationScalars:
        """The narrow read of ``state``'s declaration, once its use, templates included, is asked of ``principals``."""
        scalars = await self._store.declaration_scalars(state)
        if scalars is None:
            raise absent_state(state, principals[0])
        for principal in principals:
            await ask_state(state, scalars.ownership, OwnershipAct.USE, principal=principal)
        entry = await self._catalog.catalog_entry_at(state, scalars.version)
        if entry is None:
            raise absent_state(state, principals[0])
        await ask_attached_templates(entry)
        return scalars

    async def _asked_entry(self, state: str, act: OwnershipAct) -> StateEntry:
        """``state``'s catalog entry, once ``act`` on it is asked; refuses an undeclared one."""
        entry = await self._catalog.catalog_entry(state)
        if entry is None:
            raise absent_state(state)
        await ask_state(state, entry.ownership, act)
        return entry
