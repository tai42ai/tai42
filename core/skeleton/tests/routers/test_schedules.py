"""Schedules router: route-to-tool mapping plus the no-backend honesty logic.

Handlers are driven directly (the router-test pattern); the ``tai42_app.tools``
facet is faked by swapping the bound app impl for a stand-in exposing ``tools``.
The fake's ``get_tools()`` decides backend presence, and ``run_tool`` raises the
binding's real ``UnknownToolError`` for any name it does not know.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.backend import CrontabCadence

from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.routers import schedules as router
from tai42_skeleton.tools.binding.errors import UnknownToolError

from .._fakes.tool_hand_over import visit_handed_over
from .._http_requests import http_request, path_params_request
from .._http_responses import response_data, response_error, response_json

pytestmark = pytest.mark.usefixtures("access_control_off")

_MARKERS = {"backend_list_schedules", "backend_delete_schedule"}


def _body_req(body: bytes) -> Request:
    return http_request("POST", "/api/schedules", body=body, after_body="disconnect")


class _FakeTools:
    """A tool registry where ``registered`` names run and return ``run_result``;
    any other name raises the binding's ``UnknownToolError``. The schedule read a create and a
    delete make first answers that no schedule of the name is stored."""

    def __init__(self, registered: set[str], run_result=None):
        self._registered = registered
        self._run_result = run_result
        self.run_calls: list[tuple] = []
        self.run_contexts: list = []

    async def get_tools(self):
        return {name: SimpleNamespace(name=name) for name in self._registered}

    def base_of(self, name: str) -> str:
        return name

    async def has_tool(self, key):
        return key in self._registered

    async def run_tool(self, key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False, retry=None):
        from tai42_kit.utils.state_context import current_state_context

        if key == "backend_get_schedule":
            return {"status": "not_found", "name": arguments["name"]}
        if key not in self._registered:
            raise UnknownToolError(key)
        self.run_calls.append((key, arguments))
        self.run_contexts.append(current_state_context())
        return self._run_result


class _FakeScheduleInteractions:
    """The interactions facade a run-once schedule fire drives through: an empty ``$parked`` source
    and a hand-over to a tool through a ``visit`` that runs ``start`` and returns its result outcome."""

    async def list_parked_for(self, context):
        return []

    async def hand_over_to_tool(self, fire):
        return await visit_handed_over(self.visit, fire)

    async def visit(
        self,
        *,
        target_name,
        cancel,
        resume,
        start,
        extras,
        state_binding=None,
        binding_owner=None,
        receives_outcome=True,
    ):
        from tai42_contract.interactions import VisitOutcome

        result = await start(extras) if start is not None else None
        return VisitOutcome(
            action="started" if start is not None else "none",
            kind="result" if start is not None else "none",
            result=result,
        )


@pytest.fixture
def install(monkeypatch, serve_tools):
    def _install(fake_tools: _FakeTools):
        serve_tools(*fake_tools._registered)
        monkeypatch.setattr(
            tai42_app,
            "_impl",
            SimpleNamespace(
                tools=fake_tools,
                preset_manager=None,
                interactions=_FakeScheduleInteractions(),
                storage=SimpleNamespace(resource_manager=None),
            ),
        )
        return fake_tools

    return _install


@pytest.fixture
async def schedule_routes() -> Starlette:
    """The schedule doors as the process serves them, on the routes the router registers."""
    from tai42_skeleton.app.http import _fastmcp_route_table
    from tai42_skeleton.app.instance import app

    async with app.app_context(Manifest.model_validate({})):
        table = _fastmcp_route_table(app._fast_mcp)
        assert table is not None
        return Starlette(routes=[route for route in table if getattr(route, "path", "").startswith("/api/schedules")])


# -- GET /api/schedules ------------------------------------------------------


_ROW = {
    "name": "nightly",
    "target_kind": "tool",
    "target_name": "send_report",
    "cadence": {
        "kind": "crontab",
        "minute": "0",
        "hour": "9",
        "day_of_month": "*",
        "month_of_year": "*",
        "day_of_week": "*",
    },
    "paused": False,
    "enabled": True,
    "owner": "deployment",
    "visibility": "private",
    "shared_with": None,
    "transferred_by": None,
    "transferred_at": None,
    "next_run_at_ts": None,
    "next_run_at_iso": None,
    "error": None,
    "runs_as": None,
    "runs_as_fingerprint": None,
}


async def test_list_calls_backend_tool(install):
    fake = install(_FakeTools(_MARKERS, run_result=[_ROW]))
    resp = await router.list_schedules(path_params_request())
    assert resp.status_code == 200
    assert response_json(resp) == {"data": [_ROW]}
    assert fake.run_calls == [("backend_list_schedules", {})]


async def test_list_501_when_backend_absent(install):
    install(_FakeTools(set()))
    resp = await router.list_schedules(path_params_request())
    assert resp.status_code == 501
    assert response_json(resp) == {"error": "no installed backend exposes scheduling tools"}


# -- DELETE /api/schedules/{name} --------------------------------------------


async def test_delete_calls_backend_tool(install):
    fake = install(_FakeTools(_MARKERS, run_result={"removed": True}))
    resp = await router.delete_schedule(path_params_request(schedule_name="nightly"))
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"removed": True}}
    assert fake.run_calls == [("backend_delete_schedule", {"name": "nightly"})]


async def test_delete_501_when_backend_absent(install):
    install(_FakeTools(set()))
    resp = await router.delete_schedule(path_params_request(schedule_name="nightly"))
    assert resp.status_code == 501
    assert response_json(resp) == {"error": "no installed backend exposes scheduling tools"}


# -- a name with a slash is one encoded segment of the address ---------------


@pytest.mark.parametrize(
    ("method", "action", "body", "tool", "arguments"),
    [
        ("DELETE", "", None, "backend_delete_schedule", {}),
        ("POST", "/share", {"share_with": "*"}, "backend_share_schedule", {"share_with": "*"}),
        ("POST", "/unshare", None, "backend_unshare_schedule", {}),
    ],
)
async def test_a_schedule_whose_name_holds_a_slash_is_reached_at_its_encoded_address(
    schedule_routes: Starlette, install, method: str, action: str, body: object, tool: str, arguments: dict[str, str]
) -> None:
    fake = install(_FakeTools(_MARKERS | {tool}, run_result={"status": "done", "shared_with": None}))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=schedule_routes), base_url="http://test") as client:
        reply = await client.request(method, f"/api/schedules/reports%2Fdaily{action}", json=body)

    assert reply.status_code == 200, reply.text
    assert fake.run_calls == [(tool, {"name": "reports/daily", **arguments})]


# -- POST /api/schedules -----------------------------------------------------


async def test_create_dispatches_a_typed_crontab_to_the_vehicle(install):
    # A typed cadence on a base tool dispatches the ``<tool>_schedule_task`` vehicle with the
    # dumped cadence; the tool's own kwargs ride along.
    fake = install(_FakeTools(_MARKERS | {"send_report", "send_report_schedule_task"}, run_result={"scheduled": True}))
    body = (
        b'{"target_kind": "tool", "target_name": "send_report", "tool_kwargs": {"to": "a"},'
        b' "cadence": {"kind": "crontab", "minute": "0", "hour": "9"}, "schedule_name": "nightly"}'
    )
    resp = await router.create_schedule(_body_req(body))
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"scheduled": True}}
    assert fake.run_calls == [
        (
            "send_report_schedule_task",
            {
                "to": "a",
                "backend_schedule_name": "nightly",
                "backend_schedule": _ROW["cadence"],
                "backend_schedule_retry": "never_reached",
            },
        )
    ]


async def test_create_dispatches_a_typed_interval_to_the_vehicle(install):
    fake = install(_FakeTools(_MARKERS | {"send_report", "send_report_schedule_task"}, run_result=None))
    body = (
        b'{"target_kind": "tool", "target_name": "send_report",'
        b' "cadence": {"kind": "interval", "every": 30}, "schedule_name": "half"}'
    )
    resp = await router.create_schedule(_body_req(body))
    assert resp.status_code == 200
    (_, arguments) = fake.run_calls[0]
    assert arguments["backend_schedule"] == {"kind": "interval", "every": 30.0, "relative": False}


async def test_create_schedule_name_without_a_cadence_400(install):
    fake = install(_FakeTools(_MARKERS | {"send_report"}, run_result=None))
    resp = await router.create_schedule(
        _body_req(b'{"target_kind": "tool", "target_name": "send_report", "schedule_name": "nightly"}')
    )
    assert resp.status_code == 400
    assert response_json(resp) == {
        "error": "invalid schedule create params: Value error, schedule_name needs a cadence; "
        "a run-once schedule has no name"
    }
    assert fake.run_calls == []


async def test_create_vehicle_target_name_400(install):
    fake = install(_FakeTools(_MARKERS | {"send_report", "send_report_schedule_task"}, run_result=None))
    body = (
        b'{"target_kind": "tool", "target_name": "send_report_schedule_task",'
        b' "cadence": {"kind": "interval", "every": 30}}'
    )
    resp = await router.create_schedule(_body_req(body))
    assert resp.status_code == 400
    assert response_json(resp) == {
        "error": "invalid schedule create params: Value error, target_name names a schedule vehicle; "
        "pass the base tool and a cadence"
    }
    assert fake.run_calls == []


async def test_create_schedule_kwargs_is_refused_400(install):
    fake = install(_FakeTools(_MARKERS | {"send_report", "send_report_schedule_task"}, run_result=None))
    body = b'{"target_kind": "tool", "target_name": "send_report", "schedule_kwargs": {"cron": "0 9 * * *"}}'
    resp = await router.create_schedule(_body_req(body))
    assert resp.status_code == 400
    assert response_json(resp) == {"error": "invalid schedule create params: Extra inputs are not permitted"}
    assert fake.run_calls == []


async def test_create_passes_a_plain_string_subject_kwarg_to_the_tool(install):
    # ``subject`` is the schedule's own top-level door field, not a key the create door reads out of
    # ``tool_kwargs``. A tool whose OWN ``subject`` argument is a plain string schedules and fires with
    # that string reaching the tool untouched.
    fake = install(_FakeTools(_MARKERS | {"greet"}, run_result={"ran": True}))
    body = b'{"target_kind": "tool", "target_name": "greet", "tool_kwargs": {"subject": "hello"}}'
    resp = await router.create_schedule(_body_req(body))
    assert resp.status_code == 200
    assert fake.run_calls == [("greet", {"subject": "hello"})]


async def test_create_stamps_the_top_level_subject_as_the_reserved_door_arg(install):
    # The create door stamps the top-level ``subject`` onto the recurring dispatch as the reserved
    # ``backend_schedule_subject`` arg (the way it stamps ``state_binding`` / the firing identity), so
    # the worker fire re-establishes the ``schedule`` state context from the reserved key. ``tool_kwargs``
    # ride through untouched.
    from tai42_kit.utils.schedule_subject import SCHEDULE_SUBJECT_ARG

    subject = {"target_kind": "agent", "target_name": "a-42", "kind": "job", "key": "j1"}
    fake = install(_FakeTools(_MARKERS | {"send_report", "send_report_schedule_task"}, run_result=None))
    body = (
        b'{"target_kind": "tool", "target_name": "send_report", "tool_kwargs": {"to": "a"},'
        b' "subject": {"target_kind": "agent", "target_name": "a-42", "kind": "job", "key": "j1"},'
        b' "cadence": {"kind": "crontab", "minute": "0", "hour": "9"}, "schedule_name": "nightly"}'
    )
    resp = await router.create_schedule(_body_req(body))
    assert resp.status_code == 200
    (dispatch_name, arguments) = fake.run_calls[0]
    assert dispatch_name == "send_report_schedule_task"
    assert arguments["to"] == "a"
    assert arguments[SCHEDULE_SUBJECT_ARG] == subject


async def test_create_run_once_fires_under_the_top_level_subject_state_context(install):
    # A run-once schedule (no cadence) created with a top-level ``subject`` fires its tool under the
    # ``schedule`` door state context keyed on that subject — the door field is the fire's state context.
    subject = {"target_kind": "agent", "target_name": "a-42", "kind": "job", "key": "j1"}
    fake = install(_FakeTools(_MARKERS | {"greet"}, run_result=None))
    body = (
        b'{"target_kind": "tool", "target_name": "greet", "tool_kwargs": {"message": "hi"},'
        b' "subject": {"target_kind": "agent", "target_name": "a-42", "kind": "job", "key": "j1"}}'
    )
    resp = await router.create_schedule(_body_req(body))
    assert resp.status_code == 200
    assert fake.run_calls == [("greet", {"message": "hi"})]
    (context,) = fake.run_contexts
    assert context is not None
    assert context.door == "schedule"
    assert context.candidates.target_kind == subject["target_kind"]
    assert context.candidates.target_name == subject["target_name"]
    assert context.candidates.by_kind == {subject["kind"]: subject["key"]}
    assert context.actor is None


async def test_create_defaults_kwargs_to_empty(install):
    fake = install(_FakeTools(_MARKERS | {"send_report"}, run_result=None))
    resp = await router.create_schedule(_body_req(b'{"target_kind": "tool", "target_name": "send_report"}'))
    assert resp.status_code == 200
    assert fake.run_calls == [("send_report", {})]


async def test_create_501_when_backend_absent(install):
    install(_FakeTools({"send_report"}))
    resp = await router.create_schedule(_body_req(b'{"target_kind": "tool", "target_name": "send_report"}'))
    assert resp.status_code == 501
    assert response_json(resp) == {"error": "no installed backend exposes scheduling tools"}


async def test_create_400_when_client_tool_unknown(install):
    # Backend present, but the caller named a tool that is not registered: the write
    # door's reference check refuses it before anything is dispatched.
    install(_FakeTools(_MARKERS))
    resp = await router.create_schedule(_body_req(b'{"target_kind": "tool", "target_name": "typo_tool"}'))
    assert resp.status_code == 400
    assert response_json(resp) == {"error": "scheduled tool 'typo_tool' is not a registered tool"}


async def test_create_maps_unknown_tool_raised_for_another_name_to_structured_500(install, monkeypatch):
    # An ``UnknownToolError`` naming a DIFFERENT tool escaped the target's own body;
    # it is that tool's failure, not "the requested tool does not exist", so the door
    # answers a structured 500 naming the inner tool — never a 404 for the requested
    # name, and never an unstructured propagation out of the door.
    fake = install(_FakeTools(_MARKERS | {"send_report"}))

    async def _run_tool(key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False, retry=None):
        raise UnknownToolError("some_inner_tool")

    monkeypatch.setattr(fake, "run_tool", _run_tool)
    resp = await router.create_schedule(_body_req(b'{"target_kind": "tool", "target_name": "send_report"}'))
    assert resp.status_code == 500
    assert response_json(resp) == {"error": "schedule creation failed (unknown tool some_inner_tool)"}


async def test_create_bad_json_400(install):
    install(_FakeTools(_MARKERS))
    resp = await router.create_schedule(_body_req(b"not json"))
    assert resp.status_code == 400
    assert "invalid JSON" in response_error(resp)


async def test_create_non_object_400(install):
    install(_FakeTools(_MARKERS))
    resp = await router.create_schedule(_body_req(b"[1, 2]"))
    assert resp.status_code == 400
    assert "JSON object" in response_error(resp)


async def test_create_missing_target_400(install):
    install(_FakeTools(_MARKERS))
    resp = await router.create_schedule(_body_req(b'{"tool_kwargs": {}}'))
    assert resp.status_code == 400
    assert response_json(resp) == {
        "error": "invalid schedule create params: target_kind: Field required; target_name: Field required"
    }


async def test_create_tool_kwargs_not_object_400(install):
    install(_FakeTools(_MARKERS))
    resp = await router.create_schedule(_body_req(b'{"target_kind": "tool", "target_name": "t", "tool_kwargs": []}'))
    assert resp.status_code == 400
    assert response_json(resp) == {
        "error": "invalid schedule create params: tool_kwargs: Input should be a valid dictionary"
    }


async def test_create_unknown_cadence_kind_400(install):
    install(_FakeTools(_MARKERS))
    resp = await router.create_schedule(
        _body_req(b'{"target_kind": "tool", "target_name": "t", "cadence": {"kind": "solar"}}')
    )
    assert resp.status_code == 400
    assert response_error(resp).startswith("invalid schedule create params: ")


async def test_extract_create_forwards_runs_as_and_contract():
    # The HTTP edge must carry the runs_as key and every door-contract jq to the operation;
    # the extractor's returned dict is exactly what ``create_schedule`` is called with.
    body = (
        b'{"target_kind": "tool", "target_name": "send_report", "tool_kwargs": {"to": "a"},'
        b' "cadence": {"kind": "crontab", "minute": "0", "hour": "9"}, "runs_as": "k-42",'
        b' "start_expr": {"content": "start"}, "cancel_expr": {"content": "cancel"},'
        b' "resume_expr": {"content": "resume"}, "extras_expr": {"content": "extras"}}'
    )
    kwargs = await router._extract_create(_body_req(body))
    assert kwargs["runs_as"] == "k-42"
    assert kwargs["start_expr"].content == "start"
    assert kwargs["cancel_expr"].content == "cancel"
    assert kwargs["resume_expr"].content == "resume"
    assert kwargs["extras_expr"].content == "extras"
    assert (kwargs["target_kind"], kwargs["target_name"]) == ("tool", "send_report")
    assert kwargs["tool_kwargs"] == {"to": "a"}
    assert kwargs["cadence"] == CrontabCadence(minute="0", hour="9")


async def test_extract_create_absent_contract_fields_are_none():
    kwargs = await router._extract_create(_body_req(b'{"target_kind": "tool", "target_name": "send_report"}'))
    assert kwargs["runs_as"] is None
    assert kwargs["state_binding"] is None
    for field in ("start_expr", "cancel_expr", "resume_expr", "extras_expr"):
        assert kwargs[field] is None
    assert kwargs["tool_kwargs"] == {}
    assert kwargs["cadence"] is None
    assert kwargs["schedule_name"] is None


async def test_extract_create_bad_state_binding_400():
    with pytest.raises(BadRequestError) as excinfo:
        await router._extract_create(_body_req(b'{"target_kind": "tool", "target_name": "t", "state_binding": 5}'))
    assert str(excinfo.value).startswith("invalid schedule create params: ")


# -- GET /api/schedules/server-datetime --------------------------------------


async def test_server_datetime_happy(install):
    # No tool is dispatched at all: the door reads the platform's own clock and answers
    # the typed server-time structure.
    fake = install(_FakeTools(set()))
    resp = await router.server_datetime(path_params_request())
    assert resp.status_code == 200
    body = response_data(resp)
    assert set(body) == {"utc", "local", "system"}
    assert body["utc"]["iso"].endswith("+00:00")
    assert fake.run_calls == []


async def test_server_datetime_independent_of_backend(install):
    # No scheduling backend and no time tool installed -> still 200 from the platform clock.
    fake = install(_FakeTools(set()))
    resp = await router.server_datetime(path_params_request())
    assert resp.status_code == 200
    assert set(response_data(resp)) == {"utc", "local", "system"}
    assert fake.run_calls == []
