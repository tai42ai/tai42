"""Tool router: name listing, per-tool + bulk schema, and tool execution.

Handlers are driven directly (the router-test pattern); the ``tai42_app.tools``
facet is faked by swapping the bound app impl for a stand-in exposing ``tools``.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.retry import RetryLevel
from tai42_contract.states import StateContext

from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.routers import tools as router
from tai42_skeleton.tools.binding.errors import UnknownToolError

from .._fakes.projected_tools import projected_operation_tools
from .._http_requests import http_request, path_params_request
from .._http_responses import response_data, response_error, response_json


@pytest.fixture(autouse=True)
def _entered_through_the_tools_door(door_context: StateContext, as_the_platform: None) -> None:
    """The run-tool door reads the door its request entered through, as the route's entry deposited it."""


def _body_req(body: bytes) -> Request:
    return http_request("POST", "/api/run-tool", body=body, after_body="disconnect")


_IMPL = object()


def _tool(name, *, fn=_IMPL, tags=(), meta=None):
    return SimpleNamespace(
        name=name,
        parameters={"type": "object", "properties": {}},
        output_schema={"type": "string"},
        description=f"{name} desc",
        fn=fn,
        tags=set(tags),
        meta=meta,
    )


class _FakeTools:
    def __init__(self, tools: dict, run_result=None, run_exc=None):
        self._tools = tools
        self._run_result = run_result
        self._run_exc = run_exc
        self.run_calls: list[tuple] = []
        self.retries: list[object] = []

    async def get_tools(self):
        return self._tools

    async def has_tool(self, key):
        return key in self._tools

    async def get_tool(self, key):
        tool = self._tools.get(key)
        if tool is None:
            raise UnknownToolError(key)
        return tool

    async def run_tool(self, key, arguments, *, offload_sync=False, extras=None, retry=None):
        self.run_calls.append((key, arguments, offload_sync))
        self.retries.append(retry)
        if self._run_exc is not None:
            raise self._run_exc
        return self._run_result


class _PassthroughInteractions:
    """A ``visit`` fake that runs the door's ``start`` and wraps its return as a ``VisitOutcome``.

    The run-tool door drives its dispatch through ``tai42_app.interactions.visit``; the fake
    classifies a ``SuspendedInteraction`` return as a park and any other value as a result.
    """

    async def visit(self, *, target_name, cancel, resume, start, extras, state_binding=None, receives_outcome=True):
        from tai42_contract.interactions import SuspendedInteraction, VisitOutcome

        result = await start(extras)
        if isinstance(result, SuspendedInteraction):
            return VisitOutcome(action="started", cancelled=list(cancel), kind="parked", suspended=result)
        return VisitOutcome(action="started", cancelled=list(cancel), kind="result", result=result)


@pytest.fixture
def install(monkeypatch):
    def _install(fake_tools: _FakeTools):
        monkeypatch.setattr(
            tai42_app, "_impl", SimpleNamespace(tools=fake_tools, interactions=_PassthroughInteractions())
        )
        return fake_tools

    return _install


# -- GET /api/tools ----------------------------------------------------------


async def test_list_tools_sorted(install):
    install(_FakeTools({"beta": _tool("beta"), "alpha": _tool("alpha")}))
    resp = await router.list_tools(path_params_request())
    assert resp.status_code == 200
    assert response_json(resp) == {"data": ["alpha", "beta"]}


async def test_list_tools_empty(install):
    install(_FakeTools({}))
    resp = await router.list_tools(path_params_request())
    assert response_json(resp) == {"data": []}


# -- GET /api/tools/tags -----------------------------------------------------


async def test_tool_tags_map(install):
    install(_FakeTools({"beta": _tool("beta", tags=("z", "a")), "alpha": _tool("alpha")}))
    resp = await router.tool_tags(path_params_request())
    assert resp.status_code == 200
    # One entry per tool, tools sorted by name, each tool's tags sorted; a tool that
    # declares no visibility meta is not hidden.
    assert response_json(resp) == {
        "data": [
            {
                "name": "alpha",
                "description": "alpha desc",
                "tags": [],
                "hidden": False,
                "badges": [],
                "schedulable": False,
                "owner": None,
            },
            {
                "name": "beta",
                "description": "beta desc",
                "tags": ["a", "z"],
                "hidden": False,
                "badges": [],
                "schedulable": False,
                "owner": None,
            },
        ]
    }


async def test_tool_tags_description_null_when_undeclared(install):
    # ``description`` is the tool's own declaration passed through; a tool that declares
    # none carries null.
    bare = _tool("bare")
    bare.description = None
    install(_FakeTools({"bare": bare, "described": _tool("described")}))
    resp = await router.tool_tags(path_params_request())
    by_name = {entry["name"]: entry["description"] for entry in response_data(resp)}
    assert by_name == {"bare": None, "described": "described desc"}


async def test_tool_tags_exposes_plugin_declared_badges(install):
    # ``badges`` reflects the tool's OWN declaration, read from the FastMCP ``meta``
    # under the namespaced ``tai42/badges`` key and sorted for a stable wire order;
    # a tool that declared none carries an empty list.
    install(
        _FakeTools(
            {
                "reader": _tool("reader", meta={"tai42/badges": ["network", "storage-read"]}),
                "plain": _tool("plain"),
            }
        )
    )
    resp = await router.tool_tags(path_params_request())
    by_name = {entry["name"]: entry["badges"] for entry in response_data(resp)}
    assert by_name == {"reader": ["network", "storage-read"], "plain": []}


async def test_tool_tags_exposes_plugin_declared_hidden(install):
    # ``hidden`` reflects the tool's OWN declaration, read from the FastMCP ``meta``
    # under the namespaced ``tai42/hidden`` key.
    install(
        _FakeTools(
            {
                "shown": _tool("shown", meta={"tai42/hidden": False}),
                "secret": _tool("secret", meta={"tai42/hidden": True}),
            }
        )
    )
    resp = await router.tool_tags(path_params_request())
    by_name = {entry["name"]: entry["hidden"] for entry in response_data(resp)}
    assert by_name == {"secret": True, "shown": False}


async def test_tool_tags_marks_a_tool_schedulable_when_its_vehicle_is_registered(install):
    install(
        _FakeTools(
            {
                "report": _tool("report"),
                "report_schedule_task": _tool("report_schedule_task"),
                "plain": _tool("plain"),
            }
        )
    )
    resp = await router.tool_tags(path_params_request())
    by_name = {entry["name"]: entry["schedulable"] for entry in response_data(resp)}
    assert by_name == {"plain": False, "report": True, "report_schedule_task": False}


async def test_tool_tags_empty(install):
    install(_FakeTools({}))
    resp = await router.tool_tags(path_params_request())
    assert response_json(resp) == {"data": []}


# -- GET /api/tools/{tool_name}/schema ---------------------------------------


async def test_tool_schema_happy(install):
    install(_FakeTools({"alpha": _tool("alpha")}))
    resp = await router.tool_schema(path_params_request(tool_name="alpha"))
    assert resp.status_code == 200
    assert response_data(resp) == {
        "input": {"type": "object", "properties": {}},
        "output": {"type": "string"},
        "description": "alpha desc",
    }


async def test_tool_schema_unknown_404(install):
    install(_FakeTools({"alpha": _tool("alpha")}))
    resp = await router.tool_schema(path_params_request(tool_name="nope"))
    assert resp.status_code == 404
    assert "not registered" in response_error(resp)


async def test_tool_schema_serves_fn_less_tool(install):
    # A schema view needs no callable body, so the per-tool route serves the schema
    # of a registered tool whose ``fn`` is ``None`` (parity with the bulk route,
    # which serves-and-logs an fn-less tool) rather than 404-ing it.
    install(_FakeTools({"broken": _tool("broken", fn=None)}))
    resp = await router.tool_schema(path_params_request(tool_name="broken"))
    assert resp.status_code == 200
    assert response_data(resp) == {
        "input": {"type": "object", "properties": {}},
        "output": {"type": "string"},
        "description": "broken desc",
    }


# -- GET /api/tools-schema ---------------------------------------------------


async def test_tools_schema_all(install):
    install(_FakeTools({"alpha": _tool("alpha"), "beta": _tool("beta")}))
    resp = await router.tools_schema(path_params_request())
    assert resp.status_code == 200
    data = response_data(resp)
    assert set(data) == {"alpha", "beta"}
    assert data["alpha"]["description"] == "alpha desc"


async def test_tools_schema_serves_all_and_logs_none_impl(install, caplog):
    # A schema view needs no implementation, so an fn-less tool's schema IS served
    # (matching the per-tool route) — but its missing implementation is still
    # logged once as a registry-health signal, never silently dropped.
    install(_FakeTools({"alpha": _tool("alpha"), "broken": _tool("broken", fn=None)}))
    with caplog.at_level("WARNING"):
        resp = await router.tools_schema(path_params_request())
    data = response_data(resp)
    assert set(data) == {"alpha", "broken"}
    assert "broken" in caplog.text
    assert "no implementation" in caplog.text


async def test_tools_schema_empty(install):
    install(_FakeTools({}))
    resp = await router.tools_schema(path_params_request())
    assert response_json(resp) == {"data": {}}


# -- POST /api/run-tool ------------------------------------------------------


async def test_run_tool_happy(install):
    fake = install(_FakeTools({"alpha": _tool("alpha")}, run_result={"ok": 1}))
    resp = await router.run_tool(_body_req(b'{"tool_name": "alpha", "arguments": {"x": 2}}'))
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"kind": "result", "result": {"ok": 1}}}
    # The sync door offloads a sync tool body onto a worker thread.
    assert fake.run_calls == [("alpha", {"x": 2}, True)]


async def test_run_tool_a_tool_value_shaped_like_a_park_is_a_result(install):
    # The body is discriminated by the visit outcome, never by the tool value's shape: a tool whose
    # own value looks like a caller-ask answer comes back as a ``result`` carrying that value.
    value = {"kind": "asks", "asks": [{"interaction_id": "i-1", "question": "?"}]}
    install(_FakeTools({"alpha": _tool("alpha")}, run_result=value))
    resp = await router.run_tool(_body_req(b'{"tool_name": "alpha"}'))
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"kind": "result", "result": value}}


class _CallerAskInteractions:
    """A ``visit`` fake whose run parks on one caller ask; the run answer is the real one."""

    async def visit(self, *, target_name, cancel, resume, start, extras, state_binding=None, receives_outcome=True):
        from tai42_contract.interactions import ParkedEntry, SuspendedInteraction, VisitOutcome

        entry = ParkedEntry(id="c1", status="asking", to="caller", question="proceed?", answer_format="confirm")
        sentinel = SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])
        return VisitOutcome(action="started", kind="asks", asks=[entry], suspended=sentinel)

    def run_answer(self, outcome):
        from tai42_skeleton.interactions.visit import run_answer

        return run_answer(outcome)


async def test_run_tool_caller_ask_entries_carry_no_null_keys(monkeypatch):
    # The door's ``asks`` body lists each entry with only its set fields: an unset optional field is
    # absent, never a null key.
    monkeypatch.setattr(
        tai42_app,
        "_impl",
        SimpleNamespace(tools=_FakeTools({"alpha": _tool("alpha")}), interactions=_CallerAskInteractions()),
    )
    resp = await router.run_tool(_body_req(b'{"tool_name": "alpha"}'))
    assert resp.status_code == 200
    body = response_data(resp)
    assert body["kind"] == "asks"
    assert body["asks"] == [
        {"id": "c1", "status": "asking", "to": "caller", "question": "proceed?", "answer_format": "confirm"}
    ]


async def test_run_tool_defaults_arguments_to_empty(install):
    fake = install(_FakeTools({"alpha": _tool("alpha")}, run_result=None))
    await router.run_tool(_body_req(b'{"tool_name": "alpha"}'))
    assert fake.run_calls == [("alpha", {}, True)]


async def test_run_tool_missing_tool_name_400(install):
    install(_FakeTools({}))
    resp = await router.run_tool(_body_req(b'{"arguments": {}}'))
    assert resp.status_code == 400
    assert "tool_name" in response_error(resp)


async def test_run_tool_bad_json_400(install):
    install(_FakeTools({}))
    resp = await router.run_tool(_body_req(b"not json"))
    assert resp.status_code == 400
    assert "invalid JSON" in response_error(resp)


async def test_run_tool_unknown_tool_404(install):
    # An unregistered name is a loud 404 (matching the schema route), not an
    # opaque 500.
    install(_FakeTools({}))
    resp = await router.run_tool(_body_req(b'{"tool_name": "nope"}'))
    assert resp.status_code == 404
    assert "unknown tool" in response_error(resp)


async def test_run_tool_raised_error_is_structured_500(install):
    # A tool that raises DURING execution returns a structured ``{"error": ...}``
    # 500 carrying the caught message, never the opaque "Internal Server Error".
    install(_FakeTools({"alpha": _tool("alpha")}, run_exc=RuntimeError("kaboom")))
    resp = await router.run_tool(_body_req(b'{"tool_name": "alpha"}'))
    assert resp.status_code == 500
    assert response_error(resp) == "kaboom"


class _ProjectedTools(_FakeTools):
    """Tools whose run calls the projected operation of the same name, as the live registry does."""

    def __init__(self, projected: dict):
        super().__init__({name: _tool(name) for name in projected})
        self._projected = projected

    async def run_tool(self, key, arguments, *, offload_sync=False, extras=None, retry=None):
        return await self._projected[key](**arguments)


async def test_run_tool_of_a_projected_change_on_a_leaving_worker_answers_the_leaving_503(install, monkeypatch):
    # A change run as a tool on a worker that decided to leave is refused before it begins; the
    # door answers that refusal as the route of the change itself does: 503 with the leaving reason.
    from tai42_contract.manifest import ApiToolsConfig

    from tai42_skeleton.app import instance
    from tai42_skeleton.operations.decorator import operation
    from tai42_skeleton.operations.registry import OperationRegistry

    from .._fakes.bus import FakeBus

    bus = FakeBus(origin="backend-writer", remotes=[])
    monkeypatch.setattr(instance.app, "_bus", bus)
    registry = OperationRegistry()

    @operation(name="change_op", summary="Change the thing", tags=["t"], registry=registry, holds_writer_exit=True)
    async def change_op() -> dict[str, str]:
        return {"status": "ok"}

    install(_ProjectedTools(projected_operation_tools(registry, ApiToolsConfig(include=["change_op"]))))
    assert bus.decide_departure("a fleet recycle op") is None

    resp = await router.run_tool(_body_req(b'{"tool_name": "change_op"}'))

    assert resp.status_code == 503
    assert response_json(resp) == {
        "error": "leaving — this worker is leaving (a fleet recycle op) and begins no change; retry shortly",
        "leaving": "a fleet recycle op",
    }


async def test_run_tool_sync_body_does_not_stall_the_loop(install):
    # The sync door must offload a blocking sync tool so a concurrently awaited
    # task keeps running (mirrors the tool-runs offload regression test).
    ticks: list[int] = []

    class _BlockingTools(_FakeTools):
        async def run_tool(self, key, arguments, *, offload_sync=False, extras=None, retry=None):
            assert offload_sync is True
            # Block a worker thread; if it ran inline the loop would freeze and the
            # ticker below could not advance.
            return await asyncio.to_thread(self._blocking)

        def _blocking(self):
            time.sleep(0.3)
            return {"done": True}

    fake = _BlockingTools({"slow": _tool("slow")})
    install(fake)

    async def ticker():
        for _ in range(30):
            ticks.append(1)
            await asyncio.sleep(0.01)

    tick_task = asyncio.ensure_future(ticker())
    resp = await router.run_tool(_body_req(b'{"tool_name": "slow"}'))
    await tick_task
    assert response_json(resp) == {"data": {"kind": "result", "result": {"done": True}}}
    # The loop kept ticking while the sync body blocked its thread.
    assert len(ticks) == 30


# -- the run-tool subject reaches the operation ------------------------------


def _capture_api_state_context(monkeypatch) -> list:
    """Spy the ``api_state_context`` seam the op deposits the caller's subject through.

    Records each ``(door, subject, actor)`` and returns a null context so the wrapped run
    proceeds. The op imports the seam function-locally, so patching the module attribute
    intercepts the real call.
    """
    from contextlib import nullcontext

    import tai42_skeleton.states.api_context as api_context

    seen: list = []

    def _spy(door, subject, actor):
        seen.append((door, subject, actor))
        return nullcontext()

    monkeypatch.setattr(api_context, "api_state_context", _spy)
    return seen


async def test_run_tool_parses_subject_to_the_operation(install, monkeypatch):
    from tai42_contract.states import StateSubject

    seen = _capture_api_state_context(monkeypatch)
    install(_FakeTools({"alpha": _tool("alpha")}, run_result={"ok": 1}))
    body = (
        b'{"tool_name": "alpha", "arguments": {},'
        b' "subject": {"target_kind": "tool", "target_name": "acct-42", "kind": "thread", "key": "t-1"}}'
    )
    resp = await router.run_tool(_body_req(body))
    assert resp.status_code == 200
    assert len(seen) == 1
    door, subject, _actor = seen[0]
    assert door == API_TOOLS_DOOR.name
    assert subject == StateSubject(target_kind="tool", target_name="acct-42", kind="thread", key="t-1")


async def test_run_tool_without_subject_deposits_none(install, monkeypatch):
    seen = _capture_api_state_context(monkeypatch)
    install(_FakeTools({"alpha": _tool("alpha")}, run_result={"ok": 1}))
    await router.run_tool(_body_req(b'{"tool_name": "alpha", "arguments": {}}'))
    assert len(seen) == 1
    assert seen[0][1] is None


async def test_run_tool_malformed_subject_is_400(install):
    # A subject the contract model rejects (an unknown ``target_kind``) is a loud 400 at
    # the edge, never silently dropped or a 500 deeper in.
    install(_FakeTools({"alpha": _tool("alpha")}))
    bad = '{"target_kind": "nope", "target_name": "x", "kind": "thread", "key": "k"}'
    body = ('{"tool_name": "alpha", "subject": ' + bad + "}").encode()
    resp = await router.run_tool(_body_req(body))
    assert resp.status_code == 400
    assert "subject" in response_error(resp)


async def test_run_tool_non_object_subject_is_400(install):
    install(_FakeTools({"alpha": _tool("alpha")}))
    resp = await router.run_tool(_body_req(b'{"tool_name": "alpha", "subject": 5}'))
    assert resp.status_code == 400
    assert "subject" in response_error(resp)


@pytest.mark.parametrize(
    ("body", "level"),
    [
        (b'{"tool_name": "alpha", "retry": "not_known"}', RetryLevel.NOT_KNOWN),
        (b'{"tool_name": "alpha", "retry": "never"}', RetryLevel.NEVER),
        (b'{"tool_name": "alpha"}', RetryLevel.NEVER_REACHED),
    ],
)
async def test_run_tool_runs_at_the_body_s_retry_choice(install, body, level):
    tools = install(_FakeTools({"alpha": _tool("alpha")}, run_result={"ok": 1}))
    resp = await router.run_tool(_body_req(body))
    assert resp.status_code == 200
    assert tools.retries == [level]


@pytest.mark.parametrize("value", [b'"always"', b"3", b"null", b'["never"]'])
async def test_run_tool_with_a_retry_choice_it_does_not_know_is_400(install, value):
    tools = install(_FakeTools({"alpha": _tool("alpha")}))
    resp = await router.run_tool(_body_req(b'{"tool_name": "alpha", "retry": ' + value + b"}"))
    assert resp.status_code == 400
    assert response_error(resp) == "'retry' must be one of: never, never_reached, not_known, returned_failure"
    assert tools.run_calls == []
