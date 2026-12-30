"""Harness self-test: a seeded variable and sandbox profile are the rows the platform's stores read back, a secret's
value sealed under the stack's own key, whatever key the harness process itself holds."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any, cast

import pytest
from psycopg.types.json import Json
from pydantic import ValidationError
from tai42_kit.settings import judged_settings_env, reset_all_settings
from tai42_skeleton.connectors.oauth.crypto import ConnectorEncryptionConfigError, decrypt, ensure_kek

from tai42_e2e import seeded_records
from tai42_e2e.stack import TaiStack

# Pure harness self-test: it drives an in-memory stand-in for the stack's Postgres, never a stack.
pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

_STACK_KEY = b"s" * 32
_HARNESS_KEY = b"h" * 32
_STACK_ENV = {"CONNECTORS_KEK": base64.b64encode(_STACK_KEY).decode()}
_PRIVATE = {
    "owner": "alice",
    "visibility": "private",
    "enabled": True,
    "shared_with": None,
    "runs_as": None,
    "runs_as_fingerprint": None,
    "transferred_by": None,
    "transferred_at": None,
}


class _Connection:
    """A connection and its one cursor: the statements run, kept once they are committed."""

    def __init__(self, committed: list[tuple[str, tuple[Any, ...]]]) -> None:
        self._run: list[tuple[str, tuple[Any, ...]]] = []
        self._committed = committed

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def cursor(self) -> _Connection:
        return self

    def execute(self, statement: str, values: tuple[Any, ...]) -> None:
        self._run.append((statement, values))

    def commit(self) -> None:
        self._committed.extend(self._run)


@pytest.fixture
def committed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[Any, ...]]]:
    statements: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(seeded_records, "connect_stack_postgres", lambda resources: _Connection(statements))
    return statements


def _stack(env: dict[str, str]) -> TaiStack:
    return cast(TaiStack, SimpleNamespace(config=SimpleNamespace(env=env), resources=None))


def _row(statement: str, values: tuple[Any, ...]) -> dict[str, Any]:
    """The inserted row by its columns, a JSON column's value unwrapped."""
    columns = statement[statement.index("(") + 1 : statement.index(")")].split(", ")
    return {
        column: value.obj if isinstance(value, Json) else value for column, value in zip(columns, values, strict=True)
    }


def test_a_plain_variable_is_its_owner_s_private_row(committed: list[tuple[str, tuple[Any, ...]]]) -> None:
    seeded_records.seed_variable(_stack({}), "REGION", "north", owner="alice")

    [(statement, values)] = committed
    assert statement.startswith("INSERT INTO variables ")
    assert _row(statement, values) == {
        "name": "REGION",
        "secret": False,
        "value": "north",
        "sealed_value": None,
        "ownership": _PRIVATE,
    }


def test_a_secret_is_sealed_under_the_stack_s_key_and_the_harness_keeps_its_own(
    committed: list[tuple[str, tuple[Any, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONNECTORS_KEK", base64.b64encode(_HARNESS_KEY).decode())
    reset_all_settings()
    assert ensure_kek() == _HARNESS_KEY

    seeded_records.seed_variable(_stack(_STACK_ENV), "TOKEN", "hush", owner="alice", secret=True)

    assert ensure_kek() == _HARNESS_KEY
    [(statement, values)] = committed
    row = _row(statement, values)
    sealed = row.pop("sealed_value")
    assert row == {"name": "TOKEN", "secret": True, "value": None, "ownership": _PRIVATE}
    reset_all_settings()
    with judged_settings_env(_STACK_ENV):
        assert decrypt(sealed, aad="TOKEN") == b"hush"
    reset_all_settings()


def test_a_secret_on_a_stack_with_no_key_is_refused(committed: list[tuple[str, tuple[Any, ...]]]) -> None:
    with pytest.raises(ConnectorEncryptionConfigError, match="CONNECTORS_KEK"):
        seeded_records.seed_variable(_stack({}), "TOKEN", "hush", owner="alice", secret=True)
    assert committed == []


def test_a_sandbox_profile_holds_the_limits_it_is_given(committed: list[tuple[str, tuple[Any, ...]]]) -> None:
    seeded_records.seed_sandbox_profile(
        _stack({}), "small", owner="alice", idle_seconds=60, network="none", cpu=0.5, memory_mb=512
    )

    [(statement, values)] = committed
    assert statement.startswith("INSERT INTO sandbox_profiles ")
    assert _row(statement, values) == {
        "name": "small",
        "network": "none",
        "cpu": 0.5,
        "memory_mb": 512,
        "disk_class": None,
        "idle_seconds": 60,
        "ownership": _PRIVATE,
    }


def test_a_name_no_record_may_carry_is_refused(committed: list[tuple[str, tuple[Any, ...]]]) -> None:
    with pytest.raises(ValidationError, match="variable name region"):
        seeded_records.seed_variable(_stack({}), "region", "north", owner="alice")
    with pytest.raises(ValidationError, match="sandbox profile name a b"):
        seeded_records.seed_sandbox_profile(_stack({}), "a b", owner="alice", idle_seconds=60)
    assert committed == []
