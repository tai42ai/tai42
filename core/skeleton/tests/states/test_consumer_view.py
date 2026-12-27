"""What a caller reads of the consumers that bind a state.

A consumer that is an owned record is named to a caller that may open the record; the others of its
kind read as one count. The delete's guard and the listing's count read every consumer, whoever asks.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states.errors import DeclarationInUseError
from tai42_contract.states.models import ConsumerLink, ConsumerRow

from tai42_skeleton.operations import states as states_ops
from tai42_skeleton.states.service import StatesService

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_reach import CALLER, bound_caller
from .._fakes.owned_records import FixtureRecord, registered_records
from .fake_service_store import _STATE

_OWN = FixtureRecord(owner=CALLER)
_OTHERS = FixtureRecord(owner="someone-else")
_SHARED = FixtureRecord(owner="someone-else", visibility="shared", shared_with=[CALLER])

_READS = {"presets": "read", "hooks": "read"}


def _row(kind: str, name: str, owned_kind: str | None) -> ConsumerRow:
    return ConsumerRow(
        kind=kind, name=name, detail=f"binds {name}", link=ConsumerLink(token="presets"), owned_kind=owned_kind
    )


def _count(kind: str, count: int, why: str) -> ConsumerRow:
    return ConsumerRow(kind=kind, detail=f"{count} {why}", withheld=count)


async def _bound_state(monkeypatch: pytest.MonkeyPatch, svc: StatesService, rows: list[ConsumerRow]) -> None:
    async def lister(_state: str) -> list[ConsumerRow]:
        return rows

    monkeypatch.setattr(states_ops, "states_facet", lambda: svc)
    await svc.put_declaration(_STATE)
    svc.register_consumer_lister("fixture", lister)


async def _read() -> list[ConsumerRow]:
    served: list[dict[str, Any]] = await states_ops.state_consumers("alerts")
    return [ConsumerRow.model_validate(row) for row in served]


async def test_two_people_read_each_their_own_preset_and_the_other_s_as_a_count(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    rows = [_row("preset", "greeter", "presets"), _row("preset", "ledger", "presets")]
    await _bound_state(monkeypatch, unbound_svc, rows)
    registered_records(monkeypatch, {"presets": {"greeter": _OWN, "ledger": _OTHERS}})
    with bound_caller(monkeypatch, _READS):
        assert await _read() == [rows[0], _count("preset", 1, "you may not read")]
    registered_records(monkeypatch, {"presets": {"greeter": _OTHERS, "ledger": _OWN}})
    with bound_caller(monkeypatch, _READS):
        assert await _read() == [_count("preset", 1, "you may not read"), rows[1]]


async def test_a_shared_record_is_named_while_the_role_reads_its_kind_s_feature(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    rows = [_row("relay", "greeter", "presets")]
    await _bound_state(monkeypatch, unbound_svc, rows)
    registered_records(monkeypatch, {"presets": {"greeter": _SHARED}})
    with bound_caller(monkeypatch, _READS):
        assert await _read() == rows
    with bound_caller(monkeypatch, {"states": "write", "hooks": "read"}):
        assert await _read() == [_count("relay", 1, "not readable with your role")]


async def test_each_kind_reads_as_one_count_and_a_row_that_is_no_record_as_it_is(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    plain = _row("relay", "main", None)
    muted = ConsumerRow(kind="schedule", unavailable="no scheduling backend")
    rows = [
        _row("hook", "nightly", "hooks"),
        plain,
        _row("preset", "greeter", "presets"),
        muted,
        _row("hook", "hourly", "hooks"),
    ]
    await _bound_state(monkeypatch, unbound_svc, rows)
    registered_records(monkeypatch, {"presets": {"greeter": _OTHERS}, "hooks": {"nightly": _OTHERS, "hourly": _OTHERS}})
    with bound_caller(monkeypatch, _READS):
        assert await _read() == [
            _count("hook", 2, "you may not read"),
            plain,
            _count("preset", 1, "you may not read"),
            muted,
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
        "state 'alerts' is still bound by hook:nightly, preset: 2 you may not read, preset:digest"
        " — remove the binding(s) first; the others need their owners"
    )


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
        "state 'alerts' is still bound by preset: 1 you may not read — ask their owners to remove the binding(s) first"
    )
