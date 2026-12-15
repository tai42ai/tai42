"""The states-bound doubles the binding save tests share.

A ``StatesService`` over the in-memory ``FakeStatesStore`` with the platform attach validator
registered, the binding door's app over it, inline-rendering storage, and the stored door
bindings the validator reads, set per test.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states import StateBinding
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.template import TemplatedText

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.tools import programs_attach_guard
from tai42_skeleton.tools.programs_attach_guard import BindingHolder

from ..states.fake_service_store import _STATE, FakeStatesStore

TEMPLATE = "rows-view"
STATE = _STATE


class _InlineResourceManager:
    """Renders an inline program body verbatim; nothing below names a stored id."""

    epoch = 1
    generation = 0
    cache_enabled = True

    async def render_templated_text(self, text: TemplatedText, locale: str | None = None) -> str:
        assert text.content is not None
        return text.content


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


class Stored:
    """The stored door bindings the validator reads, and how many times it read them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, bindings: list[tuple[BindingHolder, StateBinding]]) -> None:
        self.reads = 0
        self.bindings = bindings

        async def stored() -> list[tuple[BindingHolder, StateBinding]]:
            self.reads += 1
            return list(self.bindings)

        monkeypatch.setattr(programs_attach_guard, "_stored_door_bindings", stored)


@contextmanager
def guarded_service(monkeypatch: pytest.MonkeyPatch) -> Iterator[StatesService]:
    """A service over a fresh fake store, the platform attach validator registered, the app bound."""
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    with tai42_app.bound(_App()):
        service = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
        service.register_attach_validator(programs_attach_guard.refuse_custom_slots_on_programs_attach)
        yield service


def door_app(svc: StatesService) -> Any:
    """The binding door's app: the states facet over ``svc`` and the inline storage."""
    return SimpleNamespace(states=StatesFacet(SimpleNamespace(_states_service=svc)), storage=InlineStorage())  # type: ignore[arg-type]


def fake_store(svc: StatesService) -> FakeStatesStore:
    return svc._store  # type: ignore[return-value]  # the fake the service was built over
