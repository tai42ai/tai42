"""The ask-less form sidecar kept under its schema hash."""

from __future__ import annotations

import pytest

from tai42_channel_whatsapp.flow_form_sidecar import CachedFlowForm, cache_flow_form, get_cached_flow_form

from .conftest import FakeRedis

pytestmark = pytest.mark.usefixtures("whatsapp_env")


async def test_notify_form_sidecar_round_trips_its_pages_option_fields_and_date_bounds(fake_redis: FakeRedis):
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    pages = [{"title": "T", "elements": [{"kind": "field", "name": "a"}], "kind": "input"}]
    await cache_flow_form("h1", schema, {"a": "a"}, pages, ["a"], {"a": ["minDate"]})
    assert list(fake_redis.store) == ["channel:whatsapp:flow-schema:h1"]
    assert await get_cached_flow_form("h1") == CachedFlowForm(
        schema=schema, names={"a": "a"}, pages=pages, option_fields=["a"], date_bounds={"a": ["minDate"]}
    )
