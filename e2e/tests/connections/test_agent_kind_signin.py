"""A kind's sign-in connector on the kinds listing: the fake kind with a connector names the connector its item ships
as its sign-in; the fake kind ships none."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.manifests import build_fake_kinds_stack
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import FAKE_KIND, SIGNIN_CONNECTOR, SIGNIN_KIND


@pytest.mark.needs("process", "setting:agent-kind:e2e-signin-kind")
async def test_the_kinds_listing_names_a_kind_s_sign_in_connector_and_null_for_none(
    fresh_stack: Callable[..., TaiStack],
) -> None:
    stack = fresh_stack(build_fake_kinds_stack)
    listing = await stack.api().get("/api/agent-kinds")
    by_name = {row["name"]: row["signin_connector"] for row in listing["items"]}
    assert by_name == {FAKE_KIND: None, SIGNIN_KIND: SIGNIN_CONNECTOR}
