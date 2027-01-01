"""A page-less form kept in the platform's Postgres and drawn: its fields stand in the order its schema writes them.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest
from tai42_contract.presets.models import PresetBody
from tai42_contract.states.models import CompletedOrigin, StateSubject
from tai42_kit.clients import client_ctx
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.conversations.reply_texts import resolved_reply_texts
from tai42_skeleton.routers.interactions.form_render import _render_form_page
from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store import PostgresStatesStore
from tai42_skeleton.versioning.store import PostgresVersionedStore

from ..._env_gated_tiers import require_real_pg
from ..._platform_chains import apply_platform_chains
from ..._written_order import DOCUMENT, FORM, FORM_FIELDS
from ...states.owned_rows import STATE_OWNERSHIP

pytestmark = pytest.mark.integration


@pytest.fixture
async def name(monkeypatch: pytest.MonkeyPatch) -> str:
    """A name of this test's own, over the real skeleton and states tables."""
    require_real_pg("a json column's member order")
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    reset_all_settings()
    await apply_platform_chains()
    return f"form_{uuid.uuid4().hex[:12]}"


def _drawn_fields(schema: Any) -> list[str]:
    return list(
        dict.fromkeys(
            re.findall(r'data-field="([^"]+)"', _render_form_page({"schema": schema}, resolved_reply_texts(None, ())))
        )
    )


async def test_a_form_in_a_presets_arguments_draws_as_written(name: str) -> None:
    store = PostgresVersionedStore()
    preset = PresetBody(base_tool="ask", description="", fixed_kwargs={"schema": FORM, "text": "?"})
    await store.create("preset", name, preset.model_dump(mode="json"))
    try:
        active = await store.get_active_version_and_body("preset", name)
        assert _drawn_fields(PresetBody.model_validate(active.body).fixed_kwargs["schema"]) == FORM_FIELDS
    finally:
        await store.delete("preset", name)


async def test_a_form_in_a_records_member_draws_as_written(name: str) -> None:
    async def admit(subject_kinds: list[str], canonical: StateSubject) -> None:
        """Every subject is admitted."""

    store = PostgresStatesStore()
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
    await store.upsert_declaration(name, "", {"type": "object"}, ["thread"], "thread", None, ownership=STATE_OWNERSHIP)
    try:
        await store.replace(
            name,
            subject,
            DOCUMENT,
            origin=CompletedOrigin(door="api:tools"),
            catalog=CatalogSnapshot(store),
            validate_subject_in_txn=admit,
        )
        data = (await store.read_record_view(name, subject))["data"]
        assert data is not None
        assert _drawn_fields(data["schema"]) == FORM_FIELDS
    finally:
        await store.delete_declaration(name)
