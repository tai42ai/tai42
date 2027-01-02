"""The session's pure rules: the ended predicate, the idle definition, whether a turn runs or waits, whether the
engine stays up between turns, a kind's declarations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, override

import pytest
from tai42_contract.sessions import SessionRecord
from tests.operations.sessions._kinds import NeutralKind

from tai42_skeleton.sessions.actor.engine import engine_down_between_turns, engine_wanted_between_turns
from tai42_skeleton.sessions.actor.held import Hold
from tai42_skeleton.sessions.ended import deadline_passed_unwritten, ended_detail, has_ended, state_read
from tai42_skeleton.sessions.idle import idle_by_record, last_activity
from tai42_skeleton.sessions.kind_reads import KindDeclarationError, read_engine_hosts, read_state_lifetime
from tai42_skeleton.sessions.turn_runs import turn_runs_or_waits

from .conftest import held_session

_NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
_ID = "0b9e4c7e-0000-4000-8000-000000000001"


def _record(**over: Any) -> SessionRecord:
    fields: dict[str, Any] = {
        "owner": "p-1",
        "id": _ID,
        "key": None,
        "origin": None,
        "forked_from": None,
        "agent": "assistant",
        "agent_version": 1,
        "built_version": 1,
        "started_builds": [],
        "kind": "neutral",
        "state": "idle",
        "keep_running": False,
        "sandbox_profile": "default",
        "network": "none",
        "cpu": None,
        "memory_mb": None,
        "disk_class": None,
        "idle_seconds": 1800,
        "sandbox_session_id": None,
        "opened_at": _NOW - timedelta(hours=2),
        "last_turn_at": None,
        "last_work_at": None,
        "last_files_at": None,
        "closed_at": None,
        "expires_at": _NOW + timedelta(days=1),
        "expiry_cause": "lifetime",
        "kind_state_until": None,
        "removal_at": None,
        "open_work": {},
        "holder": None,
        "lease_until": None,
    }
    return SessionRecord.model_validate({**fields, **over})


@pytest.mark.parametrize("state", ["opening", "idle", "running", "waiting", "failed"])
def test_a_session_past_its_deadline_reads_expired_whatever_its_open_state(state: str) -> None:
    record = _record(state=state, expires_at=_NOW - timedelta(seconds=1))
    assert state_read(record, _NOW) == "expired"
    assert has_ended(record, _NOW)
    assert deadline_passed_unwritten(record, _NOW)
    assert ended_detail(record, _NOW) == f"session {_ID} expired at {record.expires_at.isoformat()}"


@pytest.mark.parametrize("state", ["closing", "closed"])
def test_a_closing_or_closed_session_reads_as_it_is_whatever_its_deadline(state: str) -> None:
    record = _record(state=state, expires_at=_NOW - timedelta(days=3))
    assert state_read(record, _NOW) == state
    assert not deadline_passed_unwritten(record, _NOW)
    assert ended_detail(record, _NOW) == f"session {_ID} is {state}"


def test_a_session_before_its_deadline_has_not_ended() -> None:
    record = _record(state="running")
    assert state_read(record, _NOW) == "running"
    assert not has_ended(record, _NOW)
    assert ended_detail(record, _NOW) is None


def test_idle_reads_the_latest_of_the_three_clocks_against_the_idle_limit() -> None:
    files = _NOW - timedelta(minutes=10)
    record = _record(last_turn_at=_NOW - timedelta(hours=1), last_files_at=files)
    assert last_activity(record) == files
    assert not idle_by_record(record, _NOW)
    assert idle_by_record(record, _NOW + timedelta(minutes=21))


def test_a_session_with_open_work_or_a_turn_is_never_idle() -> None:
    assert not idle_by_record(_record(open_work={"w-1": 1}), _NOW)
    assert not idle_by_record(_record(state="waiting"), _NOW)
    assert idle_by_record(_record(state="expired", expires_at=_NOW - timedelta(days=1)), _NOW)


class _Kind(NeutralKind):
    """A kind whose declarations answer what a test gives, whatever its type."""

    def __init__(self, hosts: object = None, lifetime: object = None) -> None:
        super().__init__()
        self._hosts = hosts
        self.state_lifetime_seconds = None if lifetime is None else self._lifetime
        self._lifetime_value = lifetime

    @override
    def engine_hosts(self) -> Any:
        if isinstance(self._hosts, Exception):
            raise self._hosts
        return self._hosts

    def _lifetime(self) -> Any:
        if isinstance(self._lifetime_value, Exception):
            raise self._lifetime_value
        return self._lifetime_value


@pytest.mark.parametrize(
    ("state", "runs_or_waits"),
    [
        ("opening", False),
        ("idle", False),
        ("running", True),
        ("waiting", True),
        ("failed", False),
        ("expired", False),
        ("closing", False),
        ("closed", False),
    ],
)
def test_a_turn_runs_or_waits_while_the_record_reads_running_or_waiting(state: str, runs_or_waits: bool) -> None:
    assert turn_runs_or_waits(_record(state=state)) is runs_or_waits


@pytest.mark.parametrize(
    ("state", "keep_running", "open_work", "held_up"),
    [
        ("idle", True, {}, True),
        ("idle", False, {}, False),
        ("idle", False, {"w-1": 1}, True),
        ("failed", True, {}, False),
        ("failed", False, {}, False),
        ("failed", True, {"w-1": 1}, True),
    ],
)
def test_keep_running_holds_the_engine_up_between_turns_only_where_the_session_has_not_failed(
    state: str, keep_running: bool, open_work: dict[str, int], held_up: bool
) -> None:
    record = _record(
        state=state, keep_running=keep_running, open_work=open_work, expires_at=datetime.now(UTC) + timedelta(days=1)
    )
    held = held_session(Hold("t-1"), record=record)
    assert (engine_wanted_between_turns(held), engine_down_between_turns(held)) == (held_up, not held_up)


def test_a_kind_declares_its_engine_hosts_as_a_list_of_strings() -> None:
    assert read_engine_hosts(_Kind(hosts=["models.example"])) == ["models.example"]


@pytest.mark.parametrize(
    ("hosts", "text"),
    [
        ("models.example", "'models.example'"),
        ([1], "[1]"),
        (RuntimeError("no config"), "no config"),
    ],
)
def test_an_invalid_engine_hosts_declaration_is_refused_naming_the_kind(hosts: object, text: str) -> None:
    with pytest.raises(KindDeclarationError) as raised:
        read_engine_hosts(_Kind(hosts=hosts))
    assert str(raised.value) == f"agent kind neutral declares no valid engine hosts: {text}"


def test_an_engine_hosts_declaration_that_raises_is_refused_with_its_raise_as_the_cause() -> None:
    raised_by_kind = RuntimeError("no config")
    with pytest.raises(KindDeclarationError) as raised:
        read_engine_hosts(_Kind(hosts=raised_by_kind))
    assert raised.value.__cause__ is raised_by_kind


def test_a_kind_declaring_no_state_lifetime_answers_none() -> None:
    assert read_state_lifetime(_Kind()) is None
    assert read_state_lifetime(_Kind(lifetime=3600)) == 3600


@pytest.mark.parametrize(("lifetime", "text"), [(0, "0"), (True, "True"), ("1", "'1'"), (ValueError("x"), "x")])
def test_an_invalid_state_lifetime_is_refused_naming_the_kind(lifetime: object, text: str) -> None:
    with pytest.raises(KindDeclarationError) as raised:
        read_state_lifetime(_Kind(lifetime=lifetime))
    assert str(raised.value) == f"agent kind neutral declares no valid state lifetime: {text}"
