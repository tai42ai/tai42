"""The administrator's existence view of the team things and its transfer, disable and enable.

Over ``owned_keys_stack`` (access control on, the Postgres accounts provider): a member's private
preset is listed in an administrator's view and in no member's; the administrator transfers it,
the former owner reading the transfer in its feed and the record its receiver's; the disable and
the enable write the record's ``enabled``; a member's every act is refused ``403``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack

from ._ownership_support import PRESETS, SignedInPerson, notifications_with_message, sign_in_person, slug

pytestmark = pytest.mark.needs("kind:identity", "kind:interactions", "kind:accounts", "setting:seeded-access-control")

_VIEW = "/api/ownership/team-things"


async def _private_preset(uniq: Callable[[str], str], maker: SignedInPerson) -> str:
    name = slug(uniq, "kept")
    await PRESETS.create(maker.key, name, None, {}, 200)
    return name


async def _display_name(root: ApiClient, principal: str) -> str:
    rows = await root.get("/api/auth/principals")
    return next(row["display_name"] for row in rows if row["user_id"] == principal)


async def test_a_member_s_private_preset_is_in_the_administrator_s_view_and_no_member_s(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = owned_keys_stack
    maker = await sign_in_person(stack, uniq, role="editor")
    admin = await sign_in_person(stack, uniq, role="admin")
    name = await _private_preset(uniq, maker)

    page = await admin.key.get(f"{_VIEW}?owner={maker.principal}&kind=presets")
    assert {"name": name, "kind": "presets", "owner": maker.principal, "enabled": True} in page["items"]

    await maker.key.get(_VIEW, expect=403)


async def test_a_transfer_makes_the_preset_the_receiver_s_and_tells_its_former_owner(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = owned_keys_stack
    maker = await sign_in_person(stack, uniq, role="editor")
    admin = await sign_in_person(stack, uniq, role="admin")
    name = await _private_preset(uniq, maker)

    moved: dict[str, Any] = await admin.key.post(f"{_VIEW}/presets/{name}/transfer", json={})

    assert (moved["owner"], moved["transferred_by"]) == (admin.principal, admin.principal)
    assert (await PRESETS.listed(admin.key))[name]["owner"] == admin.principal
    assert name not in await PRESETS.listed(maker.key)
    root = stack.api(port=stack.port_a)
    by = await _display_name(root, admin.principal)
    told = f"{by} transferred your preset {name} to {by} at {moved['transferred_at']}."
    assert len(await notifications_with_message(maker.account, told)) == 1


async def test_a_transfer_to_a_receiver_who_is_no_person_s_is_refused(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = owned_keys_stack
    maker = await sign_in_person(stack, uniq, role="editor")
    admin = await sign_in_person(stack, uniq, role="admin")
    name = await _private_preset(uniq, maker)
    service = await stack.api(port=stack.port_a).post(
        "/api/auth/principals", json={"kind": "service", "display_name": uniq("svc"), "role": "editor"}
    )

    await admin.key.post(f"{_VIEW}/presets/{name}/transfer", json={"to": service["user_id"]}, expect=400)
    assert name in await PRESETS.listed(maker.key)


async def test_the_disable_and_the_enable_write_the_record_s_enabled(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = owned_keys_stack
    maker = await sign_in_person(stack, uniq, role="editor")
    admin = await sign_in_person(stack, uniq, role="admin")
    name = await _private_preset(uniq, maker)

    disabled = await admin.key.post(f"{_VIEW}/presets/{name}/disable")
    assert disabled == {"name": name, "kind": "presets", "owner": maker.principal, "enabled": False}
    assert (await PRESETS.listed(maker.key))[name]["enabled"] is False

    enabled = await admin.key.post(f"{_VIEW}/presets/{name}/enable")
    assert enabled["enabled"] is True


async def test_a_member_s_every_act_is_refused(owned_keys_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    stack = owned_keys_stack
    maker = await sign_in_person(stack, uniq, role="editor")
    other = await sign_in_person(stack, uniq, role="editor")
    name = await _private_preset(uniq, maker)

    for act in ("transfer", "disable", "enable"):
        await other.key.post(f"{_VIEW}/presets/{name}/{act}", json={}, expect=403)
    assert (await PRESETS.listed(maker.key))[name]["owner"] == maker.principal
