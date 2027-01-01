"""What the writes of a publication take and refuse on a page kind, on a REAL Postgres.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Selected without them, it fails.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from tai42_kit.clients import client_ctx
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.operations import BadRequestError
from tai42_skeleton.operations.publications.create import create_publication
from tai42_skeleton.operations.publications.publish import publish_version
from tai42_skeleton.publications.kinds import register_page_kind, reset_page_kind_registry
from tai42_skeleton.versioning import store as versioning_store

from .._deployment_settings import set_public_base_url
from .._env_gated_tiers import require_real_pg
from .._fakes.caller_identity import bound_caller_identity, hold_keys_without_store
from .._platform_chains import apply_platform_chains
from .._store_sql import execute_store_sql, fetch_store_value
from ..ownership._acts_world import add_principal
from ._pages import PagesKind

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
async def pages(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PagesKind]:
    """The one page kind of a deployment that publishes; alice calls, and she and her publications go after the test."""
    require_real_pg("the publications' tables")
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    reset_all_settings()
    set_public_base_url(monkeypatch, "https://platform.example.com")
    await apply_platform_chains()
    await add_principal("alice")
    hold_keys_without_store(monkeypatch)
    reset_page_kind_registry()
    kind = PagesKind()
    register_page_kind(kind)
    with bound_caller_identity("alice"):
        yield kind
    reset_page_kind_registry()
    await execute_store_sql("DELETE FROM versioned_documents WHERE kind = 'publication'")
    await execute_store_sql("DELETE FROM access_control_policies WHERE user_id = 'alice'")
    await execute_store_sql("DELETE FROM access_control_principals WHERE user_id = 'alice'")


async def _publications() -> object:
    return await fetch_store_value("SELECT count(*) FROM versioned_documents WHERE kind = 'publication'")


async def test_a_create_takes_a_registered_page_kind_and_keeps_the_target_it_accepts(pages: PagesKind) -> None:
    await create_publication(name="my-page", kind="pages", target="one")

    assert pages.checked == [("one", "alice")]
    assert await fetch_store_value("SELECT target FROM publication_settings") == "one"


async def test_a_create_refuses_a_kind_no_plugin_registers() -> None:
    with pytest.raises(BadRequestError, match=r"^no such kind: polls; the kinds are files, app, pages$"):
        await create_publication(name="my-page", kind="polls")
    assert await _publications() == 0


async def test_a_target_the_kind_refuses_is_refused_in_its_words() -> None:
    with pytest.raises(BadRequestError, match=r"^no page of yours has the id two$"):
        await create_publication(name="my-page", kind="pages", target="two")
    assert await _publications() == 0


async def test_a_source_on_a_page_kind_is_refused() -> None:
    await create_publication(name="my-page", kind="pages", target="one")
    with pytest.raises(BadRequestError, match=r"^a pages publication takes no files; its content is its target$"):
        await publish_version(name="my-page", stored="notes.txt")


async def test_a_publish_that_is_not_live_is_refused_on_a_page_kind() -> None:
    await create_publication(name="my-page", kind="pages", target="one")
    with pytest.raises(BadRequestError, match=r"^a pages publication has nothing to stage$"):
        await publish_version(name="my-page", stored="notes.txt", live=False)
