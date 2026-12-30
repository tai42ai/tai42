"""The administrator's existence view: another maker's private and disabled team things, and nothing else of them.

Over ``ownership_stack`` (access control on, the fixture plugin's owned kinds loaded, the view's page
``OWNERSHIP_VIEW_PAGE_SIZE`` rows):

- another maker's private record of every registered team-thing kind — the core's, the template and the plugin's
  board — is one row ``{name, kind, owner, enabled}`` and nothing else;
- a shared enabled record, the caller's own enabled one and a personal kind's record are absent, the caller's own
  disabled one listed;
- the kind's own read answers the administrator ``404``;
- the rows run in ``(kind, name)`` order across two kinds' stores, page after page through ``next`` given back as
  ``after_kind`` and ``after_name``, ``next`` ``null`` on the last page its rows fill exactly, and one call names
  two principals of a person with ``owner`` twice;
- ``tai ownership team-things`` prints a page as a table, then the option of the next page, which pastes back;
- a stored file's row is keyed by its ``resource_id``;
- a member's read is refused ``403``.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import OWNERSHIP_VIEW_PAGE_SIZE
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_text, run_tai, table_rows
from tai42_e2e.team_things import act_on_team_thing, team_things_page, team_things_rows

from ._ownership_support import (
    FILES,
    NOTEBOOK_KIND_KEY,
    PRESETS,
    SCHEDULES,
    TEAM_THING_KEYS,
    create_owned,
    create_plugin_record,
    create_team_thing,
    seed_principal,
    seed_team_thing_maker,
    sign_in_person,
    slug,
    two_principals_of_a_member,
)

pytestmark = pytest.mark.needs("kind:identity", "kind:accounts", "setting:seeded-access-control", "probe-tools")

_ROW_FIELDS = {"name", "kind", "owner", "enabled"}


@pytest.mark.parametrize("kind_key", TEAM_THING_KEYS)
async def test_another_maker_s_private_record_of_every_team_thing_kind_is_one_row_and_nothing_else(
    ownership_stack: TaiStack, uniq: Callable[[str], str], kind_key: str
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_team_thing_maker(stack, uniq, kind_key)
    name = await create_team_thing(stack, kind_key, maker, slug(uniq, "private"))

    rows = await team_things_rows(admin.key, owners=[maker.owner_id], kind=kind_key)

    assert rows == [{"name": name, "kind": kind_key, "owner": maker.owner_id, "enabled": True}]
    assert set(rows[0]) == _ROW_FIELDS


async def test_shared_enabled_own_enabled_and_personal_records_are_absent_and_the_own_disabled_one_listed(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = await sign_in_person(stack, uniq, role="editor")
    shared, notebook = slug(uniq, "shared"), slug(uniq, "notebook")
    await PRESETS.create(maker.account, shared, None, {}, 200)
    await PRESETS.share(maker.account, shared, "*")
    await create_plugin_record(stack, maker.token, "notebook", notebook)
    own_enabled, own_disabled = slug(uniq, "own-enabled"), slug(uniq, "own-disabled")
    await PRESETS.create(admin.key, own_enabled, None, {}, 200)
    await PRESETS.create(admin.key, own_disabled, None, {}, 200)
    # The administrator's own record comes to be disabled by a second administrator's act.
    other_admin = await sign_in_person(stack, uniq, role="admin")
    await act_on_team_thing(other_admin.key, PRESETS.kind_key, own_disabled, "disable")

    maker_rows = await team_things_rows(admin.key, owners=[maker.principal])
    assert shared not in {row["name"] for row in maker_rows}
    assert notebook not in {row["name"] for row in maker_rows}
    assert NOTEBOOK_KIND_KEY not in {row["kind"] for row in maker_rows}
    own_rows = await team_things_rows(admin.key, owners=[admin.principal], kind=PRESETS.kind_key)
    assert own_rows == [{"name": own_disabled, "kind": PRESETS.kind_key, "owner": admin.principal, "enabled": False}]


async def test_the_kind_s_own_read_answers_the_administrator_404(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    name = slug(uniq, "unread")
    await create_owned(stack, PRESETS, maker, name)

    assert [row["name"] for row in await team_things_rows(admin.key, owners=[maker.owner_id])] == [name]
    await admin.key.get(PRESETS.resource(name), expect=404)


async def test_the_view_pages_across_two_kinds_stores_in_kind_then_name_order(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    presets = sorted(slug(uniq, "paged-preset") for _ in range(OWNERSHIP_VIEW_PAGE_SIZE))
    schedules = sorted(slug(uniq, "paged-schedule") for _ in range(OWNERSHIP_VIEW_PAGE_SIZE))
    for name in presets:
        await create_owned(stack, PRESETS, maker, name)
    for name in schedules:
        await create_owned(stack, SCHEDULES, maker, name)
    expected = sorted(
        [(PRESETS.kind_key, name) for name in presets] + [(SCHEDULES.kind_key, name) for name in schedules]
    )

    first = await team_things_page(admin.key, owners=[maker.owner_id])
    assert [(row["kind"], row["name"]) for row in first["items"]] == expected[:OWNERSHIP_VIEW_PAGE_SIZE]
    assert first["next"] == {
        "kind": expected[OWNERSHIP_VIEW_PAGE_SIZE - 1][0],
        "name": expected[OWNERSHIP_VIEW_PAGE_SIZE - 1][1],
    }
    second = await team_things_page(admin.key, owners=[maker.owner_id], after=first["next"])
    assert [(row["kind"], row["name"]) for row in second["items"]] == expected[OWNERSHIP_VIEW_PAGE_SIZE:]
    assert second["next"] is None
    rows = await team_things_rows(admin.key, owners=[maker.owner_id])
    assert [(row["kind"], row["name"]) for row in rows] == expected

    refused = await admin.key.get(
        f"/api/ownership/team-things?owner={maker.owner_id}&after_kind={PRESETS.kind_key}", expect=400
    )
    assert refused["error"] == "after_kind and after_name are given together", refused


@pytest.mark.needs("cli")
async def test_the_cli_prints_a_page_and_the_option_that_reads_the_next_one(
    ownership_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    names = sorted(slug(uniq, "printed-preset") for _ in range(OWNERSHIP_VIEW_PAGE_SIZE + 1))
    for name in names:
        await create_owned(stack, PRESETS, maker, name)
    await act_on_team_thing(admin.key, PRESETS.kind_key, names[-1], "disable")

    def page(*after: str) -> str:
        view = ["ownership", "team-things", "--owner", maker.owner_id, "--kind", PRESETS.kind_key, *after]
        return cli_text(run_tai(stack.origin(stack.port_a), admin.token, tmp_path, *view, json_flag=False))

    def row(name: str, enabled: str) -> dict[str, str]:
        return {"kind": PRESETS.kind_key, "name": name, "owner": maker.owner_id, "enabled": enabled}

    first, _, next_line = page().rstrip("\n").rpartition("\n")
    rows = table_rows(first)
    assert list(rows[0]) == ["kind", "name", "owner", "enabled"]
    assert rows == [row(name, "true") for name in names[:OWNERSHIP_VIEW_PAGE_SIZE]]
    last_printed = names[OWNERSHIP_VIEW_PAGE_SIZE - 1]
    assert next_line == f"next: --after {PRESETS.kind_key} {last_printed}"
    assert table_rows(page(*shlex.split(next_line.removeprefix("next: ")))) == [row(names[-1], "false")]


async def test_one_call_lists_both_principals_of_a_person_with_owner_twice(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    root = stack.api()
    first, second = two_principals_of_a_member()
    names: dict[str, str] = {}
    for principal in (first, second):
        key = root.with_token((await mint_key_for(root, uniq, principal))[1])
        names[principal] = slug(uniq, "person-thing")
        await PRESETS.create(key, names[principal], None, {}, 200)

    rows = await team_things_rows(admin.key, owners=[first, second], kind=PRESETS.kind_key)

    listed = {(row["owner"], row["name"]) for row in rows}
    assert {(first, names[first]), (second, names[second])} <= listed


async def test_a_stored_file_s_row_is_keyed_by_its_resource_id(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    maker = seed_principal(stack, uniq)
    resource_id = f"{slug(uniq, 'folder')}/{slug(uniq, 'file')}.txt"
    await create_owned(stack, FILES, maker, resource_id)

    rows = await team_things_rows(admin.key, owners=[maker.owner_id], kind=FILES.kind_key)

    assert rows == [{"name": resource_id, "kind": FILES.kind_key, "owner": maker.owner_id, "enabled": True}]


async def test_a_member_s_read_of_the_view_is_refused(ownership_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    member = await sign_in_person(ownership_stack, uniq, role="editor")

    await team_things_page(member.key, expect=403)
    await team_things_page(member.account, expect=403)
