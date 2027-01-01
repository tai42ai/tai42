"""Harness self-test: an editor key's owner is seeded with exactly the policy the server's
``apply_role(owner, "editor")`` writes — the stack's stored ``editor`` role's scopes and condition,
and the role pointer — whatever routes the harness process itself has recorded."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from psycopg.types.json import Json
from tai42_contract.template import TemplatedText
from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.roles import StoredRole

from tai42_e2e import seeding
from tai42_e2e.topology import Infra, StackResources

# Pure harness self-test: it drives an in-memory stand-in for the stack's Postgres, never a stack.
pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

# The editor role as the server seeds it: no grant map of its own, a ceiling carrying a self-service carve-in.
_STORED_EDITOR = StoredRole(
    name="editor",
    description="d",
    base_tier="editor",
    grants=None,
    condition=TemplatedText(content='((.request.path | startswith("/api/auth")) | not) or (.request.path == "/me")'),
).model_dump()


class _Cursor:
    def __init__(self, statements: list[tuple[str, tuple[Any, ...]]], roles: dict[str, dict[str, Any]]) -> None:
        self._statements = statements
        self._roles = roles
        self._row: tuple[Any, ...] | None = None

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...]) -> None:
        self._statements.append((sql, params))
        if sql.lstrip().startswith("SELECT"):
            body = self._roles.get(params[-1])
            self._row = None if body is None else (body,)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._row


class _Connection:
    def __init__(self, statements: list[tuple[str, tuple[Any, ...]]], roles: dict[str, dict[str, Any]]) -> None:
        self._statements = statements
        self._roles = roles

    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def cursor(self) -> _Cursor:
        return _Cursor(self._statements, self._roles)

    def commit(self) -> None:
        return None


def _seed(monkeypatch: pytest.MonkeyPatch, roles: dict[str, dict[str, Any]]) -> list[tuple[str, tuple[Any, ...]]]:
    statements: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(seeding, "connect_stack_postgres", lambda resources: _Connection(statements, roles))
    monkeypatch.setattr(seeding, "seed_owner_and_key", lambda *args, **kwargs: "sk-seeded")
    infra = cast(Infra, SimpleNamespace())
    resources = cast(StackResources, SimpleNamespace())
    assert seeding.seed_editor_key(infra, resources, owner_id="o", key_id="o-key") == "sk-seeded"
    return statements


def _json(value: object) -> object:
    return value.obj if isinstance(value, Json) else value


def test_the_owner_holds_what_apply_role_writes_from_the_stored_editor_role(monkeypatch: pytest.MonkeyPatch) -> None:
    statements = _seed(monkeypatch, {"editor": _STORED_EDITOR})
    updates = [params for sql, params in statements if sql.lstrip().startswith("UPDATE access_control_policies")]
    assert len(updates) == 1
    written = [_json(value) for value in updates[0]]
    role = StoredRole(**_STORED_EDITOR)
    assert role.condition is not None
    assert written == [list(role.scopes), role.condition.model_dump(), {ROLE_POINTER_KEY: "editor"}, "o"]


def test_a_stack_holding_no_editor_role_refuses_the_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="no active 'editor' role"):
        _seed(monkeypatch, {})


def test_an_editor_role_with_no_condition_refuses_the_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="carries no condition"):
        _seed(monkeypatch, {"editor": {**_STORED_EDITOR, "condition": None}})
