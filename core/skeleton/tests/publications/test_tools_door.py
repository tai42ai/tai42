"""A published page's call of a tool, on the live tool seam: whose rights it has, and what the visitor reads."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

import pytest
from starlette.requests import Request
from starlette.types import Message
from tai42_contract.access_control import DISABLED_CLAIM, KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.publications import PublicationOwnership
from tai42_contract.versioning.models import ActiveVersion

from tai42_skeleton.access_control import role_grants
from tai42_skeleton.access_control.policy_rows import ACCOUNT_ANCHOR_CLAIM
from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.app.core_doors import CORE_DOORS
from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.publications.bodies import empty_body
from tai42_skeleton.publications.doors import PUBLISHED_DOOR, PUBLISHED_TOOLS_DOOR
from tai42_skeleton.publications.store import PublicationRecord
from tai42_skeleton.publications.tools_door import run_published_tool

from .._fakes.access_control_gate import set_access_control
from .._fakes.remote_mcp_tool import WireClient, served, tool_result
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from ..access_control.conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores

pytestmark = pytest.mark.usefixtures("unbound_with_registries_restored")

_SCOPE = "probe"
_NO_SUCH_TOOL = (404, {"error": "no such tool"})
_WHOAMI = "page_whoami"
_READ_OPERATION = "exec_probe_read"

_MANIFEST = Manifest.model_validate(
    {
        "api_tools": {"enabled": True},
        "tools": [{"title": "page", "module": "tests.publications._page_tools"}],
        "routers_modules": ["tests.authz._fixtures.execution_probe"],
        "default_routers": "none",
    }
)


def _key(owner: str, fingerprint: str, **claims: Any) -> dict[str, Any]:
    return {OWNER_USER_ID_CLAIM: owner, KEY_FINGERPRINT_CLAIM: fingerprint, **claims}


@pytest.fixture
def principals(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """``alice`` with a key and one without the operation's scope, ``bob`` with a key, ``root`` an administrator."""
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    pg.add_route("/api/exec-probe/read", _SCOPE)
    pg.add_policy("alice", scopes=[_SCOPE, "misc"], policy_data={ACCOUNT_ANCHOR_CLAIM: "account:a1"})
    pg.add_policy("alice-key", scopes=[_SCOPE, "misc"], policy_data=_key("alice", "print-1"))
    pg.add_policy("alice-narrow", scopes=["misc"], policy_data=_key("alice", "print-2"))
    pg.add_policy("bob", scopes=[_SCOPE])
    pg.add_policy("bob-key", scopes=[_SCOPE], policy_data=_key("bob", "print-3"))
    pg.add_policy("root", scopes=["*"], policy_data={ACCOUNT_ANCHOR_CLAIM: "account:r1"})
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    reset_route_index()
    role_grants.reset_role_grants_cache()
    return pg


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> RecordingRunIndexStore:
    """The runs index, recording."""
    return install_run_index_store(monkeypatch, RecordingRunIndexStore())


def _publication(owner: str, runs_as: str | None, fingerprint: str | None) -> PublicationRecord:
    ownership = PublicationOwnership(owner=owner, runs_as=runs_as, runs_as_fingerprint=fingerprint)
    return PublicationRecord(
        7, "status-page", ownership, ActiveVersion(record_id=7, version=1, body=empty_body("files"))
    )


_AS_KEY = _publication("alice", "alice-key", "print-1")
_AS_ACCOUNT = _publication("alice", "alice", "account:a1")


def _request(tool: str, body: bytes) -> Request:
    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {"type": "http", "method": "POST", "path": f"/_tai42/tools/{tool}", "query_string": b"", "headers": []}
    return Request(scope, receive)


async def _call(
    record: PublicationRecord,
    tool: str,
    arguments: Any = None,
    *,
    tools: Sequence[str] | None = None,
    body: bytes | None = None,
) -> tuple[int, Any]:
    """The status and the JSON of a call of ``tool``, which the publication lists unless ``tools`` says otherwise."""
    sent = json.dumps(arguments or {}).encode() if body is None else body
    listed = [tool] if tools is None else tools
    async with app.app_context(_MANIFEST):
        response = await run_published_tool(_request(tool, sent), tool, record=record, tools=listed)
    assert get_execution_identity() is None
    assert response.headers["content-type"] == "application/json"
    return response.status_code, json.loads(bytes(response.body))


# -- the doors ------------------------------------------------------------------


def test_the_two_doors_are_declared_with_the_core_doors() -> None:
    assert PUBLISHED_DOOR.model_dump(exclude={"owner"}) == {
        "name": "published",
        "identity": "public",
        "thread": "none",
        "may_start": (),
        "studio_page": "publishing",
    }
    assert PUBLISHED_TOOLS_DOOR.model_dump(exclude={"owner"}) == {
        "name": "published-tools",
        "identity": "record",
        "thread": "one-shot",
        "may_start": ("tool-run", "model-call"),
        "studio_page": None,
    }
    assert PUBLISHED_DOOR in CORE_DOORS
    assert PUBLISHED_TOOLS_DOOR in CORE_DOORS


# -- whose rights a call has ------------------------------------------------------


@pytest.mark.parametrize(("record", "acted"), [(_AS_KEY, "alice-key"), (_AS_ACCOUNT, None)], ids=["key", "account"])
async def test_a_listed_tool_runs_for_the_owner_as_what_the_publication_names(
    principals: FakeAccessControlPg, runs: RecordingRunIndexStore, record: PublicationRecord, acted: str | None
) -> None:
    assert await _call(record, _WHOAMI) == (
        200,
        {"data": {"principal": "alice", "acting": True, "door": "published-tools"}},
    )

    [row] = runs.starts
    assert (row["door"], row["principal"], row["key"], row["tool_name"]) == (
        "published-tools",
        "alice",
        acted,
        _WHOAMI,
    )


async def test_with_access_control_off_a_call_runs_as_the_deployment(
    monkeypatch: pytest.MonkeyPatch, runs: RecordingRunIndexStore
) -> None:
    set_access_control(monkeypatch, enable=False)

    status, answer = await _call(_publication("deployment", None, None), _WHOAMI)

    assert (status, answer["data"]["principal"]) == (200, "deployment")
    assert [(row["door"], row["principal"]) for row in runs.starts] == [("published-tools", "deployment")]


@pytest.mark.parametrize(
    ("record", "stored", "cause"),
    [
        (_publication("alice", None, None), {}, "it names no key"),
        (_AS_KEY, {"alice-key": None}, "runs_as names a key the owner does not hold"),
        (_AS_KEY, {"alice-key": _key("alice", "print-1", **{DISABLED_CLAIM: True})}, "its key is disabled"),
        (_AS_KEY, {"alice-key": _key("alice", "print-9")}, "its key no longer matches the bound identity"),
        (_AS_KEY, {"alice": {DISABLED_CLAIM: True}}, "its key's owner is disabled"),
        (
            _publication("alice", "bob-key", "print-3"),
            {},
            "runs_as names a key the owner does not hold",
        ),
        (
            _AS_ACCOUNT,
            {"alice": {ACCOUNT_ANCHOR_CLAIM: "account:a1", DISABLED_CLAIM: True}},
            "its principal is disabled",
        ),
        (_AS_ACCOUNT, {"alice": None}, "runs_as names a key the owner does not hold"),
        (
            _AS_ACCOUNT,
            {"alice": {ACCOUNT_ANCHOR_CLAIM: "account:a2"}},
            "its principal no longer matches the bound identity",
        ),
    ],
    ids=[
        "names nothing",
        "key revoked",
        "key disabled",
        "key made again",
        "key's owner disabled",
        "another's key",
        "account disabled",
        "account deleted",
        "account made again",
    ],
)
async def test_a_publication_whose_runs_as_binds_no_more_answers_no_such_tool_and_logs_the_cause(
    principals: FakeAccessControlPg,
    runs: RecordingRunIndexStore,
    caplog: pytest.LogCaptureFixture,
    record: PublicationRecord,
    stored: dict[str, dict[str, Any] | None],
    cause: str,
) -> None:
    for user_id, policy_data in stored.items():
        if policy_data is None:
            principals.policies.remove(principals.policy(user_id))
        else:
            principals.policy(user_id)["policy_data"] = policy_data

    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.publications.tools_door"):
        assert await _call(record, _WHOAMI) == _NO_SUCH_TOOL

    assert [entry.getMessage() for entry in caplog.records if entry.name.endswith("tools_door")] == [
        f"publication 'status-page': tool 'page_whoami' was not run: "
        f"the published-tools door's identity cannot be bound: {cause}"
    ]
    assert runs.starts == []


async def test_a_tool_the_publication_does_not_list_is_no_such_tool(
    principals: FakeAccessControlPg, runs: RecordingRunIndexStore
) -> None:
    assert await _call(_AS_KEY, _WHOAMI, tools=["page_double"]) == _NO_SUCH_TOOL
    assert runs.starts == []


async def test_a_listed_name_no_tool_stands_under_is_no_such_tool(
    principals: FakeAccessControlPg, runs: RecordingRunIndexStore
) -> None:
    assert await _call(_AS_KEY, "page_gone") == _NO_SUCH_TOOL
    assert runs.starts == []


async def test_a_fenced_tool_is_no_such_tool_but_for_an_administrators_publication(
    principals: FakeAccessControlPg, runs: RecordingRunIndexStore
) -> None:
    assert await _call(_AS_KEY, "page_fenced") == _NO_SUCH_TOOL
    assert runs.starts == []
    assert await _call(_publication("root", "root", "account:r1"), "page_fenced") == (200, {"data": "fenced"})


async def test_an_operation_the_keys_scopes_refuse_is_no_such_tool(principals: FakeAccessControlPg) -> None:
    narrow = _publication("alice", "alice-narrow", "print-2")

    assert await _call(_AS_KEY, _READ_OPERATION, {"mark": "m"}) == (200, {"data": "read:m"})
    assert await _call(narrow, _READ_OPERATION, {"mark": "m"}) == _NO_SUCH_TOOL


async def test_what_a_tool_calls_inside_its_run_has_no_more_than_the_keys_scopes(
    principals: FakeAccessControlPg,
) -> None:
    narrow = _publication("alice", "alice-narrow", "print-2")
    inner = {"tool_name": _READ_OPERATION, "arguments": {"mark": "m"}}

    assert await _call(_AS_KEY, "page_calls", inner) == (200, {"data": "read:m"})
    assert await _call(narrow, "page_calls", inner) == _NO_SUCH_TOOL


# -- what the visitor reads ---------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "arguments", "data"),
    [
        ("page_double", {"number": 21}, 42),
        ("page_nothing", {}, None),
        ("page_secret", {}, {"token": "[secret]", "plain": 1}),
    ],
)
async def test_a_result_is_answered_with_every_secret_in_it_masked(
    principals: FakeAccessControlPg, tool: str, arguments: dict[str, Any], data: Any
) -> None:
    assert await _call(_AS_KEY, tool, arguments) == (200, {"data": data})


@pytest.mark.parametrize(
    ("body", "refusal"),
    [(b"{", "invalid JSON body"), (b"", "invalid JSON body"), (b"[1]", "body must be a JSON object")],
)
async def test_a_body_that_is_no_json_object_is_refused_before_anything_runs(
    principals: FakeAccessControlPg, runs: RecordingRunIndexStore, body: bytes, refusal: str
) -> None:
    assert await _call(_AS_KEY, _WHOAMI, body=body) == (400, {"error": refusal})
    assert runs.starts == []


async def test_the_refusal_of_a_tool_that_may_not_run_says_nothing_of_the_body(
    principals: FakeAccessControlPg,
) -> None:
    assert await _call(_publication("alice", None, None), _WHOAMI, body=b"{") == _NO_SUCH_TOOL


async def test_arguments_the_tool_refuses_are_the_callers(principals: FakeAccessControlPg) -> None:
    status, answer = await _call(_AS_KEY, "page_double", {"number": "many"})

    assert status == 400
    assert answer["error"].startswith("Error calling tool 'page_double': invalid arguments: ")
    assert await _call(_AS_KEY, "page_refuses_value") == (400, {"error": "the value is out of range"})


@pytest.mark.parametrize(
    ("tool", "arguments", "text"),
    [
        ("page_breaks", {}, "the upstream is gone"),
        ("page_conflicts", {}, "the entry is taken"),
        ("page_answers_failed", {}, "the item is gone"),
        ("page_asks", {}, "tool 'page_asks' gave no result: a published call waits for no answer"),
        ("page_changes_configuration", {}, "a configuration change is served outside a writer-exit scope"),
        ("page_calls", {"tool_name": "page_gone", "arguments": {}}, "unknown tool: page_gone"),
        (
            "page_calls",
            {"tool_name": "page_double", "arguments": {"number": "many"}},
            "Error calling tool 'page_double': invalid arguments: ",
        ),
    ],
)
async def test_every_other_failure_is_the_tools_own_and_is_logged(
    principals: FakeAccessControlPg, caplog: pytest.LogCaptureFixture, tool: str, arguments: dict[str, Any], text: str
) -> None:
    status, answer = await _call(_AS_KEY, tool, arguments)

    assert status == 500
    assert text in answer["error"]
    assert list(answer) == ["error"]
    [entry] = [entry for entry in caplog.records if entry.name == "tai42_skeleton.publications.tools_door"]
    assert entry.getMessage() == f"publication 'status-page': tool {tool!r} failed"
    assert entry.exc_info is not None


async def test_a_call_a_mounted_server_fails_is_the_tools_own_failure(
    principals: FakeAccessControlPg, runs: RecordingRunIndexStore
) -> None:
    client = WireClient(tool_result("the server refused", is_error=True))
    async with served({"type": "object", "properties": {}}, client) as tool:
        response = await run_published_tool(_request(tool, b"{}"), tool, record=_AS_KEY, tools=[tool])

    assert (response.status_code, json.loads(bytes(response.body))) == (500, {"error": "the server refused"})
    assert client.sent == [{}]
    assert [(row["outcome"], row["error"]) for row in runs.terminals] == [("error", "the server refused")]
