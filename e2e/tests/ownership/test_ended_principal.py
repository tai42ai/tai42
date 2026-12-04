"""The ended principal: a disable and a removal pass what it holds to the acting administrator.

Over ``owned_keys_stack`` (access control on): a service principal holding a private preset is
disabled through ``PUT /api/auth/principals/{user_id}`` by an administrator — the preset passes
to that administrator, who reads the one notification of the end — and the principal, enabled
again, reads who disabled it and what passed; a removal through ``DELETE`` passes the same; an
administrator principal disabling itself passes nothing.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for
from tai42_e2e.stack import TaiStack

from ._ownership_support import PRESETS, notifications_with_message, sign_in_person, slug

pytestmark = pytest.mark.needs("kind:identity", "kind:interactions", "kind:accounts", "setting:seeded-access-control")


async def _service_holding_a_preset(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[str, str, str, ApiClient]:
    root = stack.api(port=stack.port_a)
    display = uniq("svc")
    service = (
        await root.post("/api/auth/principals", json={"kind": "service", "display_name": display, "role": "editor"})
    )["user_id"]
    key = root.with_token((await mint_key_for(root, uniq, service))[1])
    name = slug(uniq, "held")
    await PRESETS.create(key, name, None, {}, 200)
    return service, display, name, key


@pytest.mark.parametrize("act", ["disabled", "removed"])
async def test_an_ended_service_principal_s_preset_passes_to_the_acting_administrator(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str], act: str
) -> None:
    stack = owned_keys_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    service, display, name, _ = await _service_holding_a_preset(stack, uniq)

    if act == "disabled":
        await admin.key.put(f"/api/auth/principals/{service}", json={"disabled": True})
    else:
        await admin.key.delete(f"/api/auth/principals/{service}")

    assert (await PRESETS.listed(admin.key))[name]["owner"] == admin.principal
    told = f"{display}'s account was {act}. Passed to you: 1 presets ({name})."
    assert len(await notifications_with_message(admin.account, told)) == 1


async def test_a_re_enabled_principal_reads_who_disabled_it_and_what_passed(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = owned_keys_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    service, display, name, _ = await _service_holding_a_preset(stack, uniq)
    await admin.key.put(f"/api/auth/principals/{service}", json={"disabled": True})
    await admin.key.put(f"/api/auth/principals/{service}", json={"disabled": False})
    root = stack.api(port=stack.port_a)
    key = root.with_token((await mint_key_for(root, uniq, service))[1])

    listing = (await key.get("/api/notifications"))["notifications"]
    texts = [record["message"] for record in listing if record["message"].endswith(f"1 presets ({name}).")]
    assert len(texts) == 1
    assert f"disabled {display}'s account at " in texts[0]


async def test_an_administrator_disabling_their_own_principal_passes_nothing(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = owned_keys_stack
    await sign_in_person(stack, uniq, role="admin")
    root = stack.api(port=stack.port_a)
    own = (
        await root.post("/api/auth/principals", json={"kind": "service", "display_name": uniq("svc"), "role": "admin"})
    )["user_id"]
    key = root.with_token((await mint_key_for(root, uniq, own, scopes=["*"]))[1])
    name = slug(uniq, "own")
    await PRESETS.create(key, name, None, {}, 200)

    await key.put(f"/api/auth/principals/{own}", json={"disabled": True})

    view = await root.get(f"/api/ownership/team-things?owner={own}&kind=presets")
    assert {"name": name, "kind": "presets", "owner": own, "enabled": True} in view["items"]
