"""The states-bound doubles the binding save tests share.

A ``StatesService`` over the in-memory ``FakeStatesStore`` with the platform attach validator
registered, the binding door's app over it, inline-rendering storage, and the stored door
bindings the validator reads, set per test.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states import StateBinding
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control import feature_reach
from tai42_skeleton.app import attach_validators
from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.operations import record_reach
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.template.stored_uses import TextHolder
from tai42_skeleton.tools.programs_attach_guard import BindingHolder

from .._fakes.states_gate import set_states_service_gate
from ..states.fake_service_store import _STATE, FakeStatesStore

TEMPLATE = "rows-view"
STATE = _STATE


class _InlineResourceManager:
    """Renders an inline program body verbatim; nothing below names a stored id."""

    epoch = 1
    generation = 0
    cache_enabled = True

    async def render_templated_text(self, text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        assert text.content is not None
        return text.content

    async def render_held_text(self, text: TemplatedText, holder: TextHolder) -> str:
        return await self.render_templated_text(text)


class InlineStorage:
    resource_manager = _InlineResourceManager()
    provider = None


class _App:
    storage = InlineStorage()


def template(reads: str, name: str = TEMPLATE) -> StateTemplateDocument:
    return StateTemplateDocument.model_validate(
        {
            "name": name,
            "reads": reads,
            "schema": {"type": "object", "properties": {"rows": {"type": "array", "items": {"type": "object"}}}},
            "template_jq": {"rows": {"purpose": "input", "jq": {"content": "[(.rows // [])[] | .id]"}}},
        }
    )


def binding(*, state: str = STATE.name, custom: str | None = None, templates: list[str] | None = None) -> StateBinding:
    attach: dict[str, Any] = {"state": state, "subject_expr": {"content": ".id"}, "templates": templates or []}
    if custom == "injection":
        attach["input_injections"] = [{"jq": {"content": "."}, "into": "x"}]
    elif custom == "update":
        attach["updates"] = [{"jq": {"content": "{n: 1}"}}]
    elif custom == "named":
        attach["input_injections"] = [{"template_jq": "rows", "into": "x"}]
    return StateBinding.model_validate({"states": [attach]})


def owned_by(owner: str) -> dict[str, Any]:
    """The archived ownership of a private schedule of ``owner``'s."""
    return {"owner": owner, "visibility": "private", "enabled": True, "shared_with": None}


class Stored:
    """The stored door bindings the validator reads, and how many times it read them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, bindings: list[tuple[BindingHolder, StateBinding]]) -> None:
        self.reads = 0
        self.bindings = bindings

        async def stored() -> list[tuple[BindingHolder, StateBinding]]:
            self.reads += 1
            return list(self.bindings)

        monkeypatch.setattr(attach_validators, "_stored_door_bindings", stored)


def readable_holders(monkeypatch: pytest.MonkeyPatch, readable: Callable[[str], bool]) -> None:
    """Have the acting caller read the holders whose name ``readable`` answers for, and no other."""

    async def names_in_reach(_owned_kind: str, names: Collection[str]) -> set[str]:
        return {name for name in names if readable(name)}

    monkeypatch.setattr(record_reach, "names_in_reach", names_in_reach)


async def every_tag(tags: Collection[str]) -> frozenset[str]:
    """The feature tags a caller who reads every feature reads."""
    return frozenset(tags)


@contextmanager
def guarded_service(monkeypatch: pytest.MonkeyPatch) -> Iterator[StatesService]:
    """A service over a fresh fake store, the platform attach validator registered, the app bound.

    The acting caller reads every holder; :func:`readable_holders` narrows it.
    """
    set_states_service_gate(monkeypatch, configured=True)
    readable_holders(monkeypatch, lambda _name: True)
    monkeypatch.setattr(feature_reach, "readable_feature_tags", every_tag)
    with tai42_app.bound(_App()):
        service = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
        service.register_attach_validator(attach_validators.refuse_custom_slots_on_programs_attach)
        yield service


def door_app(svc: StatesService) -> Any:
    """The binding door's app: the states facet over ``svc`` and the inline storage."""
    states = StatesFacet(SimpleNamespace(_states_service=svc))  # type: ignore[arg-type]
    return SimpleNamespace(states=states, storage=InlineStorage(), on_serving_loop=lambda: False)


def fake_store(svc: StatesService) -> FakeStatesStore:
    return svc._store  # type: ignore[return-value]  # the fake the service was built over
