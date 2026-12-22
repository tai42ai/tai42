"""A kept listing on real Postgres: a tool's input schema reads back in the order the server listed it, and a listing
whose text is refused replaces nothing.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, it fails.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import mcp.types
import pytest
from tai42_kit.db import apply_migrations
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.store.listing_store import forget_kept_listings, keep_listing, read_kept_listing
from tai42_skeleton.db import skeleton_entry

from .._env_gated_tiers import require_real_pg
from .._refused_text import each_refused_text
from .._written_order import FORM, written

pytestmark = pytest.mark.integration


@pytest.fixture
async def title() -> AsyncIterator[str]:
    require_real_pg("a json column's member order")
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    title = f"entry_{uuid.uuid4().hex[:12]}"
    yield title
    await forget_kept_listings([title])


async def test_a_kept_tools_input_schema_reads_back_as_listed(title: str) -> None:
    await keep_listing(title, "connector", [mcp.types.Tool(name="ask", inputSchema=FORM)])
    kept = await read_kept_listing(title)
    assert kept is not None
    assert [written(tool.inputSchema) for tool in kept.tools] == [written(FORM)]


@each_refused_text
async def test_a_listing_whose_text_is_refused_leaves_the_one_kept_before(
    title: str, text: str, refusal: type[Exception]
) -> None:
    await keep_listing(title, "connector", [mcp.types.Tool(name="ask", inputSchema=FORM)])
    before = await read_kept_listing(title)
    with pytest.raises(refusal):
        await keep_listing(title, "connector", [mcp.types.Tool(name="ask", description=text, inputSchema=FORM)])
    assert await read_kept_listing(title) == before
