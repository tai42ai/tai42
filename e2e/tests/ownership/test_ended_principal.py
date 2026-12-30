"""An ended principal: a disable and a removal each work on what the principal holds, under one record.

Over ``ownership_stack`` (access control on, the ownership completer every ``OWNERSHIP_COMPLETE_INTERVAL_SECONDS``),
an administrator ends a principal through the principals door, the member actions or by its own act:

- its sessions expire with ``cause: "account_ended"`` — a turn in flight stopped by the act's ``expire`` —, its
  private connections are revoked (a removal's sessions and connections going with the account), its team things of
  every registered kind, the plugin's board among them, pass to the acting administrator, who reads one notification
  naming each;
- a passed record that fires later fails its fire, for it names no key, until its new owner names one of theirs;
- a passed shared connection stays the deployment's shared one beside the receiving administrator's own private one
  of its connector: the receiver's turns are handed their own, a principal holding none the shared one;
- a removal removes the plugin's personal records through the registration and names them;
- a removal of a principal owning a team thing is refused until it says keep or delete, nothing ended; kept, its
  team things pass as a disable's do, and deleted, the plugin's board is gone, passed to nobody, and named among
  what went with the account;
- the agents under an owned sandbox profile are told before the removal, by name where the administrator may read them
  and counted where not; each stands after it, and its next session is made from the profile kept, or refused for the
  one deleted;
- a state, a state template and a jq library file follow the same choice: kept, each passes with what is stored under
  it; deleted, the end's reading names what others use of each before the choice, a holder out of the administrator's
  reach as a count, the deletion waits for none of those holders, and each use left behind is refused;
- the connectors whose code reads an owned variable are told before the removal the same way, and name it after it;
- a service principal's removal through ``DELETE /api/auth/principals/{user_id}`` and a member's end through the
  member actions are the same act;
- a member removed through the member actions takes its limits override with it: ``/api/limits`` no longer finds it;
- an administrator removing their own principal with things held is refused, and disabling it passes nothing;
- a repeated disable writes no second record, and a removal after a disable names nothing the disable did;
- an invite of an email already registered rolls back the principal it created: no record, no notification;
- a removal whose worker died after its connections step, the vendor refusing the revocation, is completed by the
  ownership completer from its record's tally, the notification naming the revoked connection and the vendor's
  ``failed`` answer once;
- an OAuth reconnect whose callback completes after its owner's disable is refused as the owner's ended standing, the
  connection the end revoked staying revoked and the grant the callback brought revoked at the vendor.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
import pytest
from tai42_contract.accounts import OwnedChoice
from tai42_contract.connectors.types import CustomConnectorRecord, NoCredential
from tai42_skeleton.connectors.custom.store import create_custom_connector, delete_custom_connector

from tai42_e2e import wait_absent_async, wait_for_async
from tai42_e2e.connections import authorize, complete
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.jq_library import JQ_LIBRARY_FILES_PATH, jq_library_files, put_jq_library
from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import OWNERSHIP_COMPLETE_INTERVAL_SECONDS
from tai42_e2e.member_admin import (
    handle_for_user,
    invite_member,
    invoke_raw,
    remove_member_raw,
    resolve_invite_action_key,
    update_member,
)
from tai42_e2e.notifications_feed import end_told
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.principals import (
    PRINCIPALS_PATH,
    create_principal,
    disable_principal,
    display_name_of,
    enable_principal,
    remove_principal,
)
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_log import event
from tai42_e2e.session_rows import turn_row_connections
from tai42_e2e.session_setup import REPORT_CREDENTIALS, credentials_handed, opened, person, template
from tai42_e2e.session_store import stored_expiry
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres, connect_stack_postgres_async
from tai42_e2e.team_things import out_of_reach, team_things_rows
from tai42_e2e_kinds.names import SIGNIN_KIND

from ._end_support import (
    end_held_at_its_pass,
    end_records,
    end_rows,
    session_removed,
    signed_in_connection,
    signin_vendor_app,
)
from ._ownership_support import (
    HOOKS,
    JQ_LIBRARY_FILES,
    PRESETS,
    SANDBOX_PROFILES,
    STATE_TEMPLATES,
    STATES,
    VARIABLES,
    as_key,
    create_owned,
    create_plugin_record,
    form_connection,
    make_owned,
    notifications_with_message,
    plugin_records_listed,
    seed_principal,
    sign_in_person,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:interactions",
    "kind:accounts",
    "kind:versioning",
    "setting:seeded-access-control",
    "setting:agent-kind:e2e-fake-kind",
    "probe-tools",
)

EndAct = Literal["disabled", "removed"]

#: The completer takes an owed act within one interval; the wait allows two and the reads around them.
_COMPLETER_DEADLINE = 2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS + 15.0


@dataclass(frozen=True)
class Holdings:
    """What a principal holds before its end: a session with a turn in flight, a private connection, a preset, a
    hook that fires later, the plugin's board and notebook."""

    session: str
    connection: str
    preset: str
    hook: str
    board: str
    notebook: str


async def _holding_everything(stack: TaiStack, uniq: Callable[[str], str], holder: SeededKey) -> Holdings:
    api = as_key(stack, holder)
    agent = await template(api, uniq, kind_settings={"hold": True})
    session = await opened(api, agent)
    await api.post(f"/api/sessions/{session}/input", json={"text": "hold"})
    await event(api, session, "turn.started")
    connection = await form_connection(api, "e2e-ended-token")
    preset, hook = slug(uniq, "held-preset"), slug(uniq, "held-hook")
    await create_owned(stack, PRESETS, holder, preset)
    await create_owned(stack, HOOKS, holder, hook)
    board, notebook = slug(uniq, "held-board"), slug(uniq, "held-notebook")
    await create_plugin_record(stack, holder.token, "board", board)
    await create_plugin_record(stack, holder.token, "notebook", notebook)
    return Holdings(session, connection, preset, hook, board, notebook)


async def _end(api: ApiClient, principal: str, act: EndAct) -> None:
    if act == "disabled":
        await disable_principal(api, principal)
    else:
        await remove_principal(api, principal, owned="keep")


@pytest.mark.parametrize("act", ["disabled", "removed"])
async def test_an_end_expires_revokes_passes_and_tells_the_acting_administrator(
    ownership_stack: TaiStack, uniq: Callable[[str], str], act: EndAct
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    held = await _holding_everything(stack, uniq, holder)
    ended_name = await display_name_of(stack.api(), holder.owner_id)

    await _end(admin.key, holder.owner_id, act)

    if act == "removed":
        await session_removed(stack, held.session)
    else:
        assert (await stored_expiry(stack, held.session))["cause"] == "account_ended"
    assert (await PRESETS.listed(admin.key))[held.preset]["owner"] == admin.principal
    assert (await HOOKS.listed(admin.key))[held.hook]["owner"] == admin.principal
    assert (await plugin_records_listed(stack, admin.token, "board"))[held.board]["owner"] == admin.principal
    message = await end_told(admin.account, ended_name, act, deadline=_COMPLETER_DEADLINE)
    assert "Expired: 1 sessions." in message, message
    assert f"Revoked: 1 connections ({held.connection})." in message, message
    passed = message.split("Passed to you: ", 1)[1]
    for counted in ("1 presets", "1 hooks", "1 boards", held.preset, held.hook, held.board):
        assert counted in passed, message
    assert held.notebook not in passed, message
    assert f"Need a key of yours to run as: {held.hook} " in message, message
    if act == "removed":
        assert "Removed with the account: " in message, message
        went = message.split("Removed with the account: ", 1)[1]
        for gone in (
            f"1 sessions ({held.session})",
            f"1 connections ({held.connection})",
            f"1 notebooks ({held.notebook})",
        ):
            assert gone in went, message
    else:
        assert "Removed with the account" not in message, message
    assert end_rows(stack, holder.owner_id) == [(act, True)]


async def test_a_passed_hook_fails_its_fire_until_its_new_owner_re_keys_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    hook = slug(uniq, "passed-hook")
    await create_owned(stack, HOOKS, holder, hook)
    public = ApiClient(stack.origin())

    await disable_principal(admin.key, holder.owner_id)

    refused = await public.request_raw("POST", f"/universal_webhook/{hook}", json={})
    assert refused.status_code == 503, refused.text
    assert refused.json() == {
        "status": "rejected",
        "topic": hook,
        "error": "the hook door's identity cannot be bound: it names no key",
    }, refused.text
    await HOOKS.create(admin.key, hook, admin.key_id, {}, 200)
    fired = await public.request_raw("POST", f"/universal_webhook/{hook}", json={})
    assert fired.status_code == 200, fired.text


async def _connections_handed(api: ApiClient, uniq: Callable[[str], str]) -> list[dict[str, Any]]:
    """The connections a turn of a sign-in kind's session ``api``'s principal opens is handed, as its run row names."""
    agent = await template(api, uniq, kind=SIGNIN_KIND, kind_settings=REPORT_CREDENTIALS)
    session_id, _handed = await credentials_handed(api, agent)
    return await turn_row_connections(api, session_id)


@pytest.mark.needs("setting:agent-kind:e2e-signin-kind")
async def test_a_passed_shared_connection_stays_shared_beside_the_receiver_s_own_private_one(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    receiver = await sign_in_person(stack, uniq, role="admin")
    ended = await sign_in_person(stack, uniq, role="admin")
    shared = await form_connection(ended.key, "e2e-passed-shared-token")
    await ended.account.post(f"/api/connections/{shared}/share", json={"with": "*"})
    own = await form_connection(receiver.key, "e2e-receiver-own-token")
    ended_name = await display_name_of(stack.api(), ended.principal)
    try:
        await update_member(receiver.account, await handle_for_user(receiver.account, ended.principal), disabled=True)

        passed = await receiver.key.get(f"/api/connections/{shared}")
        assert (passed["owner"], passed["visibility"], passed["state"]) == (receiver.principal, "shared", "connected")
        kept = await receiver.key.get(f"/api/connections/{own}")
        assert (kept["owner"], kept["visibility"], kept["state"]) == (receiver.principal, "private", "connected")
        message = await end_told(receiver.account, ended_name, "disabled", deadline=_COMPLETER_DEADLINE)
        assert f"1 connections ({shared})" in message.split("Passed to you: ", 1)[1], message
        assert await _connections_handed(receiver.key, uniq) == [{"connection_id": own, "shared": False}]
        assert await _connections_handed(person(stack, uniq), uniq) == [{"connection_id": shared, "shared": True}]
    finally:
        await receiver.key.delete(f"/api/connections/{shared}")


async def test_a_service_principal_s_removal_through_the_principals_door_passes_its_things(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    service, display = await create_principal(root, uniq, kind="service")
    key = root.with_token((await mint_key_for(root, uniq, service))[1])
    name = slug(uniq, "service-preset")
    await PRESETS.create(key, name, None, {}, 200)

    await remove_principal(admin.key, service, owned="keep")

    assert (await PRESETS.listed(admin.key))[name]["owner"] == admin.principal
    told = f"{display}'s account was removed. Passed to you: 1 presets ({name})."
    assert len(await notifications_with_message(admin.account, told)) == 1


@pytest.mark.parametrize("act", ["disabled", "removed"])
async def test_a_member_s_end_through_the_member_actions_is_the_same_act(
    ownership_stack: TaiStack, uniq: Callable[[str], str], act: EndAct
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    member = await sign_in_person(stack, uniq, role="editor")
    name = slug(uniq, "member-preset")
    await PRESETS.create(member.key, name, None, {}, 200)
    member_name = await display_name_of(stack.api(), member.principal)
    handle = await handle_for_user(admin.account, member.principal)

    if act == "disabled":
        await update_member(admin.account, handle, disabled=True)
    else:
        removed = await remove_member_raw(admin.account, handle, owned="keep")
        assert removed.status_code == 200, removed.text

    assert (await PRESETS.listed(admin.key))[name]["owner"] == admin.principal
    told = f"{member_name}'s account was {act}. Passed to you: 1 presets ({name})."
    assert len(await notifications_with_message(admin.account, told)) == 1


async def test_a_member_removed_through_the_member_actions_takes_its_limits_override_with_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    member = await sign_in_person(stack, uniq, role="editor")
    limits = f"/api/limits/{member.principal}"
    written = await root.put(limits, json={"max_agents": 3})
    assert written["override"] == {"max_agents": 3}

    removed = await remove_member_raw(admin.account, await handle_for_user(admin.account, member.principal))
    assert removed.status_code == 200, removed.text

    assert await root.get(limits, expect=404) == {"error": f"person {member.principal} does not exist"}


async def test_an_administrator_s_own_removal_with_things_held_is_refused_and_their_own_disable_passes_nothing(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    await sign_in_person(stack, uniq, role="admin")
    own, _display = await create_principal(root, uniq, kind="service", role="admin")
    key = root.with_token((await mint_key_for(root, uniq, own, scopes=["*"]))[1])
    name = slug(uniq, "own")
    await PRESETS.create(key, name, None, {}, 200)

    refused = await remove_principal(key, own, expect=409)
    assert refused["error"] == (
        f"principal {own} holds 1 things and they would pass to nobody: another administrator removes it"
    ), refused
    assert (await PRESETS.listed(key))[name]["owner"] == own

    await disable_principal(key, own)

    rows = await team_things_rows(root, owners=[own], kind=PRESETS.kind_key)
    assert {"name": name, "kind": PRESETS.kind_key, "owner": own, "enabled": True} in rows


async def test_a_repeated_disable_writes_no_second_record(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    name = slug(uniq, "disabled-twice")
    await create_owned(stack, PRESETS, holder, name)
    ended_name = await display_name_of(stack.api(), holder.owner_id)

    await disable_principal(admin.key, holder.owner_id)
    await end_told(admin.account, ended_name, "disabled", deadline=_COMPLETER_DEADLINE)
    await disable_principal(admin.key, holder.owner_id)

    assert end_rows(stack, holder.owner_id) == [("disabled", True)]
    await end_told(admin.account, ended_name, "disabled", deadline=_COMPLETER_DEADLINE)


async def test_a_removal_after_a_disable_names_what_went_with_the_account_and_nothing_the_disable_did(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    preset, notebook = slug(uniq, "passed-at-disable"), slug(uniq, "removed-notebook")
    await create_owned(stack, PRESETS, holder, preset)
    await create_plugin_record(stack, holder.token, "notebook", notebook)
    ended_name = await display_name_of(stack.api(), holder.owner_id)
    await disable_principal(admin.key, holder.owner_id)
    await end_told(admin.account, ended_name, "disabled", deadline=_COMPLETER_DEADLINE)

    await remove_principal(admin.key, holder.owner_id)

    message = await end_told(admin.account, ended_name, "removed", deadline=_COMPLETER_DEADLINE)
    assert message == f"{ended_name}'s account was removed. Removed with the account: 1 notebooks ({notebook})."
    assert notebook not in await plugin_records_listed(stack, admin.token, "notebook")


async def test_a_removal_of_an_owner_of_a_team_thing_waits_for_its_choice_and_deletes_what_it_owns(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    board, notebook = slug(uniq, "deleted-board"), slug(uniq, "deleted-notebook")
    await create_plugin_record(stack, holder.token, "board", board)
    await create_plugin_record(stack, holder.token, "notebook", notebook)
    ended_name = await display_name_of(stack.api(), holder.owner_id)

    refused = await remove_principal(admin.key, holder.owner_id, expect=409)

    assert refused["error"] == f"{ended_name} owns things: choose to keep or delete them", refused
    assert board in await plugin_records_listed(stack, holder.token, "board")
    assert end_rows(stack, holder.owner_id) == []

    await remove_principal(admin.key, holder.owner_id, owned="delete")

    message = await end_told(admin.account, ended_name, "removed", deadline=_COMPLETER_DEADLINE)
    assert message == (
        f"{ended_name}'s account was removed. Removed with the account: 1 notebooks ({notebook}), 1 boards ({board})."
    )
    assert end_rows(stack, holder.owner_id) == [("removed", True)]
    # A create of a name a board holds, whoever's it is, fails.
    await create_plugin_record(stack, admin.token, "board", board)


@pytest.mark.parametrize("owned", ["keep", "delete"])
async def test_a_sandbox_profile_s_agents_are_told_before_its_owner_s_removal_and_stand_after_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str], owned: OwnedChoice
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    holder, member = seed_principal(stack, uniq, role="admin"), seed_principal(stack, uniq)
    member_api = as_key(stack, member)
    profile = slug(uniq, "held-profile")
    await create_owned(stack, SANDBOX_PROFILES, holder, profile, extra={"with": [member.owner_id]})
    read, unread = [await template(member_api, uniq, sandbox_profile=profile) for _ in range(2)]
    await member_api.post(f"/api/agents/{read}/share", json={"with": [admin.principal]})
    ended_name = await display_name_of(stack.api(), holder.owner_id)

    reading = await admin.account.get(f"{PRINCIPALS_PATH}/{holder.owner_id}/end")

    (used,) = reading["used_by_others"]
    told = [use["summary"] for use in used["holders"]]
    assert (used["noun"], used["name"]) == ("sandbox profile", profile), used
    assert sorted(told) == [
        f"agent '{read}' runs under sandbox profile '{profile}'",
        "agent: 1 you may not read",
    ]

    await remove_principal(admin.key, holder.owner_id, owned=owned)

    message = await end_told(admin.account, ended_name, "removed", deadline=_COMPLETER_DEADLINE)
    failing = f"Used by others, whose uses fail from now on: sandbox profile {profile} ({', '.join(told)})."
    listed = await SANDBOX_PROFILES.listed(admin.account)
    if owned == "keep":
        assert failing not in message, message
        assert (listed[profile]["owner"], listed[profile]["shared_with"]) == (admin.principal, [member.owner_id])
    else:
        assert failing in message, message
        assert profile not in listed
    for agent in (read, unread):
        assert (await member_api.get(f"/api/agents/{agent}"))["sandbox_profile"] == profile
        if owned == "keep":
            session = await opened(member_api, agent)
            assert (await member_api.get(f"/api/sessions/{session}"))["sandbox_profile"] == profile
        else:
            assert await refusal_of(member_api, "POST", "/api/sessions", json={"agent": agent}) == (
                404,
                f"sandbox profile {profile} does not exist (deleted)",
            )


@pytest.mark.needs("kind:states", "kind:storage")
async def test_the_kept_states_templates_and_jq_files_of_a_removed_account_pass_whole(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    api = as_key(stack, holder)
    kinds = (STATES, STATE_TEMPLATES, JQ_LIBRARY_FILES)
    names = {kind.kind_key: await make_owned(stack, kind, holder, slug(uniq, "kept")) for kind in kinds}
    state, state_template = names[STATES.kind_key], names[STATE_TEMPLATES.kind_key]
    await api.put(f"/api/states/{state}/attachments/{state_template}", json={"path": ["box"]})
    record = f"/api/states/{state}/records/agent/a-42/thread/t1"
    await api.put(record, json={"note": "kept"})
    text = (await jq_library_files(api))[names[JQ_LIBRARY_FILES.kind_key]]["source"]
    ended_name = await display_name_of(stack.api(), holder.owner_id)

    await remove_principal(admin.key, holder.owner_id, owned="keep")

    for kind in kinds:
        row = (await kind.listed(admin.key))[names[kind.kind_key]]
        assert (row["owner"], row["transferred_by"]) == (admin.principal, admin.principal), row
        assert row["transferred_at"] is not None, row
    message = await end_told(admin.account, ended_name, "removed", deadline=_COMPLETER_DEADLINE)
    passed = message.split("Passed to you: ", 1)[1]
    for counted in ("1 states", "1 state templates", "1 jq library files", *names.values()):
        assert counted in passed, message
    # The template passed with the state it is attached on, so the new owner writes the records too.
    assert (await admin.key.get(record))["data"] == {"note": "kept"}
    await admin.key.request("PATCH", record, json={"box": {"note": "written"}})
    assert (await jq_library_files(admin.key))[names[JQ_LIBRARY_FILES.kind_key]]["source"] == text


@pytest.mark.needs("kind:states", "kind:storage")
async def test_the_deletion_of_an_account_names_what_others_use_of_its_states_templates_and_jq_files_and_waits_for_none(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    holder, user = seed_principal(stack, uniq), seed_principal(stack, uniq)
    api, other = as_key(stack, holder), as_key(stack, user)
    state = await make_owned(stack, STATES, holder, slug(uniq, "used-state"))
    state_template = await make_owned(stack, STATE_TEMPLATES, holder, slug(uniq, "used-template"))
    key = JQ_LIBRARY_FILES.lawful_name(slug(uniq, "used-file"))
    prefix = uniq("used")
    await put_jq_library(api, {key: f"def {prefix}_one: 1;\n"})
    for kind, name in ((STATES, state), (STATE_TEMPLATES, state_template), (JQ_LIBRARY_FILES, key)):
        await kind.share(api, name, [user.owner_id])

    def binding_preset(name: str) -> dict[str, Any]:
        return {
            "name": name,
            "base_tool": "e2e_echo",
            "description": f"binds {state}",
            "fixed_kwargs": {"payload": "x"},
            "state_binding": {"states": [{"state": state}]},
        }

    shown, unseen = slug(uniq, "shown-preset"), slug(uniq, "unseen-preset")
    for name in (shown, unseen):
        await other.post("/api/presets", json=binding_preset(name))
    await PRESETS.share(other, shown, [admin.principal])
    attaching = await make_owned(stack, STATES, user, slug(uniq, "attaching-state"))
    await other.put(f"/api/states/{attaching}/attachments/{state_template}", json={"path": ["box"]})
    record = f"/api/states/{attaching}/records/agent/a-42/thread/t1"
    await other.put(record, json={"note": "stays"})
    calling = JQ_LIBRARY_FILES.lawful_name(slug(uniq, "calling-file"))
    await put_jq_library(other, {calling: f"def {prefix}_two: {prefix}_one + 1;\n"})
    ended_name = await display_name_of(stack.api(), holder.owner_id)

    reading = await admin.key.get(f"{PRINCIPALS_PATH}/{holder.owner_id}/end")

    assert {group["kind"]: (group["noun"], group["names"]) for group in reading["owns"]} == {
        STATES.kind_key: ("states", [state]),
        STATE_TEMPLATES.kind_key: ("state templates", [state_template]),
        JQ_LIBRARY_FILES.kind_key: ("jq library files", [key]),
    }
    summaries = {
        (used["noun"], used["name"]): [held["summary"] for held in used["holders"]]
        for used in reading["used_by_others"]
    }
    # The administrator reads the one preset shared with them; every other holder is a count.
    assert {thing: sorted(lines) for thing, lines in summaries.items()} == {
        ("state", state): sorted([f"preset {shown!r} binds state {state!r}", "preset: 1 you may not read"]),
        ("state template", state_template): ["state declaration: 1 you may not read"],
        ("jq library file", key): ["jq library file: 1 you may not read"],
    }

    await remove_principal(admin.key, holder.owner_id, owned="delete")

    message = await end_told(admin.account, ended_name, "removed", deadline=_COMPLETER_DEADLINE)
    went = message.split("Removed with the account: ", 1)[1].split("Used by others, whose uses fail from now on: ", 1)
    assert len(went) == 2, message
    for gone in (f"1 states ({state})", f"1 state templates ({state_template})", f"1 jq library files ({key})"):
        assert gone in went[0], message
    for (noun, name), lines in summaries.items():
        assert f"{noun} {name} ({', '.join(lines)})" in went[1], message
    assert "Passed to you" not in message, message

    assert await refusal_of(other, "GET", f"/api/states/{state}") == (404, out_of_reach("state", state))
    # The attachment stands without its template: its records are read, and written once it is detached.
    (attachment,) = await other.get(f"/api/states/{attaching}/attachments")
    assert (attachment["template"], attachment["attached"]) == (state_template, None)
    assert (await other.get(record))["data"] == {"note": "stays"}
    assert await refusal_of(other, "PATCH", record, json={"note": "changed"}) == (
        404,
        f"state template {state_template} does not exist (deleted)",
    )
    await other.delete(
        f"/api/states/{attaching}/attachments/{state_template}", json={"migration": {"program": "del(.box)"}}
    )
    await other.request("PATCH", record, json={"note": "changed"})
    assert (await other.get(record))["data"] == {"note": "changed"}
    # The caller's own file stands, and a new def that calls the one that went is refused.
    assert set(await jq_library_files(other)) == {calling}
    files = {calling: f"def {prefix}_three: {prefix}_one + 2;\n"}
    assert await refusal_of(other, "PUT", JQ_LIBRARY_FILES_PATH, json={"files": files}) == (
        422,
        f"jq library file {calling}: {prefix}_one/0 is not defined",
    )


@contextlib.asynccontextmanager
async def _connectors_reading(
    stack: TaiStack, uniq: Callable[[str], str], owner: SeededKey, reader: str, variable: str
) -> AsyncIterator[tuple[CustomConnectorRecord, CustomConnectorRecord]]:
    """Two connectors of ``owner``'s whose code reads ``variable``, the first shared with ``reader``.

    Written to the store: this deployment runs no command server, so its door makes none.
    """
    now = datetime.now(UTC)

    def record(**sharing: Any) -> CustomConnectorRecord:
        name = uniq("reads")
        return CustomConnectorRecord(
            connector_id=name,
            name=name,
            display_name=f"Server {name}",
            type="code-python",
            definition={"code": "def nothing() -> None: ...\n", "variables": [variable]},
            credential=NoCredential(),
            owner=owner.owner_id,
            created_at=now,
            updated_at=now,
            **sharing,
        )

    records = record(visibility="shared", shared_with=[reader]), record()
    async with await connect_stack_postgres_async(stack.resources) as conn:
        for each in records:
            await create_custom_connector(conn, each)
    try:
        yield records
    finally:
        async with await connect_stack_postgres_async(stack.resources) as conn:
            for each in records:
                await delete_custom_connector(conn, each.connector_id)


@pytest.mark.needs("store")
@pytest.mark.parametrize("owned", ["keep", "delete"])
async def test_a_variable_s_connectors_are_told_before_its_owner_s_removal_and_name_it_after_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str], owned: OwnedChoice
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    holder, member = seed_principal(stack, uniq), seed_principal(stack, uniq)
    variable = VARIABLES.lawful_name(uniq("held"))
    await create_owned(stack, VARIABLES, holder, variable)
    await VARIABLES.share(as_key(stack, holder), variable, [member.owner_id])
    ended_name = await display_name_of(stack.api(), holder.owner_id)
    async with _connectors_reading(stack, uniq, member, admin.principal, variable) as records:
        reading = await admin.account.get(f"{PRINCIPALS_PATH}/{holder.owner_id}/end")

        (used,) = reading["used_by_others"]
        told = [use["summary"] for use in used["holders"]]
        assert (used["noun"], used["name"]) == ("variable", variable), used
        assert sorted(told) == [
            f"connector '{records[0].display_name}' reads variable '{variable}'",
            "connector: 1 you may not read",
        ]

        await remove_principal(admin.key, holder.owner_id, owned=owned)

        message = await end_told(admin.account, ended_name, "removed", deadline=_COMPLETER_DEADLINE)
        failing = f"Used by others, whose uses fail from now on: variable {variable} ({', '.join(told)})."
        listed = await VARIABLES.listed(admin.account)
        if owned == "keep":
            assert failing not in message, message
            assert listed[variable]["owner"] == admin.principal
        else:
            assert failing in message, message
            assert variable not in listed
        async with await connect_stack_postgres_async(stack.resources) as conn:
            for each in records:
                read = await conn.execute(
                    "SELECT definition FROM custom_connectors WHERE connector_id = %s", (each.connector_id,)
                )
                assert await read.fetchone() == (each.definition,)


async def test_a_removal_whose_worker_died_after_its_connections_step_is_completed_from_its_tally_and_told_once(
    ownership_stack: TaiStack, uniq: Callable[[str], str], oauth_idp: OAuthIdp
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    holder_api = as_key(stack, holder)
    preset = slug(uniq, "lost-worker")
    await create_owned(stack, PRESETS, holder, preset)
    ended_name = await display_name_of(root, holder.owner_id)
    async with signin_vendor_app(root):
        connection = await signed_in_connection(holder_api)
        oauth_idp.set_refuse_revocation(True)
        try:
            # The administrator's key is a client of the first replica, the one the loss takes.
            removal = remove_principal(admin.key, holder.owner_id, owned="keep")
            async with end_held_at_its_pass(stack, PRESETS.kind_key, preset, removal) as ending:
                (record,) = end_records(stack, holder.owner_id)
                assert (record.done, record.revoked) == (False, ((connection, "failed"),)), record
                stack.kill("serve-a")
                with contextlib.suppress(httpx.HTTPError):
                    await ending
            stack.restart("serve-a")

            message = await end_told(admin.account, ended_name, "removed", deadline=_COMPLETER_DEADLINE)
        finally:
            oauth_idp.set_refuse_revocation(False)
        assert f"Revoked: 1 connections ({connection})." in message, message
        assert f"Not revoked at the vendor, revoke there: {connection}." in message, message
        assert f"Passed to you: 1 presets ({preset})." in message, message
        assert end_rows(stack, holder.owner_id) == [("removed", True)]

        async def told_twice() -> list[str] | None:
            listing = (await admin.account.get("/api/notifications"))["notifications"]
            found = [note["message"] for note in listing if note["message"] == message]
            return found if len(found) > 1 else None

        await wait_absent_async(
            told_twice, window=2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS, message="the administrator was told twice"
        )


async def test_an_oauth_reconnect_completed_after_its_owner_s_disable_is_refused_and_the_connection_stays_revoked(
    ownership_stack: TaiStack, uniq: Callable[[str], str], oauth_idp: OAuthIdp
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    holder_api = as_key(stack, holder)
    async with signin_vendor_app(root):
        connection = await signed_in_connection(holder_api)
        started = await holder_api.post(f"/api/connections/{connection}/reconnect", json={})
        redirect = await authorize(started["authorize_url"])
        oauth_idp.hold_code_exchanges()
        try:
            completing = asyncio.ensure_future(complete(holder_api, redirect))

            async def exchange_waiting() -> bool:
                return oauth_idp.waiting_code_exchanges > 0

            await wait_for_async(exchange_waiting, deadline=30.0, message="the callback never reached the exchange")
            revoked_before_the_end = len(oauth_idp.revoked_tokens)
            await disable_principal(admin.key, holder.owner_id)
            revoked_by_the_end = len(oauth_idp.revoked_tokens)
        finally:
            oauth_idp.release_code_exchanges()
        status, completed = await completing

        reason = f"a record of kind connection cannot be owned by principal {holder.owner_id}: the principal has ended"
        assert (status, completed) == (400, {"kind": "failed", "reason": reason})
        assert revoked_by_the_end == revoked_before_the_end + 1
        # The grant the callback brought is held by no record: it is revoked too, and nothing else is.
        *earlier, fresh = oauth_idp.revoked_tokens
        assert len(earlier) == revoked_by_the_end
        assert fresh not in earlier
        await enable_principal(admin.key, holder.owner_id)
        stored = await holder_api.get(f"/api/connections/{connection}")
        assert (stored["state"], stored["vendor_revocation"]) == ("revoked", "revoked"), stored


def _ends_written(stack: TaiStack) -> int:
    with connect_stack_postgres(stack.resources) as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM principal_ends")
        (count,) = cur.fetchone() or (0,)
        return int(count)


async def test_an_invite_of_a_registered_email_rolls_its_principal_back_writing_no_record_and_no_notification(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    email = f"{uniq('invited')}@e2e.test"
    await invite_member(root, email=email, role="editor")
    written = _ends_written(stack)

    refused = await invoke_raw(
        root, action_key=await resolve_invite_action_key(root), action_input={"email": email, "role": "editor"}
    )

    assert refused.status_code == 409, refused.text
    assert "email already registered" in refused.text, refused.text
    assert len([row for row in await root.get(PRINCIPALS_PATH) if row["display_name"] == email]) == 1
    assert _ends_written(stack) == written
    listing = (await root.get("/api/notifications"))["notifications"]
    assert [note for note in listing if note["message"].startswith(f"{email}'s account was")] == []
