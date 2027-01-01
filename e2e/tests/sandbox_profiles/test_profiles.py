"""A sandbox profile is one named set of a sandbox's limits, made by an administrator and shared by its owner.

Over ``access_controlled_doors_stack``, by accounts acting signed in:

- a profile is read back on every replica with the values given, a value not given the platform's own;
- a name follows its law and is held by one record of the deployment, in or out of the caller's reach;
- a refused value names its field and stores nothing; an edit sets what it holds, clears a limit given as null and
  keeps the rest, whichever administrator makes it;
- a member makes and edits none; the owner alone shares and deletes one, and an administrator disables, enables and
  transfers another's;
- the deployment's ``default`` is in everyone's reach and no person's, and an administrator edits its values;
- ``tai sandbox profiles`` is the same under a key;
- the backup holds every profile, ``default`` among them, and is restored before the records that name one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest
from tai42_contract.sandbox_profiles import DEFAULT_SANDBOX_PROFILE, SANDBOX_PROFILE_KIND, SANDBOX_PROFILE_NAME_PATTERN
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.keys import mint_owned, signed_in_member
from tai42_e2e.sandbox_profiles import (
    SANDBOX_PROFILES_PATH,
    create_sandbox_profile,
    sandbox_profile_path,
    set_default_idle_seconds,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_json, cli_refusal, cli_text, run_tai, table_rows
from tai42_e2e.team_things import act_on_team_thing, out_of_reach

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts",
    "mutable",
    "setting:seeded-access-control",
    "setting:router:backup",
    "topology:replicas",
    "cli",
    "files",
)

_KIND = SANDBOX_PROFILE_KIND.key
_NOUN = SANDBOX_PROFILE_KIND.noun.one
_SECTION = "sandbox_profiles"

#: Every value a profile holds, each other than the platform's own.
_LIMITS: dict[str, Any] = {
    "description": "Short jobs",
    "network": "internal",
    "cpu": 0.5,
    "memory_mb": 512,
    "disk_class": "fast-ssd",
    "idle_seconds": 900,
}

#: What a profile given its idle time alone holds.
_PLATFORM_S_OWN: dict[str, Any] = {
    "description": "",
    "network": None,
    "cpu": None,
    "memory_mb": None,
    "disk_class": None,
    "idle_seconds": 1800,
}


# -- helpers ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Account:
    """An account acting signed in: its principal and its client."""

    principal: str
    api: ApiClient


async def _account(stack: TaiStack, uniq: Callable[[str], str], role: str) -> _Account:
    return _Account(*await signed_in_member(stack, stack.api(), uniq, role=role))


def _limits_of(view: dict[str, Any]) -> dict[str, Any]:
    return {field: view[field] for field in _LIMITS}


async def _refused_as_not_theirs(api: ApiClient, name: str, sharee: str) -> None:
    """Assert that the owner's acts on ``name`` answer ``api``'s caller as if nothing stood there."""
    for method, path, body in (
        ("POST", sandbox_profile_path(name, "/share"), {"with": [sharee]}),
        ("POST", sandbox_profile_path(name, "/unshare"), None),
        ("DELETE", sandbox_profile_path(name), None),
    ):
        assert await refusal_of(api, method, path, json=body) == (404, out_of_reach(_NOUN, name))


@asynccontextmanager
async def _default_put_back(admin: ApiClient) -> AsyncIterator[dict[str, Any]]:
    """The deployment's profile as it reads, its values put back after the block."""
    before = await admin.get(sandbox_profile_path(DEFAULT_SANDBOX_PROFILE))
    try:
        yield before
    finally:
        await admin.put(sandbox_profile_path(DEFAULT_SANDBOX_PROFILE), json=_limits_of(before))


# -- the doors -------------------------------------------------------------------------------------


@pytest.mark.parametrize(("given", "held"), [(_LIMITS, _LIMITS), ({"idle_seconds": 1800}, _PLATFORM_S_OWN)])
async def test_a_profile_is_read_back_on_every_replica_as_made(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], given: dict[str, Any], held: dict[str, Any]
) -> None:
    stack = access_controlled_doors_stack
    owner = await _account(stack, uniq, "admin")
    name = uniq("Made-as_typed")

    made = await owner.api.post(SANDBOX_PROFILES_PATH, json={"name": name, **given}, expect=201)

    assert (made["name"], _limits_of(made)) == (name, held)
    assert (made["owner"], made["visibility"], made["shared_with"], made["enabled"]) == (
        owner.principal,
        "private",
        None,
        True,
    )
    assert (made["transferred_by"], made["transferred_at"]) == (None, None)
    for port in (stack.port_a, stack.port_b):
        api = owner.api.at(stack.base_url(port))
        assert await api.get(sandbox_profile_path(name)) == made
        assert (await listed_rows(api, SANDBOX_PROFILES_PATH))[name] == made


@pytest.mark.parametrize("name", ["", "my profile", "group/small", "small.fast", "a" * 65])
async def test_a_name_outside_its_law_is_refused_as_typed(access_controlled_doors_stack: TaiStack, name: str) -> None:
    admin = access_controlled_doors_stack.api()

    refused = await admin.post(SANDBOX_PROFILES_PATH, json={"name": name, "idle_seconds": 60}, expect=400)

    assert refused == {"error": f"{_NOUN} name {name} must match {SANDBOX_PROFILE_NAME_PATTERN}", "field": "name"}


async def test_a_name_of_sixty_four_characters_is_kept(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    admin = access_controlled_doors_stack.api()
    name = uniq("long").ljust(64, "x")

    await admin.post(SANDBOX_PROFILES_PATH, json={"name": name, "idle_seconds": 60}, expect=201)

    assert (await admin.get(sandbox_profile_path(name)))["name"] == name


async def test_a_taken_name_is_refused_in_and_out_of_reach_until_its_deletion(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    owner, other = await _account(stack, uniq, "admin"), await _account(stack, uniq, "admin")
    name = await create_sandbox_profile(owner.api, uniq, cpu=2)
    again = {"name": name, "idle_seconds": 60}

    for admin in (owner, other):
        refused = await admin.api.post(SANDBOX_PROFILES_PATH, json=again, expect=409)
        assert refused == {"error": f"{_NOUN} {name} already exists", "field": "name"}
    assert (await owner.api.get(sandbox_profile_path(name)))["cpu"] == 2

    assert await owner.api.delete(sandbox_profile_path(name)) == {"name": name}
    assert await refusal_of(owner.api, "GET", sandbox_profile_path(name)) == (404, out_of_reach(_NOUN, name))
    made = await other.api.post(SANDBOX_PROFILES_PATH, json=again, expect=201)
    assert (made["owner"], made["cpu"]) == (other.principal, None)


@pytest.mark.parametrize(
    ("field", "value"), [("cpu", 0), ("memory_mb", 0), ("idle_seconds", 0), ("disk_class", ""), ("network", "open")]
)
async def test_a_value_no_profile_holds_is_refused_and_stores_nothing(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], field: str, value: Any
) -> None:
    admin = access_controlled_doors_stack.api()
    name, standing = uniq("refused"), await create_sandbox_profile(admin, uniq, **_LIMITS)
    given = {"name": name, "idle_seconds": 60, field: value}

    status, error = await refusal_of(admin, "POST", SANDBOX_PROFILES_PATH, json=given)
    assert (status, f"{field}: " in error) == (400, True), error
    status, error = await refusal_of(admin, "PUT", sandbox_profile_path(standing), json={field: value})
    assert (status, f"{field}: " in error) == (400, True), error

    assert name not in await listed_rows(admin, SANDBOX_PROFILES_PATH)
    assert _limits_of(await admin.get(sandbox_profile_path(standing))) == _LIMITS


async def test_an_edit_sets_clears_and_keeps_whichever_administrator_makes_it(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    owner, other = await _account(stack, uniq, "admin"), await _account(stack, uniq, "admin")
    name = await create_sandbox_profile(owner.api, uniq, **_LIMITS)

    edited = await other.api.put(
        sandbox_profile_path(name),
        json={"cpu": 2, "network": None, "disk_class": None, "description": None, "idle_seconds": None},
    )

    assert _limits_of(edited) == {**_LIMITS, "cpu": 2, "network": None, "disk_class": None}
    assert (edited["owner"], edited["visibility"]) == (owner.principal, "private")
    on_b = owner.api.at(stack.base_url(stack.port_b))
    assert await on_b.get(sandbox_profile_path(name)) == edited
    # A profile is not renamed.
    assert (await refusal_of(owner.api, "PUT", sandbox_profile_path(name), json={"name": uniq("renamed")}))[0] == 400


# -- whose it is -----------------------------------------------------------------------------------


async def test_a_member_makes_and_edits_no_profile(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    member, admin = await _account(stack, uniq, "editor"), stack.api()
    name, standing = uniq("theirs"), await create_sandbox_profile(admin, uniq, shared_with=[member.principal])

    await member.api.post(SANDBOX_PROFILES_PATH, json={"name": name, "idle_seconds": 60}, expect=403)
    await member.api.put(sandbox_profile_path(standing), json={"idle_seconds": 60}, expect=403)

    assert name not in await listed_rows(admin, SANDBOX_PROFILES_PATH)
    assert (await admin.get(sandbox_profile_path(standing)))["idle_seconds"] == 1800


async def test_a_sharee_reads_a_profile_until_the_unshare_and_its_owner_alone_shares_and_deletes_it(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    owner, other = await _account(stack, uniq, "admin"), await _account(stack, uniq, "admin")
    sharee = await _account(stack, uniq, "editor")
    name = await create_sandbox_profile(owner.api, uniq, **_LIMITS)
    unreached = (404, out_of_reach(_NOUN, name))
    assert await refusal_of(sharee.api, "GET", sandbox_profile_path(name)) == unreached
    assert name not in await listed_rows(sharee.api, SANDBOX_PROFILES_PATH)

    shared = await owner.api.post(sandbox_profile_path(name, "/share"), json={"with": [sharee.principal]})

    assert shared == {"name": name, "visibility": "shared", "shared_with": [sharee.principal]}
    assert _limits_of(await sharee.api.get(sandbox_profile_path(name))) == _LIMITS
    assert name in await listed_rows(sharee.api, SANDBOX_PROFILES_PATH)
    for stranger in (sharee, other):
        await _refused_as_not_theirs(stranger.api, name, stranger.principal)

    assert (await owner.api.post(sandbox_profile_path(name, "/unshare")))["visibility"] == "private"
    assert await refusal_of(sharee.api, "GET", sandbox_profile_path(name)) == unreached


async def test_an_administrator_disables_enables_and_transfers_another_s_profile(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    owner, admin = await _account(stack, uniq, "admin"), await _account(stack, uniq, "admin")
    receiver = await _account(stack, uniq, "editor")
    name = await create_sandbox_profile(owner.api, uniq, **_LIMITS)

    await act_on_team_thing(admin.api, _KIND, name, "disable")
    assert (await listed_rows(owner.api, SANDBOX_PROFILES_PATH))[name]["enabled"] is False
    await act_on_team_thing(admin.api, _KIND, name, "enable")
    await act_on_team_thing(admin.api, _KIND, name, "transfer", to=receiver.principal)

    view = await receiver.api.get(sandbox_profile_path(name))
    assert (view["owner"], view["enabled"], view["transferred_by"]) == (receiver.principal, True, admin.principal)
    assert _limits_of(view) == _LIMITS
    await _refused_as_not_theirs(owner.api, name, owner.principal)
    # Its new owner's to share and delete, though a member edits none.
    await receiver.api.post(sandbox_profile_path(name, "/share"), json={"with": [owner.principal]})
    await receiver.api.put(sandbox_profile_path(name), json={"idle_seconds": 60}, expect=403)
    assert await receiver.api.delete(sandbox_profile_path(name)) == {"name": name}


# -- the deployment's default ----------------------------------------------------------------------


async def test_the_default_is_in_everyone_s_reach_and_no_person_s(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    member, admin = await _account(stack, uniq, "editor"), await _account(stack, uniq, "admin")

    view = (await listed_rows(member.api, SANDBOX_PROFILES_PATH))[DEFAULT_SANDBOX_PROFILE]
    assert (view["owner"], view["shared_with"], view["enabled"]) == (DEPLOYMENT_PRINCIPAL, "*", True)
    assert (view["network"], view["cpu"], view["memory_mb"], view["disk_class"]) == (None, None, None, None)

    for person in (member, admin):
        await _refused_as_not_theirs(person.api, DEFAULT_SANDBOX_PROFILE, person.principal)
    for act in ("disable", "enable", "transfer"):
        refused = await act_on_team_thing(admin.api, _KIND, DEFAULT_SANDBOX_PROFILE, act, expect=404)
        assert refused == {
            "error": f"{_NOUN} {DEFAULT_SANDBOX_PROFILE} is not a team thing the administrator may act on "
            "or does not exist"
        }
    assert (await listed_rows(member.api, SANDBOX_PROFILES_PATH))[DEFAULT_SANDBOX_PROFILE] == view


async def test_an_administrator_edits_the_default_s_values(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    member, admin = await _account(stack, uniq, "editor"), await _account(stack, uniq, "admin")
    async with _default_put_back(admin.api) as before:
        await admin.api.put(sandbox_profile_path(DEFAULT_SANDBOX_PROFILE), json={"cpu": 1.5, "idle_seconds": 120})

        view = await member.api.get(sandbox_profile_path(DEFAULT_SANDBOX_PROFILE))
        assert _limits_of(view) == {**_limits_of(before), "cpu": 1.5, "idle_seconds": 120}
        assert view["owner"] == DEPLOYMENT_PRINCIPAL


# -- the command line ------------------------------------------------------------------------------


async def test_the_command_group_makes_reads_edits_shares_and_deletes(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = access_controlled_doors_stack
    owner, sharee = await _account(stack, uniq, "admin"), await _account(stack, uniq, "editor")
    _, token = await mint_owned(owner.api, uniq, scopes=["*"])
    name = uniq("typed")

    def tai(*args: str, json_flag: bool = True) -> CompletedProcess[str]:
        return run_tai(stack.origin(), token, tmp_path, "sandbox", "profiles", *args, json_flag=json_flag)

    made = cli_json(
        tai(
            *("create", name, "--description", "Short jobs", "--network", "internal", "--cpu", "0.5"),
            *("--memory-mb", "512", "--disk-class", "fast-ssd", "--idle-seconds", "900", "--with", sharee.principal),
        )
    )
    assert _limits_of(made) == _LIMITS
    assert (made["owner"], made["shared_with"]) == (owner.principal, [sharee.principal])
    assert cli_json(tai("get", name)) == await owner.api.get(sandbox_profile_path(name)) == made
    assert cli_refusal(tai("create", name, "--idle-seconds", "60"), 409) == f"{_NOUN} {name} already exists"
    rows = {row["name"]: row for row in table_rows(cli_text(tai("list", json_flag=False)))}
    assert (rows[name]["network"], rows[name]["cpu"], rows[name]["idle_seconds"]) == ("internal", "0.5", "900")
    assert rows[DEFAULT_SANDBOX_PROFILE]["owner"] == DEPLOYMENT_PRINCIPAL

    edited = cli_json(tai("edit", name, "--memory-mb", "1024", "--unset", "cpu", "--unset", "disk-class"))
    assert _limits_of(edited) == {**_LIMITS, "memory_mb": 1024, "cpu": None, "disk_class": None}

    cli_text(tai("unshare", name))
    assert name not in await listed_rows(sharee.api, SANDBOX_PROFILES_PATH)
    cli_text(tai("share", name, "--with", sharee.principal))
    assert name in await listed_rows(sharee.api, SANDBOX_PROFILES_PATH)
    assert cli_json(tai("delete", name)) == {"name": name}
    assert cli_refusal(tai("get", name), 404) == out_of_reach(_NOUN, name)


# -- the backup ------------------------------------------------------------------------------------


async def _exported(admin: ApiClient, *names: str) -> dict[str, Any]:
    """The backup of the profiles ``names`` alone: the section's document, less every other profile's row."""
    response = await admin.request_raw("POST", "/api/backup/export", json={"sections": [_SECTION]})
    assert response.status_code == 200, response.text
    document = response.json()
    rows = [row for row in document["sections"][_SECTION]["profiles"] if row["name"] in names]
    assert {row["name"] for row in rows} == set(names)
    return {**document, "sections": {_SECTION: {"profiles": rows}}}


async def _imported(admin: ApiClient, document: dict[str, Any], mode: str) -> dict[str, Any]:
    """The section's report of an import of ``document`` under ``mode``."""
    body = {"document": document, "sections": [_SECTION], "mode": mode}
    return (await admin.post("/api/backup/import", json=body))["sections"][_SECTION]


def _undated(view: dict[str, Any]) -> dict[str, Any]:
    """``view`` less the two dates the store sets at each write."""
    return {field: value for field, value in view.items() if field not in ("created_at", "updated_at")}


async def test_the_section_is_not_secret_and_restored_before_the_records_that_name_a_profile(
    access_controlled_doors_stack: TaiStack,
) -> None:
    rows = await access_controlled_doors_stack.api().get("/api/backup/sections")
    sections = {row["name"]: row["secret"] for row in rows}
    order = list(sections)

    assert sections[_SECTION] is False
    assert order.index(_SECTION) < order.index("connectors")
    assert order.index(_SECTION) < order.index("versioned_documents")


async def test_a_restore_writes_a_profile_as_archived_under_its_archived_owner(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    owner, sharee = await _account(stack, uniq, "admin"), await _account(stack, uniq, "editor")
    name = await create_sandbox_profile(owner.api, uniq, shared_with=[sharee.principal], **_LIMITS)
    before = await owner.api.get(sandbox_profile_path(name))
    document = await _exported(stack.api(), name)
    await owner.api.delete(sandbox_profile_path(name))

    report = await _imported(stack.api(), document, "skip")

    assert (report["errors"], report["created"], report["updated"]) == ([], 1, 0)
    assert _undated(await sharee.api.get(sandbox_profile_path(name))) == _undated(before)


async def test_a_restore_leaves_or_replaces_the_profile_that_stands_the_default_among_them(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = access_controlled_doors_stack.api()
    name = await create_sandbox_profile(root, uniq, **_LIMITS)
    async with _default_put_back(root) as default:
        archived = await root.get(sandbox_profile_path(name))
        document = await _exported(root, name, DEFAULT_SANDBOX_PROFILE)
        await root.put(sandbox_profile_path(name), json={"cpu": 4, "network": None})
        await set_default_idle_seconds(root, 77)

        left = await _imported(root, document, "skip")
        assert (left["errors"], left["created"], left["updated"]) == ([], 0, 0)
        assert left["details"]["skipped_existing"] == 2
        assert (await root.get(sandbox_profile_path(name)))["cpu"] == 4
        assert (await root.get(sandbox_profile_path(DEFAULT_SANDBOX_PROFILE)))["idle_seconds"] == 77

        replaced = await _imported(root, document, "overwrite")
        assert (replaced["errors"], replaced["created"], replaced["updated"]) == ([], 0, 2)
        assert _undated(await root.get(sandbox_profile_path(name))) == _undated(archived)
        assert _undated(await root.get(sandbox_profile_path(DEFAULT_SANDBOX_PROFILE))) == _undated(default)


async def test_a_restore_reports_a_row_that_is_no_profile_and_restores_the_rest(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = access_controlled_doors_stack.api()
    refused, kept = [await create_sandbox_profile(root, uniq) for _ in range(2)]
    document = await _exported(root, refused, kept)
    for name in (refused, kept):
        await root.delete(sandbox_profile_path(name))
    for row in document["sections"][_SECTION]["profiles"]:
        if row["name"] == refused:
            row["cpu"] = 0

    report = await _imported(root, document, "skip")

    assert (report["created"], report["updated"], report["skipped"]) == (1, 0, 1)
    assert report["errors"] == [f"{_NOUN} '{refused}': cpu: Input should be greater than 0"]
    listed = await listed_rows(root, SANDBOX_PROFILES_PATH)
    assert (refused in listed, kept in listed) == (False, True)
