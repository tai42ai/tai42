"""Stand-ins for the binding save region, for door tests that pin what a door saves.

:func:`patch_saved_binding` replaces :func:`tai42_skeleton.tools.binding_save.saved_binding` and its
restore twin :func:`~tai42_skeleton.tools.binding_save.restored_binding`, and
:func:`patch_binding_save` replaces a module's ``binding_save`` region, each with one that records
every admitted binding and its holder and raises the given error in place of the admission (a
callable picks the error per binding, ``None`` admitting it), so a door test runs without a
states store.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager

import pytest
from tai42_contract.states import StateBinding

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.tools import binding_save
from tai42_skeleton.tools.programs_attach_guard import BindingHolder

type BindingError = Exception | Callable[[StateBinding], Exception | None] | None


def patch_saved_binding(
    monkeypatch: pytest.MonkeyPatch,
    error: BindingError = None,
    *,
    exits: list[BaseException | None] | None = None,
) -> list[tuple[StateBinding, BindingHolder | None]]:
    """Patch the door's and the restore's save region; return the ``(binding, holder)`` list it records, in order.

    ``exits``, when given, records how each region's body ended: the exception it raised, or ``None``.
    """
    calls: list[tuple[StateBinding, BindingHolder | None]] = []

    @asynccontextmanager
    async def _saved(
        app: object, binding: StateBinding, *, holder: BindingHolder | None, owner: str | None = None
    ) -> AsyncIterator[None]:
        calls.append((binding, holder))
        refusal = error(binding) if callable(error) else error
        if refusal is not None:
            raise refusal
        try:
            yield
        except BaseException as exc:
            if exits is not None:
                exits.append(exc)
            raise
        if exits is not None:
            exits.append(None)

    monkeypatch.setattr(binding_save, "saved_binding", _saved)
    monkeypatch.setattr(binding_save, "restored_binding", _saved)
    return calls


def admit_every_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a save use every state its binding names, and each one's templates, for a test whose store declares none."""

    async def assert_usable(_facet: StatesFacet, _states: Iterable[str]) -> None:
        return None

    async def assert_templates_usable(_facet: StatesFacet, _state: str, _templates: Iterable[str]) -> None:
        return None

    monkeypatch.setattr(StatesFacet, "assert_usable", assert_usable)
    monkeypatch.setattr(StatesFacet, "assert_templates_usable", assert_templates_usable)


class FakeBindingSave:
    """A save region that records each admission and counts the times its body undid it."""

    def __init__(self, error: BindingError) -> None:
        self._error = error
        self.calls: list[tuple[StateBinding, BindingHolder | None]] = []
        self.undone = 0

    async def admit(self, binding: StateBinding, *, holder: BindingHolder | None, owner: str | None = None) -> None:
        self.calls.append((binding, holder))
        refusal = self._error(binding) if callable(self._error) else self._error
        if refusal is not None:
            raise refusal

    async def admit_restored(
        self, binding: StateBinding, *, holder: BindingHolder | None, owner: str | None = None
    ) -> None:
        await self.admit(binding, holder=holder, owner=owner)

    async def undo(self, *, cause: BaseException | None = None) -> None:
        self.undone += 1


def patch_binding_save(monkeypatch: pytest.MonkeyPatch, module: object, error: BindingError = None) -> FakeBindingSave:
    """Patch ``module``'s ``binding_save`` region with one :class:`FakeBindingSave` every opening yields."""
    save = FakeBindingSave(error)

    @asynccontextmanager
    async def _region(app: object) -> AsyncIterator[FakeBindingSave]:
        yield save

    monkeypatch.setattr(module, "binding_save", _region)
    return save
