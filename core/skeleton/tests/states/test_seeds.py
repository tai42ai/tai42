"""The state-template seed registry and the seed applier — the template-side twin of the preset
applier — driven with an in-memory fake store (no live database)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.states.models import StateTemplateDocument
from tai42_kit.states.templates import validate_template

from tai42_skeleton.states.seeds import StateTemplateSeedRegistry, apply_template_seeds
from tai42_skeleton.states.service.templates import TemplateWrite
from tai42_skeleton.states.store.store import PostgresStatesStore

from .._fakes.jq_owner_views import serve_owner_views


class _FakeSeedStore(PostgresStatesStore):
    """Records template upserts; ``present`` names read back as already stored."""

    def __init__(self, *, present: set[str] | None = None) -> None:
        self.present = present or set()
        self.upserts: list[tuple[str, dict[str, Any], str | None]] = []

    @asynccontextmanager
    async def attached_template_write(
        self, names: Collection[str], *, declarations: Collection[str] = ()
    ) -> AsyncIterator[Any]:
        self.writing = list(names)
        yield object()

    async def get_template(self, name: str):
        return {"name": name} if name in self.present else None

    async def upsert_template(
        self,
        name: str,
        body: dict[str, Any],
        shipped_hash: str | None,
        *,
        programs: Mapping[str, str],
        jq_source,
        ownership,
        conn: object = None,
    ) -> int:
        assert self.writing == [name]
        self.upserts.append((name, body, shipped_hash))
        self.present.add(name)
        return len(self.upserts)


async def _dump(doc: StateTemplateDocument) -> TemplateWrite:
    """A pass-through ``prepare``: the seed's own dump (the service's validated write is tested on the service)."""
    body = doc.model_dump(by_alias=True, exclude_none=True)
    return TemplateWrite(validate_template({**body, "schema": {"type": "object"}}), body, {})


def test_registry_registers_and_lists() -> None:
    reg = StateTemplateSeedRegistry()
    a = StateTemplateDocument(name="a")
    b = StateTemplateDocument(name="b")
    reg.register(a)
    reg.register(b)
    assert {d.name for d in reg.seeds()} == {"a", "b"}


def test_registry_refuses_duplicate_name() -> None:
    reg = StateTemplateSeedRegistry()
    reg.register(StateTemplateDocument(name="a"))
    with pytest.raises(ValueError, match="already registered"):
        reg.register(StateTemplateDocument(name="a"))


def test_registry_reset_clears() -> None:
    reg = StateTemplateSeedRegistry()
    reg.register(StateTemplateDocument(name="a"))
    reg.reset()
    assert reg.seeds() == []


async def test_a_seed_s_programs_compose_in_the_deployment_s_view_and_a_present_one_s_in_none() -> None:
    asked = serve_owner_views()
    seeds = [StateTemplateDocument(name="held"), StateTemplateDocument(name="shipped")]
    await apply_template_seeds(_FakeSeedStore(present={"held"}), seeds=seeds, prepare=_dump)
    assert asked == ["deployment"]


async def test_apply_seeds_creates_absent_and_stamps_hash() -> None:
    store = _FakeSeedStore()
    doc = StateTemplateDocument(name="shipped")
    await apply_template_seeds(store, seeds=[doc], prepare=_dump)
    assert len(store.upserts) == 1
    name, body, shipped_hash = store.upserts[0]
    assert name == "shipped"
    assert body["name"] == "shipped"
    assert isinstance(shipped_hash, str)
    assert len(shipped_hash) == 64  # a sha256 hex digest


async def test_apply_seeds_leaves_present_untouched() -> None:
    store = _FakeSeedStore(present={"already"})
    await apply_template_seeds(store, seeds=[StateTemplateDocument(name="already")], prepare=_dump)
    assert store.upserts == []  # idempotent — a present name is skipped


async def test_apply_seeds_hash_is_content_stable() -> None:
    doc = StateTemplateDocument(name="m")
    s1, s2 = _FakeSeedStore(), _FakeSeedStore()
    await apply_template_seeds(s1, seeds=[doc], prepare=_dump)
    await apply_template_seeds(s2, seeds=[doc], prepare=_dump)
    assert s1.upserts[0][2] == s2.upserts[0][2]  # the same body hashes identically
