"""The refusal and the preview over holders render the acting caller's view of them.

A holder under a feature tag the caller's role may not read, or a record of an owned kind
outside the caller's reach, is shown as one count per kind, never by name; the refusal's last
line says who can clear what the caller cannot.
"""

from __future__ import annotations

import pytest
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.operations.holders import holders_preview
from tai42_skeleton.ownership.holders import holders_refusal
from tai42_skeleton.tools import holder_kinds

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_reach import CALLER, bound_caller, level_route
from .._fakes.owned_records import FixtureRecord, registered_records

_HEAD = "file jq/gate cannot be deleted"
_TAIL = "remove those references first"

_PRINCIPALS = [
    holder_kinds.PRINCIPAL.holder(name=user, summary=f"principal {user!r} names 'jq/gate'") for user in ("alice", "bob")
]
_ROLE = holder_kinds.ROLE.holder(name="viewer", summary="role 'viewer' names 'jq/gate'")
_HOOK = holder_kinds.HOOK.holder(name="nightly", summary="hook 'nightly' names 'jq/gate'")
_SCHEDULE = holder_kinds.SCHEDULE.holder(name="hourly", summary="schedule 'hourly' names 'jq/gate'")


_OWN = FixtureRecord(owner=CALLER)


@pytest.fixture(autouse=True)
def _the_caller_owns_the_hook_and_the_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    registered_records(monkeypatch, {"hooks": {"nightly": _OWN}, "schedules": {"hourly": _OWN}})


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    set_access_control(monkeypatch, enable=True)


def _count(kind: holder_kinds.HolderKind, count: int, why: str = "not readable with your role") -> ReferenceHolder:
    return ReferenceHolder(
        kind=kind.kind, tag=kind.tag, name=kind.tag, locator={"count": count}, summary=f"{kind.kind}: {count} {why}"
    )


def _hidden(kind: holder_kinds.HolderKind, count: int) -> ReferenceHolder:
    return _count(kind, count, "you may not read")


async def test_every_holder_withheld_reads_who_can_remove_them(monkeypatch: pytest.MonkeyPatch) -> None:
    holders = [_PRINCIPALS[0], _ROLE, _HOOK, _PRINCIPALS[1]]
    with bound_caller(monkeypatch, {"presets": "write"}):
        refused = await holders_refusal(_HEAD, holders, _TAIL)
    assert str(refused) == (
        f"{_HEAD} — held by:\n"
        "- principal: 2 not readable with your role\n"
        "- role: 1 not readable with your role\n"
        "- hook: 1 not readable with your role\n"
        "ask someone with access to 'access-control' and 'hooks' to remove those references first"
    )
    assert refused.extra == {
        "holders": [
            _count(holder_kinds.PRINCIPAL, 2).model_dump(),
            _count(holder_kinds.ROLE, 1).model_dump(),
            _count(holder_kinds.HOOK, 1).model_dump(),
        ]
    }
    assert not any(name in str(refused) + repr(refused.extra) for name in ("alice", "bob", "viewer", "nightly"))


async def test_some_holders_withheld_read_the_named_ones_and_who_clears_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holders = [_HOOK, _PRINCIPALS[0], _SCHEDULE, _PRINCIPALS[1]]
    with bound_caller(monkeypatch, {"hooks": "read", "schedules": "write"}):
        refused = await holders_refusal(_HEAD, holders, _TAIL)
    assert str(refused) == (
        f"{_HEAD} — held by:\n"
        "- hook 'nightly' names 'jq/gate'\n"
        "- principal: 2 not readable with your role\n"
        "- schedule 'hourly' names 'jq/gate'\n"
        "remove those references first; the others need someone with access to 'access-control'"
    )
    assert refused.extra == {
        "holders": [_HOOK.model_dump(), _count(holder_kinds.PRINCIPAL, 2).model_dump(), _SCHEDULE.model_dump()]
    }


async def test_every_holder_readable_reads_each_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    with bound_caller(monkeypatch, {"hooks": "read", "schedules": "read"}):
        refused = await holders_refusal(_HEAD, [_HOOK, _SCHEDULE], _TAIL)
    assert str(refused) == (
        f"{_HEAD} — held by:\n"
        "- hook 'nightly' names 'jq/gate'\n"
        "- schedule 'hourly' names 'jq/gate'\n"
        "remove those references first"
    )
    assert refused.extra == {"holders": [_HOOK.model_dump(), _SCHEDULE.model_dump()]}


async def test_an_admin_reads_every_holder_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    holders = [_PRINCIPALS[0], _ROLE, _HOOK]
    with bound_caller(monkeypatch, admin=True):
        refused = await holders_refusal(_HEAD, holders, _TAIL)
        preview = await holders_preview("delete", holders)
    assert str(refused).endswith("\nremove those references first")
    assert refused.extra == {"holders": [holder.model_dump() for holder in holders]}
    assert preview == {"action": "delete", "holders": [holder.model_dump() for holder in holders]}


async def test_the_preview_reads_the_same_view_the_refusal_does(monkeypatch: pytest.MonkeyPatch) -> None:
    holders = [_HOOK, _PRINCIPALS[0], _PRINCIPALS[1]]
    with bound_caller(monkeypatch, {"hooks": "read"}):
        preview = await holders_preview("rename", holders)
        refused = await holders_refusal(_HEAD, holders, _TAIL)
    assert preview == {"action": "rename", **refused.extra}
    assert preview["holders"] == [_HOOK.model_dump(), _count(holder_kinds.PRINCIPAL, 2).model_dump()]


@pytest.mark.usefixtures("gate_on")
async def test_no_caller_bound_reads_every_holder_as_a_count() -> None:
    refused = await holders_refusal(_HEAD, [_HOOK, _SCHEDULE], _TAIL)
    assert str(refused) == (
        f"{_HEAD} — held by:\n"
        "- hook: 1 not readable with your role\n"
        "- schedule: 1 not readable with your role\n"
        "ask someone with access to 'hooks' and 'schedules' to remove those references first"
    )


@pytest.mark.usefixtures("gate_on")
async def test_a_holder_whose_record_is_out_of_the_caller_s_reach_reads_as_a_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registered_records(monkeypatch, {"hooks": {"nightly": FixtureRecord(owner="someone-else")}})
    with bound_caller(monkeypatch, {"hooks": "write"}):
        refused = await holders_refusal(_HEAD, [_HOOK], _TAIL)
    assert str(refused) == (
        f"{_HEAD} — held by:\n- hook: 1 you may not read\nask their owners to remove those references first"
    )
    assert refused.extra == {"holders": [_hidden(holder_kinds.HOOK, 1).model_dump()]}
    assert "nightly" not in str(refused) + repr(refused.extra)


@pytest.mark.usefixtures("gate_on")
async def test_a_holder_the_caller_owns_or_is_an_enabled_sharee_of_reads_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = FixtureRecord(owner="someone-else", visibility="shared", shared_with=[CALLER])
    registered_records(monkeypatch, {"hooks": {"nightly": shared}, "schedules": {"hourly": _OWN}})
    with bound_caller(monkeypatch, {"hooks": "read", "schedules": "read"}):
        refused = await holders_refusal(_HEAD, [_HOOK, _SCHEDULE], _TAIL)
    assert refused.extra == {"holders": [_HOOK.model_dump(), _SCHEDULE.model_dump()]}
    assert str(refused).endswith("\nremove those references first")


@pytest.mark.usefixtures("gate_on")
@pytest.mark.parametrize(
    "records",
    [
        {"nightly": FixtureRecord(owner="someone-else", visibility="shared", shared_with=[CALLER], enabled=False)},
        {},
    ],
    ids=["a disabled shared record", "no record of the name"],
)
async def test_a_holder_with_no_record_the_caller_reads_reads_as_a_count(
    monkeypatch: pytest.MonkeyPatch, records: dict[str, FixtureRecord]
) -> None:
    registered_records(monkeypatch, {"hooks": records})
    with bound_caller(monkeypatch, {"hooks": "read"}):
        preview = await holders_preview("delete", [_HOOK])
    assert preview == {"action": "delete", "holders": [_hidden(holder_kinds.HOOK, 1).model_dump()]}


@pytest.mark.usefixtures("gate_on")
async def test_holders_withheld_by_the_role_and_by_reach_read_who_clears_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registered_records(
        monkeypatch, {"hooks": {"nightly": FixtureRecord(owner="someone-else")}, "schedules": {"hourly": _OWN}}
    )
    holders = [_PRINCIPALS[0], _HOOK, _SCHEDULE]
    with bound_caller(monkeypatch, {"hooks": "read", "schedules": "read"}):
        refused = await holders_refusal(_HEAD, holders, _TAIL)
        preview = await holders_preview("delete", holders)
    assert str(refused) == (
        f"{_HEAD} — held by:\n"
        "- principal: 1 not readable with your role\n"
        "- hook: 1 you may not read\n"
        "- schedule 'hourly' names 'jq/gate'\n"
        "remove those references first; the others need someone with access to 'access-control' or their owners"
    )
    assert preview == {"action": "delete", **refused.extra}
    assert preview["holders"] == [
        _count(holder_kinds.PRINCIPAL, 1).model_dump(),
        _hidden(holder_kinds.HOOK, 1).model_dump(),
        _SCHEDULE.model_dump(),
    ]


@pytest.mark.usefixtures("gate_on")
async def test_every_holder_withheld_by_the_role_and_by_reach_asks_both(monkeypatch: pytest.MonkeyPatch) -> None:
    registered_records(monkeypatch, {"hooks": {"nightly": FixtureRecord(owner="someone-else")}})
    with bound_caller(monkeypatch, {"hooks": "read"}):
        refused = await holders_refusal(_HEAD, [_ROLE, _HOOK], _TAIL)
    assert str(refused).endswith(
        "\nask someone with access to 'access-control' or their owners to remove those references first"
    )


@pytest.mark.usefixtures("gate_on")
async def test_an_admin_reads_a_record_out_of_its_reach_as_a_count(monkeypatch: pytest.MonkeyPatch) -> None:
    registered_records(monkeypatch, {"hooks": {"nightly": FixtureRecord(owner="someone-else")}})
    with bound_caller(monkeypatch, admin=True):
        preview = await holders_preview("delete", [_HOOK])
    assert preview["holders"] == [_hidden(holder_kinds.HOOK, 1).model_dump()]


@pytest.mark.usefixtures("gate_on")
async def test_holders_of_one_kind_the_caller_reads_are_named_beside_the_count_of_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    others = FixtureRecord(owner="someone-else")
    registered_records(monkeypatch, {"hooks": {"nightly": _OWN, "weekly": others, "monthly": others, "daily": _OWN}})
    weekly, monthly, daily = (
        holder_kinds.HOOK.holder(name=name, summary=f"hook {name!r} names 'jq/gate'")
        for name in ("weekly", "monthly", "daily")
    )
    with bound_caller(monkeypatch, {"hooks": "read"}):
        refused = await holders_refusal(_HEAD, [_HOOK, weekly, monthly, daily], _TAIL)
    assert refused.extra == {
        "holders": [_HOOK.model_dump(), _hidden(holder_kinds.HOOK, 2).model_dump(), daily.model_dump()]
    }
    assert str(refused) == (
        f"{_HEAD} — held by:\n"
        "- hook 'nightly' names 'jq/gate'\n"
        "- hook: 2 you may not read\n"
        "- hook 'daily' names 'jq/gate'\n"
        "remove those references first; the others need their owners"
    )


async def test_a_holder_of_an_owned_kind_no_store_registered_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    registered_records(monkeypatch, {})
    with bound_caller(monkeypatch, {"hooks": "read"}), pytest.raises(KeyError, match="unknown owned kind 'hooks'"):
        await holders_preview("delete", [_HOOK])


@pytest.mark.usefixtures("gate_on")
@pytest.mark.parametrize(
    ("grants", "shown"),
    [
        ({"relay": "read", "presets": "read"}, True),
        ({"relay": "read"}, False),
        ({"presets": "read"}, False),
    ],
    ids=["both", "the holder's tag alone", "the kind's feature alone"],
)
async def test_a_shared_record_held_under_another_tag_is_read_with_its_kind_s_feature_and_the_tag(
    monkeypatch: pytest.MonkeyPatch, grants: dict[str, str], shown: bool
) -> None:
    record = FixtureRecord(owner="someone-else", visibility="shared", shared_with=[CALLER])
    registered_records(monkeypatch, {"presets": {"greeter": record}})
    holder = ReferenceHolder(
        kind="relay step", tag="relay", name="greeter", summary="step of 'greeter'", owned_kind="presets"
    )
    with level_route("relay"), bound_caller(monkeypatch, grants):
        preview = await holders_preview("delete", [holder])
    assert ("greeter" in repr(preview)) is shown
    assert len(preview["holders"]) == 1


@pytest.mark.usefixtures("gate_on")
async def test_a_holder_the_caller_reads_is_named_beside_the_count_of_its_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    others = FixtureRecord(owner="someone-else")
    registered_records(monkeypatch, {"hooks": {"nightly": _OWN, "hourly": others, "weekly": others}})
    holders = [
        holder_kinds.HOOK.holder(name=name, summary=f"hook {name!r}") for name in ("hourly", "nightly", "weekly")
    ]
    with bound_caller(monkeypatch, {"hooks": "read"}):
        refused = await holders_refusal(_HEAD, holders, _TAIL)
    assert str(refused) == (
        f"{_HEAD} — held by:\n"
        "- hook: 2 you may not read\n"
        "- hook 'nightly'\n"
        "remove those references first; the others need their owners"
    )
    assert refused.extra == {"holders": [_hidden(holder_kinds.HOOK, 2).model_dump(), holders[1].model_dump()]}
