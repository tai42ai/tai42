"""A kind's sign-in connector on the kinds listing, and the two registration refusals its declaration may meet.

The fake kind with a connector names the connector its item ships as its sign-in; the fake kind
ships none. A kind naming its fall-back setting among its credential settings, and one naming a
connector its item does not ship, fail their registration: the import of the item's module, so the
boot aborts naming the package and the reason.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.manifests import build_doubled_kind_stack, build_fake_kinds_stack, build_unshipped_kind_stack
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import (
    DOUBLED_KIND,
    DOUBLED_KIND_MODULE,
    DOUBLED_SETTING,
    FAKE_KIND,
    SIGNIN_CONNECTOR,
    SIGNIN_KIND,
    UNSHIPPED_KIND,
    UNSHIPPED_KIND_MODULE,
)


@pytest.mark.needs("process", "setting:agent-kind:e2e-signin-kind")
async def test_the_kinds_listing_names_a_kind_s_sign_in_connector_and_null_for_none(
    fresh_stack: Callable[..., TaiStack],
) -> None:
    stack = fresh_stack(build_fake_kinds_stack)
    listing = await stack.api().get("/api/agent-kinds")
    by_name = {row["name"]: row["signin_connector"] for row in listing["items"]}
    assert by_name == {FAKE_KIND: None, SIGNIN_KIND: SIGNIN_CONNECTOR}


@pytest.mark.needs("no-stack", "process", "setting:agent-kind:e2e-doubled-kind")
async def test_a_kind_naming_its_fallback_among_its_credential_settings_aborts_the_boot(
    fresh_stack: Callable[..., TaiStack],
) -> None:
    refusal = f"agent kind {DOUBLED_KIND}: {DOUBLED_SETTING} is both a credential setting and its sign-in fall-back"
    with pytest.raises(RuntimeError) as aborted:
        fresh_stack(build_doubled_kind_stack)
    assert DOUBLED_KIND_MODULE in str(aborted.value)
    assert refusal in str(aborted.value)


@pytest.mark.needs("no-stack", "process", "setting:agent-kind:e2e-unshipped-kind")
async def test_a_kind_naming_a_connector_its_item_does_not_ship_aborts_the_boot(
    fresh_stack: Callable[..., TaiStack],
) -> None:
    refusal = f"agent kind {UNSHIPPED_KIND}: signin_connector {SIGNIN_CONNECTOR} names no connector its item ships"
    with pytest.raises(RuntimeError) as aborted:
        fresh_stack(build_unshipped_kind_stack)
    assert UNSHIPPED_KIND_MODULE in str(aborted.value)
    assert refusal in str(aborted.value)
