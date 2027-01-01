"""An end on a stack with no accounts provider: the last administrator's refused, and one with access control off.

Over ``ownership_no_accounts_stack``, whose one administrator is the seeded root principal and which restarts with
access control off:

- the root principal's own disable and its own removal, holding a session, a connection and a preset, are each
  refused by the last-admin guard, the session, the connection and the preset left as they were and no end
  recorded;
- with access control off the acting principal is ``deployment``, an administrator bound to receive an end: a
  disable and a removal of a principal holding a preset each pass the preset to ``deployment``, its record done and
  naming it the receiving administrator, the removal's choice to keep what the principal owns.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Literal

import pytest
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.principals import disable_principal, principal_row, remove_principal
from tai42_e2e.seeding import ROOT_OWNER_ID
from tai42_e2e.session_setup import opened, template
from tai42_e2e.session_store import stored_events_named, stored_state
from tai42_e2e.stack import TaiStack

from ._end_support import end_records, end_rows
from ._ownership_support import PRESETS, as_key, form_connection, seed_principal, slug

pytestmark = pytest.mark.needs(
    "kind:identity",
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
    ownership_no_accounts_stack: TaiStack, uniq: Callable[[str], str], act: EndAct
) -> None:
    stack = ownership_no_accounts_stack
    root = stack.api()
    session = await opened(root, await template(root, uniq))
    session_state = stored_state(stack, session)
    connection = await form_connection(root, "e2e-last-admin-token")
    try:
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
    finally:
        # The root holds one connection of the connector at a time; the next act's case forms its own.
        await root.delete(f"/api/connections/{connection}")


async def test_an_end_with_access_control_off_passes_what_it_holds_to_the_deployment(
    ownership_no_accounts_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_no_accounts_stack
    held: dict[EndAct, tuple[str, str]] = {}
    for act in _END_ACTS:
        holder = seed_principal(stack, uniq)
        preset = slug(uniq, f"deployment-received-{act}")
        await PRESETS.create(as_key(stack, holder), preset, None, {}, 200)
        held[act] = (holder.owner_id, preset)

    with _access_control_off(stack):
        await disable_principal(stack.api(), held["disabled"][0])
        await remove_principal(stack.api(), held["removed"][0], owned="keep")

        presets = await PRESETS.listed(stack.api())
        for act, (principal, preset) in held.items():
            assert presets[preset]["owner"] == DEPLOYMENT_PRINCIPAL, act
            (record,) = end_records(stack, principal)
            assert (record.kind, record.administrator, record.done) == (act, DEPLOYMENT_PRINCIPAL, True), record
