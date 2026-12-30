"""A variable is one named value a member keeps, made, read, replaced and shared at its own doors.

Over ``ownership_stack``, whose ``CONNECTORS_KEK`` seals a secret's value, by members acting signed in:

- a plain value is read back on every replica as typed, a secret's by no reply of any door;
- a name follows its law and is held by one record of the deployment, in or out of the caller's reach;
- the owner alone replaces, shares and deletes it; a sharee reads a plain value and a secret's name; a viewer makes
  none;
- a secret that changes owner loses its value until its new owner enters one, and a plain one keeps its own;
- ``tai variables`` is the same under a key;
- the backup carries a secret as the ciphertext stored, and a restore writes the archived owner back.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest
from tai42_contract.accounts import OwnedChoice

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.keys import mint_owned, signed_in_member
from tai42_e2e.member_admin import handle_for_user, remove_member_raw
from tai42_e2e.principals import display_name_of
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e.tai_cli import cli_refusal, cli_text, run_tai, table_fields, table_rows
from tai42_e2e.team_things import act_on_team_thing, out_of_reach, team_things_query, team_things_rows

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts",
    "kind:connectors",
    "mutable",
    "setting:seeded-access-control",
    "setting:CONNECTORS_KEK",
    "setting:router:backup",
    "store:postgres",
    "topology:replicas",
    "cli",
    "files",
)

_PATH = "/api/variables"
_KIND = "variables"
_NAME_LAW = "^[A-Z][A-Z0-9_]{0,63}$"

#: A value whose line breaks and blanks are its own.
_LINES = "first line\n  second line\r\n\nlast line\n"


# -- helpers ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Member:
    """A member acting signed in: its principal and its client."""

    principal: str
    api: ApiClient


async def _member(stack: TaiStack, uniq: Callable[[str], str], role: str = "editor") -> _Member:
    return _Member(*await signed_in_member(stack, stack.api(), uniq, role=role))


async def _remove(admin: _Member, member: _Member, owned: OwnedChoice) -> None:
    """``admin`` removes ``member`` by its accounts provider's own action, ``owned`` the choice over what it owns."""
    handle = await handle_for_user(admin.api, member.principal)
    removed = await remove_member_raw(admin.api, handle, owned=owned)
    assert removed.status_code == 200, removed.text


def _path(name: str, act: str = "") -> str:
    return f"{_PATH}/{name}{act}"


async def _make(member: _Member, uniq: Callable[[str], str], value: str, *, secret: bool = False) -> str:
    """A variable of ``member``'s holding ``value``, made at its door; its name."""
    name = uniq("var").upper()
    await member.api.post(_PATH, json={"name": name, "value": value, "secret": secret})
    return name


async def _refused_as_not_theirs(api: ApiClient, name: str) -> None:
    """Assert that every act of the owner's on ``name`` answers ``api``'s caller as if nothing stood there."""
    for method, path, body in (
        ("PUT", _path(name), {"value": "theirs"}),
        ("POST", _path(name, "/share"), {"with": ["e2e-own-pa"]}),
        ("POST", _path(name, "/unshare"), None),
        ("DELETE", _path(name), None),
    ):
        assert await refusal_of(api, method, path, json=body) == (404, out_of_reach("variable", name))


def _sealed(stack: TaiStack, name: str) -> tuple[str | None, bytes | None]:
    """What the row of ``name`` holds: its plain value and its sealed one."""
    with connect_stack_postgres(stack.resources) as conn, conn.cursor() as cur:
        cur.execute("SELECT value, sealed_value FROM variables WHERE name = %s", (name,))
        ((value, sealed),) = cur.fetchall()
        return value, None if sealed is None else bytes(sealed)


# -- the doors -------------------------------------------------------------------------------------


async def test_a_plain_variable_is_read_back_as_typed_on_every_replica(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner = await _member(stack, uniq)
    name = await _make(owner, uniq, _LINES)
    other = await _make(owner, uniq, "")

    for port in (stack.port_a, stack.port_b):
        api = owner.api.at(stack.base_url(port))
        view = await api.get(_path(name))
        assert (view["name"], view["value"], view["secret"], view["has_value"]) == (name, _LINES, False, True)
        assert (view["owner"], view["visibility"], view["enabled"]) == (owner.principal, "private", True)
        assert view["owner_display_name"] == await display_name_of(stack.api(), owner.principal)
        assert (view["transferred_by"], view["transferred_at"]) == (None, None)
        # An empty text is a value.
        empty = await api.get(_path(other))
        assert (empty["value"], empty["has_value"]) == ("", True)
        listed = (await api.get(_PATH))["items"]
        assert [row["name"] for row in listed] == sorted([name, other])
        assert view in listed


async def test_a_replaced_value_is_the_next_read_s_and_a_deleted_name_is_free(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, next_owner = await _member(stack, uniq), await _member(stack, uniq)
    name = await _make(owner, uniq, "before")
    on_b = owner.api.at(stack.base_url(stack.port_b))

    await owner.api.put(_path(name), json={"value": _LINES})
    assert (await on_b.get(_path(name)))["value"] == _LINES

    await owner.api.delete(_path(name))
    assert await refusal_of(on_b, "GET", _path(name)) == (404, out_of_reach("variable", name))
    assert await listed_rows(on_b, _PATH) == {}
    await next_owner.api.post(_PATH, json={"name": name, "value": "after", "secret": False})
    assert (await next_owner.api.get(_path(name)))["owner"] == next_owner.principal


async def test_a_secret_s_value_is_in_no_reply_and_sealed_at_rest(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, sharee = await _member(stack, uniq), await _member(stack, uniq)
    name = uniq("var").upper()
    first, second = uniq("first-secret"), uniq("second-secret")

    replies = [
        await owner.api.request_raw("POST", _PATH, json={"name": name, "value": first, "secret": True}),
        await owner.api.request_raw("POST", _path(name, "/share"), json={"with": [sharee.principal]}),
        await owner.api.request_raw("PUT", _path(name), json={"value": second}),
    ]
    for reader in (owner, sharee):
        replies += [await reader.api.request_raw("GET", path) for path in (_path(name), _PATH)]

    assert [reply.status_code for reply in replies] == [200] * len(replies)
    assert not [reply.text for reply in replies if first in reply.text or second in reply.text]
    for reader in (owner, sharee):
        view = await reader.api.get(_path(name))
        assert (view["secret"], view["value"], view["has_value"]) == (True, None, True)
    value, sealed = _sealed(stack, name)
    assert value is None
    assert sealed is not None
    assert second.encode() not in sealed


@pytest.mark.parametrize(
    "name", ["api_key", "Api_Key", "1KEY", "_KEY", "API-KEY", "API KEY", " API_KEY", "", "K" * 65], ids=repr
)
async def test_a_name_outside_its_law_is_refused_as_typed(
    ownership_stack: TaiStack, uniq: Callable[[str], str], name: str
) -> None:
    owner = await _member(ownership_stack, uniq)

    refused = await refusal_of(owner.api, "POST", _PATH, json={"name": name, "value": "x", "secret": False})

    assert refused == (400, f"variable name {name} must match {_NAME_LAW}")
    assert await listed_rows(owner.api, _PATH) == {}


async def test_a_name_of_sixty_four_characters_is_kept(ownership_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    owner = await _member(ownership_stack, uniq)
    name = uniq("k").upper().ljust(64, "9")

    await owner.api.post(_PATH, json={"name": name, "value": "x", "secret": False})

    assert list(await listed_rows(owner.api, _PATH)) == [name]


async def test_a_taken_name_is_refused_in_and_out_of_reach(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, other = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)
    name = await _make(owner, uniq, "kept")

    for caller in (owner, other):
        for secret in (False, True):
            body = {"name": name, "value": "second", "secret": secret}
            assert await refusal_of(caller.api, "POST", _PATH, json=body) == (409, f"variable {name} already exists")

    view = await owner.api.get(_path(name))
    assert (view["owner"], view["value"], view["secret"]) == (owner.principal, "kept", False)


# -- whose it is -----------------------------------------------------------------------------------


async def test_a_private_variable_is_its_owner_s_alone(ownership_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    owner, other = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)
    name = await _make(owner, uniq, "mine")

    assert await listed_rows(other.api, _PATH) == {}
    assert await refusal_of(other.api, "GET", _path(name)) == (404, out_of_reach("variable", name))
    await _refused_as_not_theirs(other.api, name)
    assert (await owner.api.get(_path(name)))["value"] == "mine"


async def test_a_sharee_reads_and_changes_nothing_until_the_unshare(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, sharee, stranger = [await _member(stack, uniq) for _ in range(3)]
    plain, secret = await _make(owner, uniq, "read by both"), await _make(owner, uniq, uniq("sealed"), secret=True)
    for name in (plain, secret):
        await owner.api.post(_path(name, "/share"), json={"with": [sharee.principal]})

    on_b = sharee.api.at(stack.base_url(stack.port_b))
    rows = await listed_rows(on_b, _PATH)
    assert {name: (row["value"], row["secret"]) for name, row in rows.items()} == {
        plain: ("read by both", False),
        secret: (None, True),
    }
    assert {row["owner"] for row in rows.values()} == {owner.principal}
    for name in (plain, secret):
        await _refused_as_not_theirs(sharee.api, name)
    assert await listed_rows(stranger.api, _PATH) == {}

    await owner.api.post(_path(plain, "/unshare"))
    assert set(await listed_rows(on_b, _PATH)) == {secret}
    assert await refusal_of(on_b, "GET", _path(plain)) == (404, out_of_reach("variable", plain))


async def test_a_viewer_reads_what_is_shared_with_them_and_makes_none(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, viewer = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq, "viewer")
    name = await _make(owner, uniq, "for the viewer")
    await owner.api.post(_path(name, "/share"), json={"with": [viewer.principal]})

    assert (await viewer.api.get(_path(name)))["value"] == "for the viewer"
    unmade = uniq("var").upper()
    refused, _text = await refusal_of(viewer.api, "POST", _PATH, json={"name": unmade, "value": "x", "secret": False})
    assert refused == 403
    assert set(await listed_rows(viewer.api, _PATH)) == {name}


async def test_an_administrator_reads_that_it_stands_and_no_value(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, sharee = await _member(stack, uniq), await _member(stack, uniq)
    admin = await _member(stack, uniq, "admin")
    value = uniq("only-the-owner-s")
    name = await _make(owner, uniq, value)

    (row,) = await team_things_rows(admin.api, owners=[owner.principal], kind=_KIND)
    assert (row["name"], row["owner"], row["enabled"]) == (name, owner.principal, True)
    assert value not in repr(row)
    assert await refusal_of(admin.api, "GET", _path(name)) == (404, out_of_reach("variable", name))
    await _refused_as_not_theirs(admin.api, name)

    await act_on_team_thing(admin.api, _KIND, name, "disable")
    await owner.api.post(_path(name, "/share"), json={"with": [sharee.principal]})
    assert await listed_rows(sharee.api, _PATH) == {}
    view = await owner.api.get(_path(name))
    assert (view["enabled"], view["value"]) == (False, value)
    await act_on_team_thing(admin.api, _KIND, name, "enable")
    assert (await sharee.api.get(_path(name)))["value"] == value


# -- a change of owner -----------------------------------------------------------------------------


@pytest.mark.parametrize("act", ["transfer", "keep"])
async def test_a_secret_that_changes_owner_has_no_value_until_its_new_owner_enters_one(
    ownership_stack: TaiStack, uniq: Callable[[str], str], act: str
) -> None:
    stack = ownership_stack
    former, admin = await _member(stack, uniq), await _member(stack, uniq, "admin")
    secret, plain = await _make(former, uniq, uniq("sealed"), secret=True), await _make(former, uniq, "carried")

    if act == "transfer":
        for name in (secret, plain):
            await act_on_team_thing(admin.api, _KIND, name, "transfer")
        assert await listed_rows(former.api, _PATH) == {}
    else:
        await _remove(admin, former, "keep")

    rows = await listed_rows(admin.api, _PATH)
    assert {name: (rows[name]["value"], rows[name]["has_value"]) for name in (secret, plain)} == {
        secret: (None, False),
        plain: ("carried", True),
    }
    for name in (secret, plain):
        row = rows[name]
        assert (row["owner"], row["transferred_by"], row["visibility"]) == (admin.principal, admin.principal, "private")
        assert row["transferred_at"] is not None
    assert _sealed(stack, secret) == (None, None)

    await admin.api.put(_path(secret), json={"value": uniq("entered")})
    entered = await admin.api.at(stack.base_url(stack.port_b)).get(_path(secret))
    assert (entered["secret"], entered["value"], entered["has_value"]) == (True, None, True)


async def test_an_account_s_variables_deleted_with_it_leave_their_names_free(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    ended, admin = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq, "admin")
    name = await _make(ended, uniq, uniq("sealed"), secret=True)

    await _remove(admin, ended, "delete")

    theirs = team_things_query(owners=[ended.principal], kind=_KIND)
    assert await refusal_of(admin.api, "GET", theirs) == (404, f"principal {ended.principal} does not exist")
    await admin.api.post(_PATH, json={"name": name, "value": "free", "secret": False})
    assert (await admin.api.get(_path(name)))["value"] == "free"


# -- the command line ------------------------------------------------------------------------------


async def test_the_command_group_sets_reads_shares_and_deletes(
    ownership_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = ownership_stack
    owner, sharee = await _member(stack, uniq), await _member(stack, uniq)
    _, token = await mint_owned(owner.api, uniq)
    plain, piped, secret = [uniq(prefix).upper() for prefix in ("plain", "piped", "secret")]
    first, second = uniq("first-secret"), uniq("second-secret")

    def tai(*args: str, stdin: str | None = None) -> CompletedProcess[str]:
        return run_tai(stack.origin(), token, tmp_path, "variables", *args, json_flag=False, stdin=stdin)

    assert cli_text(tai("set", plain, "--value", "north")) == f"Created {plain}\n"
    assert (await owner.api.get(_path(plain)))["value"] == "north"
    lines = tmp_path / "lines.txt"
    lines.write_bytes(_LINES.encode())
    assert cli_text(tai("set", plain, "--value-file", str(lines))) == f"Replaced {plain}\n"
    assert (await owner.api.get(_path(plain)))["value"] == _LINES
    assert cli_text(tai("set", piped, "-", stdin="one\ntwo\n")) == f"Created {piped}\n"
    assert (await owner.api.get(_path(piped)))["value"] == "one\ntwo\n"

    assert cli_text(tai("set", secret, "--secret", "-", stdin=first)) == f"Created {secret}\n"
    assert cli_text(tai("set", secret, "--value", second)) == f"Replaced {secret}\n"
    assert cli_refusal(tai("set", secret, "--secret", "--value", "x"), 409) == f"variable {secret} already exists"
    shown = table_fields(cli_text(tai("get", secret)))
    assert (shown["name"], shown["secret"], "value" in shown) == (secret, "true", False)
    assert table_fields(cli_text(tai("get", piped)))["value"] == "one two"
    listing = cli_text(tai("list"))
    rows = {row["name"]: row for row in table_rows(listing)}
    assert set(rows) == {plain, piped, secret}
    assert (rows[secret]["value"], rows[secret]["has_value"]) == ("", "true")
    assert first not in listing
    assert second not in listing

    cli_text(tai("share", piped, "--with", sharee.principal))
    assert (await sharee.api.get(_path(piped)))["value"] == "one\ntwo\n"
    cli_text(tai("unshare", piped))
    assert await listed_rows(sharee.api, _PATH) == {}
    cli_text(tai("delete", piped))
    assert cli_refusal(tai("get", piped), 404) == out_of_reach("variable", piped)


async def test_the_command_line_says_a_variable_has_no_value(
    ownership_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = ownership_stack
    former, admin = await _member(stack, uniq), await _member(stack, uniq, "admin")
    receiver = await _member(stack, uniq)
    _, token = await mint_owned(receiver.api, uniq)
    name = await _make(former, uniq, uniq("sealed"), secret=True)
    await act_on_team_thing(admin.api, _KIND, name, "transfer", to=receiver.principal)

    def printed(*args: str) -> str:
        return cli_text(run_tai(stack.origin(), token, tmp_path, "variables", *args, json_flag=False))

    assert table_fields(printed("get", name))["value"] == "has no value"
    assert [(row["name"], row["has_value"]) for row in table_rows(printed("list"))] == [(name, "false")]
    assert printed("set", name, "--value", uniq("entered")) == f"Replaced {name}\n"
    assert "value" not in table_fields(printed("get", name))


# -- the backup ------------------------------------------------------------------------------------


async def _exported(admin: ApiClient, *names: str) -> dict[str, Any]:
    """The backup of the variables ``names`` alone: the section's document, less every other variable's row."""
    response = await admin.request_raw("POST", "/api/backup/export", json={"sections": [_KIND]})
    assert response.status_code == 200, response.text
    document = response.json()
    rows = [row for row in document["sections"][_KIND] if row["name"] in names]
    assert {row["name"] for row in rows} == set(names)
    return {**document, "sections": {_KIND: rows}}


async def _imported(admin: ApiClient, document: dict[str, Any], mode: str) -> dict[str, Any]:
    """The section's report of an import of ``document`` under ``mode``."""
    body = {"document": document, "sections": [_KIND], "mode": mode}
    return (await admin.post("/api/backup/import", json=body))["sections"][_KIND]


async def test_the_section_is_secret_and_restored_before_the_connectors(ownership_stack: TaiStack) -> None:
    sections = {row["name"]: row["secret"] for row in await ownership_stack.api().get("/api/backup/sections")}

    assert sections[_KIND] is True
    assert list(sections).index(_KIND) < list(sections).index("connectors")


async def test_a_restore_writes_each_variable_as_archived_under_its_archived_owner(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack, root = ownership_stack, ownership_stack.api()
    owner, sharee = await _member(stack, uniq), await _member(stack, uniq)
    text = uniq("sealed-text")
    secret, plain = await _make(owner, uniq, text, secret=True), await _make(owner, uniq, _LINES)
    await owner.api.post(_path(plain, "/share"), json={"with": [sharee.principal]})
    before = await listed_rows(owner.api, _PATH)
    _, sealed = _sealed(stack, secret)
    assert sealed is not None

    document = await _exported(root, secret, plain)
    rows = {row["name"]: row for row in document["sections"][_KIND]}
    assert text not in repr(document)
    assert base64.b64encode(sealed).decode() in rows[secret].values()
    assert rows[plain]["value"] == _LINES

    for name in (secret, plain):
        await owner.api.delete(_path(name))
    restored = await _imported(root, document, "skip")
    assert (restored["errors"], restored["created"], restored["updated"]) == ([], 2, 0)
    assert await listed_rows(owner.api, _PATH) == before
    assert _sealed(stack, secret) == (None, sealed)
    assert (await sharee.api.get(_path(plain)))["value"] == _LINES


async def test_a_restore_leaves_or_replaces_the_variable_that_stands(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack, root = ownership_stack, ownership_stack.api()
    owner, admin = await _member(stack, uniq), await _member(stack, uniq, "admin")
    secret, plain = await _make(owner, uniq, uniq("sealed"), secret=True), await _make(owner, uniq, "archived")
    document, archived = await _exported(root, secret, plain), _sealed(stack, secret)
    await owner.api.put(_path(plain), json={"value": "since"})
    await act_on_team_thing(admin.api, _KIND, secret, "transfer")

    left = await _imported(root, document, "skip")
    assert (left["errors"], left["created"], left["updated"]) == ([], 0, 0)
    assert left["details"]["skipped_existing"] == 2
    assert (await owner.api.get(_path(plain)))["value"] == "since"
    assert _sealed(stack, secret) == (None, None)

    replaced = await _imported(root, document, "overwrite")
    assert (replaced["errors"], replaced["created"], replaced["updated"]) == ([], 0, 2)
    assert (await owner.api.get(_path(plain)))["value"] == "archived"
    view = await owner.api.get(_path(secret))
    assert (view["owner"], view["has_value"], view["transferred_by"]) == (owner.principal, True, None)
    assert _sealed(stack, secret) == archived


async def test_a_restore_reports_a_row_whose_name_breaks_the_law_and_restores_the_rest(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack, root = ownership_stack, ownership_stack.api()
    owner = await _member(stack, uniq)
    refused, kept = await _make(owner, uniq, "refused"), await _make(owner, uniq, "kept")
    document = await _exported(root, refused, kept)
    for name in (refused, kept):
        await owner.api.delete(_path(name))
    unlawful = refused.lower()
    for row in document["sections"][_KIND]:
        if row["name"] == refused:
            row["name"] = unlawful

    report = await _imported(root, document, "skip")

    assert (report["created"], report["updated"], report["skipped"]) == (1, 0, 1)
    (error,) = report["errors"]
    assert f"variable name {unlawful} must match {_NAME_LAW}" in error
    assert set(await listed_rows(owner.api, _PATH)) == {kept}
