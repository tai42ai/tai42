"""What a caller reads of a state's holders.

A holder that is an owned record is named to a caller that may open the record; the others of its
kind read as one count holder. The delete's guard and the listing's count read every holder, whoever asks.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states.errors import DeclarationInUseError
from tai42_contract.states.ownership import StateOwnership
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.operations import states as states_ops
from tai42_skeleton.states.service.service import StatesService

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_reach import CALLER, bound_caller
from .._fakes.live_principals import every_owner_live
from .._fakes.owned_records import FixtureRecord, registered_records
from .fake_service_store import _STATE, fake_store_of

_OWN = FixtureRecord(owner=CALLER)
_OTHERS = FixtureRecord(owner="someone-else")
_SHARED = FixtureRecord(owner="someone-else", visibility="shared", shared_with=[CALLER])

_READS = {"presets": "read", "hooks": "read"}


@pytest.fixture(autouse=True)
def _one_principal_and_no_library(monkeypatch: pytest.MonkeyPatch, empty_jq_library: None) -> None:
    """Each principal is its own and live."""
    every_owner_live(monkeypatch)


def _row(kind: str, name: str, tag: str, *, owned: bool = True) -> ReferenceHolder:
    return ReferenceHolder(kind=kind, tag=tag, name=name, summary=_line(kind, name), owned_kind=tag if owned else None)


def _line(kind: str, name: str) -> str:
    return f"{kind} {name!r} binds state 'alerts'"


def _count(kind: str, tag: str, count: int, why: str) -> ReferenceHolder:
    return ReferenceHolder(kind=kind, tag=tag, name=tag, locator={"count": count}, summary=f"{kind}: {count} {why}")


async def _bound_state(monkeypatch: pytest.MonkeyPatch, svc: StatesService, rows: list[ReferenceHolder]) -> None:
    async def lister(_states: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        return {"alerts": rows}

    monkeypatch.setattr(states_ops, "states_facet", lambda: svc)
    await svc.put_declaration(_STATE)
    fake_store_of(svc).own_state("alerts", StateOwnership(owner=CALLER))
    svc.register_consumer_lister("fixture", lister)


async def _read() -> list[ReferenceHolder]:
    served: list[dict[str, Any]] = await states_ops.state_consumers("alerts")
    return [ReferenceHolder.model_validate(row) for row in served]


async def test_two_people_read_each_their_own_preset_and_the_other_s_as_a_count(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    rows = [_row("preset", "greeter", "presets"), _row("preset", "ledger", "presets")]
    await _bound_state(monkeypatch, unbound_svc, rows)
    registered_records(monkeypatch, {"presets": {"greeter": _OWN, "ledger": _OTHERS}})
    with bound_caller(monkeypatch, _READS):
        assert await _read() == [rows[0], _count("preset", "presets", 1, "you may not read")]
    registered_records(monkeypatch, {"presets": {"greeter": _OTHERS, "ledger": _OWN}})
    with bound_caller(monkeypatch, _READS):
        assert await _read() == [_count("preset", "presets", 1, "you may not read"), rows[1]]


async def test_a_shared_record_is_named_while_the_role_reads_its_kind_s_feature(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    rows = [_row("relay", "greeter", "presets")]
    await _bound_state(monkeypatch, unbound_svc, rows)
    registered_records(monkeypatch, {"presets": {"greeter": _SHARED}})
    with bound_caller(monkeypatch, _READS):
        assert await _read() == rows
    with bound_caller(monkeypatch, {"states": "write", "hooks": "read"}):
        assert await _read() == [_count("relay", "presets", 1, "not readable with your role")]


async def test_each_kind_reads_as_one_count_and_a_holder_of_no_owned_kind_as_it_is(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    plain = _row("relay", "main", "hooks", owned=False)
    rows = [
        _row("hook", "nightly", "hooks"),
        plain,
        _row("preset", "greeter", "presets"),
        _row("hook", "hourly", "hooks"),
    ]
    await _bound_state(monkeypatch, unbound_svc, rows)
    registered_records(monkeypatch, {"presets": {"greeter": _OTHERS}, "hooks": {"nightly": _OTHERS, "hourly": _OTHERS}})
    with bound_caller(monkeypatch, _READS):
        assert await _read() == [
            _count("hook", "hooks", 2, "you may not read"),
            plain,
            _count("preset", "presets", 1, "you may not read"),
        ]


async def test_every_consumer_is_named_with_access_control_off(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    set_access_control(monkeypatch, enable=False)
    rows = [_row("preset", "greeter", "presets")]
    await _bound_state(monkeypatch, unbound_svc, rows)
    registered_records(monkeypatch, {"presets": {"greeter": _OTHERS}})
    assert await _read() == rows


async def test_a_consumer_of_an_owned_kind_no_store_registered_raises(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    await _bound_state(monkeypatch, unbound_svc, [_row("preset", "greeter", "presets")])
    registered_records(monkeypatch, {})
    with bound_caller(monkeypatch, _READS), pytest.raises(KeyError, match="unknown owned kind 'presets'"):
        await _read()


async def test_the_delete_s_refusal_names_what_the_caller_may_open_and_counts_the_others(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    rows = [
        _row("preset", "greeter", "presets"),
        _row("preset", "ledger", "presets"),
        _row("hook", "nightly", "hooks"),
        _row("preset", "digest", "presets"),
    ]
    await _bound_state(monkeypatch, unbound_svc, rows)
    registered_records(
        monkeypatch,
        {"presets": {"greeter": _OTHERS, "ledger": _OTHERS, "digest": _OWN}, "hooks": {"nightly": _OWN}},
    )
    with bound_caller(monkeypatch, _READS), pytest.raises(DeclarationInUseError) as refused:
        await unbound_svc.delete_declaration("alerts")
    assert str(refused.value) == (
        "state 'alerts' cannot be deleted — held by:\n"
        "- preset: 2 you may not read\n"
        "- hook 'nightly' binds state 'alerts'\n"
        "- preset 'digest' binds state 'alerts'\n"
        "remove those references first; the others need their owners"
    )
    told = [_count("preset", "presets", 2, "you may not read"), rows[2], rows[3]]
    assert refused.value.extra == {"holders": [holder.model_dump() for holder in told]}


async def test_a_consumer_the_caller_may_not_open_blocks_the_delete_and_is_counted(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    await _bound_state(monkeypatch, unbound_svc, [_row("preset", "greeter", "presets")])
    registered_records(monkeypatch, {"presets": {"greeter": _OTHERS}})
    with bound_caller(monkeypatch, _READS):
        with pytest.raises(DeclarationInUseError) as refused:
            await unbound_svc.delete_declaration("alerts")
        assert (await unbound_svc.stats("alerts"))["consumers"] == 1
        assert await unbound_svc.get_declaration("alerts") is not None
    assert str(refused.value) == (
        "state 'alerts' cannot be deleted — held by:\n"
        "- preset: 1 you may not read\n"
        "ask their owners to remove those references first"
    )
