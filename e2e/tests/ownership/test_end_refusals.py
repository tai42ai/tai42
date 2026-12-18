"""The last administrator's end, refused before anything changes, and an end with access control off.

- over its own ``ownership_stack``, whose one administrator is the seeded root principal, the root principal's own
  disable and its own removal, holding a session, a connection and a preset, are each refused by the last-admin
  guard, the session, the connection and the preset left as they were and no end recorded;
- over its own ``access_controlled_doors_stack``, which registers no accounts provider and so restarts with access
  control off, the acting principal is then ``deployment``, the administrator who receives: a disable of a principal
  holding a preset is done and passes the preset to ``deployment``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Literal

import pytest
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.principals import disable_principal, principal_row, remove_principal
from tai42_e2e.seeding import ROOT_OWNER_ID
from tai42_e2e.session_driving import opened, stored_events_named, stored_state, template
from tai42_e2e.stack import TaiStack

from ._end_support import end_rows
from ._ownership_support import PRESETS, as_key, form_connection, seed_principal, slug

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts",
    "setting:seeded-access-control",
    "setting:agent-kind:e2e-fake-kind",
    "process:restart",
    "mutable",
)

EndAct = Literal["disabled", "removed"]
_END_ACTS: tuple[EndAct, ...] = ("disabled", "removed")

#: The last-admin guard's refusal as the principals door answers it.
_LAST_ADMIN_REFUSED = "the last enabled admin principal cannot be demoted, disabled or deleted"

_ACCESS_CONTROL_SETTING = "ACCESS_CONTROL_ENABLE"


async def _end_refused(api: ApiClient, principal: str, act: EndAct) -> Any:
    if act == "disabled":
        return await disable_principal(api, principal, expect=409)
    return await remove_principal(api, principal, expect=409)


@contextmanager
def _access_control_off(stack: TaiStack) -> Iterator[None]:
    """The deployment restarted with access control off, and restarted with its own setting after."""
    setting = stack.config.env[_ACCESS_CONTROL_SETTING]
    stack.restart_with_env({_ACCESS_CONTROL_SETTING: "false"})
    try:
        yield
    finally:
        stack.restart_with_env({_ACCESS_CONTROL_SETTING: setting})


@pytest.mark.parametrize("act", _END_ACTS)
async def test_the_last_administrator_s_own_end_is_refused_with_what_it_holds_untouched(
    ownership_stack: TaiStack, uniq: Callable[[str], str], act: EndAct
) -> None:
    stack = ownership_stack
    root = stack.api()
    session = await opened(root, await template(root, uniq))
    session_state = stored_state(stack, session)
    connection = await form_connection(root, "e2e-last-admin-token")
    preset = slug(uniq, "last-admin-preset")
    await PRESETS.create(root, preset, None, {}, 200)

    refused = await _end_refused(root, ROOT_OWNER_ID, act)

    assert refused["error"] == _LAST_ADMIN_REFUSED, refused
    assert (await principal_row(root, ROOT_OWNER_ID))["disabled"] is False
    assert stored_state(stack, session) == session_state
    assert stored_events_named(stack, session, "session.expired") == []
    kept = await root.get(f"/api/connections/{connection}")
    assert (kept["owner"], kept["state"]) == (ROOT_OWNER_ID, "connected"), kept
    assert (await PRESETS.listed(root))[preset]["owner"] == ROOT_OWNER_ID
    assert end_rows(stack, ROOT_OWNER_ID) == []


async def test_an_end_with_access_control_off_passes_what_it_holds_to_the_deployment(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    holder = seed_principal(stack, uniq)
    preset = slug(uniq, "deployment-received-preset")
    await PRESETS.create(as_key(stack, holder), preset, None, {}, 200)

    with _access_control_off(stack):
        api = stack.api()
        await disable_principal(api, holder.owner_id)
        assert (await principal_row(api, holder.owner_id))["disabled"] is True
        assert (await PRESETS.listed(api))[preset]["owner"] == DEPLOYMENT_PRINCIPAL
