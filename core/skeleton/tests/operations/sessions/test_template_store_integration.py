"""A REAL Postgres exercise of the agent templates' store view: a version's stored body, its ownership, the reads.

OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from typing import LiteralString

import pytest
from tai42_contract.sessions import AgentTemplateBody, AgentTemplateOwnership
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import apply_migrations, component_store_settings
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.db import SKELETON_COMPONENT, skeleton_entry
from tai42_skeleton.operations.sessions.template_store import AgentTemplateStore, agent_template_store

pytestmark = pytest.mark.integration

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"


async def _exec(sql: LiteralString, params: tuple = ()) -> None:
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        await conn.execute(sql, params)


@pytest.fixture
async def store() -> AsyncIterator[tuple[AgentTemplateStore, str]]:
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(
            f"real-Postgres template store test is opt-in: set {_OPT_IN_ENV}=1 and point the "
            "TAI_DATABASE_DEFAULT_PG_* env at a live Postgres to run it"
        )
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    token = uuid.uuid4().hex[:12]
    yield agent_template_store(), token
    await _exec(
        "DELETE FROM versioned_document_versions WHERE document_id IN "
        "(SELECT id FROM versioned_documents WHERE kind = 'agent' AND name LIKE %s)",
        (f"%{token}%",),
    )
    await _exec("DELETE FROM versioned_documents WHERE kind = 'agent' AND name LIKE %s", (f"%{token}%",))
    await release_loop_bound_resources()


async def test_a_version_stores_the_fields_it_was_given_and_reads_back_whole(
    store: tuple[AgentTemplateStore, str],
) -> None:
    templates, token = store
    name = f"tpl-{token}"
    body = AgentTemplateBody(kind="neutral", instructions="be brief", tools=["docs_*"], kind_settings={"depth": 2})
    await templates.create(name, body, AgentTemplateOwnership(owner="p-1"))
    (version,) = await templates.versions(name)
    assert "network" not in version.body
    assert version.body["tools"] == ["docs_*"]
    assert await templates.active(name) == (1, body)
    assert (await templates.ownership(name)).owner == "p-1"


async def test_the_one_list_s_two_reads_answer_every_template(store: tuple[AgentTemplateStore, str]) -> None:
    templates, token = store
    names = [f"tpl-{token}-a", f"tpl-{token}-b"]
    for name in names:
        await templates.create(
            name, AgentTemplateBody(kind="neutral", instructions=""), AgentTemplateOwnership(owner="p-2")
        )
    await templates.save_version(names[0], AgentTemplateBody(kind="other", instructions="second"))
    await templates.rollback(names[0], 1)
    newest = await templates.list_newest()
    assert (newest[names[0]][0], newest[names[0]][1].kind) == (2, "other")
    assert newest[names[1]][0] == 1
    owners = dict(await templates.list_ownership())
    assert {owners[name].owner for name in names} == {"p-2"}


async def test_the_count_is_the_owners_templates_alone(store: tuple[AgentTemplateStore, str]) -> None:
    templates, token = store
    owner, other = f"p-{token}-1", f"p-{token}-2"
    for name, by in [("a", owner), ("b", owner), ("c", other)]:
        await templates.create(
            f"tpl-{token}-{name}", AgentTemplateBody(kind="neutral", instructions=""), AgentTemplateOwnership(owner=by)
        )
    await templates.save_version(f"tpl-{token}-a", AgentTemplateBody(kind="neutral", instructions="second"))
    await templates.soft_delete(f"tpl-{token}-b")
    assert await templates.count_owned([owner]) == 1
    assert await templates.count_owned([owner, other]) == 2
    assert await templates.count_owned([]) == 0
