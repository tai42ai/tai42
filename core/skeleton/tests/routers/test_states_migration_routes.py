"""The declare door's body, its migration refusals and the migrations door, over the real service and a fake store."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app

from tai42_skeleton.app import instance
from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.operations import states as ops
from tai42_skeleton.routers import states as router
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService

from ..states.fake_service_store import FakeStatesStore

pytestmark = pytest.mark.usefixtures("door_context", "acting_deployment", "ownership_gate_off", "empty_jq_library")

tai42_app.bind(instance.build_app())

_RECORD = ("notes", "agent", "a", "thread", "t1")
_SUBJECT = {"target_kind": "agent", "target_name": "a", "kind": "thread", "key": "t1"}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStatesStore:
    fake = FakeStatesStore()
    service = StatesService(store=fake)  # type: ignore[arg-type]
    facet = StatesFacet(SimpleNamespace(_states_service=service))  # type: ignore[arg-type]
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    monkeypatch.setattr(ops, "states_facet", lambda: facet)
    return fake


def _call(handler: Any, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
        "path_params": {"name": "notes"},
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

    async def _respond() -> Response:
        return await handler(Request(scope, receive))

    response = asyncio.run(_respond())
    return response.status_code, json.loads(bytes(response.body))


def _put(body: Any) -> tuple[int, Any]:
    return _call(router.put_state, "PUT", "/api/states/notes", body)


def _declaration(field: str) -> dict[str, Any]:
    return {
        "schema": {"type": "object", "properties": {field: {"type": "string"}}, "additionalProperties": False},
        "subject_kinds": ["thread"],
        "default_subject_kind": "thread",
    }


def test_the_declare_door_migrates_and_the_migrations_door_lists_it(store: FakeStatesStore) -> None:
    status, created = _put({"declaration": _declaration("text")})
    assert status == 200
    assert created["data"]["migrated"] is None
    store.records[_RECORD] = {"text": "one"}

    program = "{note: .text}"
    status, saved = _put({"declaration": _declaration("note"), "migration": {"program": program}})
    assert status == 200
    assert saved["data"]["migrated"] == 1
    assert saved["data"]["version"] > created["data"]["version"]
    assert store.records[_RECORD] == {"note": "one"}

    status, listed = _call(router.list_state_migrations, "GET", "/api/states/notes/migrations")
    assert status == 200
    (entry,) = listed["data"]
    assert entry["applied_at"]
    assert {k: entry[k] for k in ("from_version", "to_version", "program", "records")} == {
        "from_version": created["data"]["version"],
        "to_version": saved["data"]["version"],
        "program": program,
        "records": 1,
    }


def test_the_migrations_door_answers_not_found_for_an_undeclared_state(store: FakeStatesStore) -> None:
    status, _body = _call(router.list_state_migrations, "GET", "/api/states/notes/migrations")
    assert status == 404


def test_a_narrowing_and_a_failed_migration_answer_their_own_codes(store: FakeStatesStore) -> None:
    _put({"declaration": _declaration("text")})
    store.records[_RECORD] = {"text": "one"}

    status, narrowed = _put({"declaration": _declaration("note")})
    assert (status, narrowed["code"]) == (409, "state-schema-narrows")

    status, failed = _put({"declaration": _declaration("note"), "migration": {"program": "{note: 5}"}})
    assert (status, failed["code"], failed["subject"]) == (409, "state-migration-failed", _SUBJECT)
    assert "the new schema refuses the migrated document" in failed["reason"]
    assert store.records[_RECORD] == {"text": "one"}


def test_a_program_that_does_not_compile_answers_422(store: FakeStatesStore) -> None:
    _put({"declaration": _declaration("text")})
    status, body = _put({"declaration": _declaration("note"), "migration": {"program": "{note: "}})
    assert status == 422
    assert "does not compile" in body["error"]


@pytest.mark.parametrize(
    ("body", "status", "message"),
    [
        pytest.param({"migration": {"program": "."}}, 400, "'declaration'", id="no-declaration"),
        pytest.param({"declaration": {}, "note": 1}, 400, "unknown field(s) ['note']", id="unknown-field"),
        pytest.param({"declaration": {}, "migration": "."}, 400, "'migration'", id="migration-not-an-object"),
        pytest.param(
            {"declaration": _declaration("note"), "migration": {"jq": "."}}, 422, "invalid migration", id="no-program"
        ),
    ],
)
def test_a_malformed_declare_body_is_refused(
    store: FakeStatesStore, body: dict[str, Any], status: int, message: str
) -> None:
    answered, refused = _put(body)
    assert answered == status
    assert message in refused["error"]
    assert store.declarations == {}
