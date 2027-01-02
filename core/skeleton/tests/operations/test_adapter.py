"""The route-adapter helper: gate, parse, envelope, error mapping, and the
rules a route's method holds its operation's ``destructive`` declaration to."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncIterator, Awaitable
from datetime import UTC, datetime
from typing import Any, cast

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Receive, Scope, Send
from tai42_contract.errors import CompletionOwedError, UnavailableError
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.scan import _SpecApp as SpecApp
from tai42_skeleton.middleware import body_limit
from tai42_skeleton.middleware.body_limit import BodyLimitMiddleware
from tai42_skeleton.operations import adapter
from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation, operation_metadata_of
from tai42_skeleton.operations.errors import ConflictError, NotFoundError
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.settings.body_limit import BodyLimitSettings

from .._http_requests import http_request, json_request
from .._http_responses import response_data, response_json


def _run(awaitable: Awaitable[Response]) -> Response:
    return asyncio.run(cast("Any", awaitable))


class GreetRequest(BaseModel):
    name: str


def _register(reg, method="POST", path="/api/sample/greet", context_extractor=None, **op_kwargs):
    @operation(
        summary="Greet",
        tags=["sample"],
        request_model=GreetRequest,
        registry=reg,
        no_body_reason="test fixture: response body not under test",
        **op_kwargs,
    )
    async def greet(name: str) -> dict:
        """Greet by name."""
        if name == "missing":
            raise NotFoundError("no such name")
        if name == "conflict":
            raise ConflictError("already greeted")
        return {"greeting": f"hello {name}"}

    action = "read" if method.upper() in ("GET", "HEAD", "OPTIONS") else "write"
    handler = register_operation_route(
        SpecApp(),
        operation_metadata_of(greet),
        path=path,
        method=method,
        context_extractor=context_extractor,
        action=action,
        door=TEST_ROUTES_DOOR.name,
    )
    return greet, handler


def test_success_wraps_in_data_envelope():
    reg = OperationRegistry()
    _, handler = _register(reg)
    resp = _run(handler(json_request("POST", "/api/sample/greet", body={"name": "ann"})))
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"greeting": "hello ann"}}


def test_success_status_defaults_to_200_and_is_overridable():
    reg = OperationRegistry()

    @operation(
        summary="Accept",
        tags=["sample"],
        request_model=GreetRequest,
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def accept(name: str) -> dict:
        return {"queued": name}

    meta = operation_metadata_of(accept)
    handler = register_operation_route(
        SpecApp(),
        meta,
        path="/api/sample/accept",
        method="POST",
        success_status=202,
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    resp = _run(handler(json_request("POST", "/api/sample/accept", body={"name": "ann"})))
    # The enveloped success answers the declared 202 (accepted-but-detached), not 200.
    assert resp.status_code == 202
    assert response_json(resp) == {"data": {"queued": "ann"}}
    # The route metadata records the same success status for the spec.
    recorded = route_registry._routes["/api/sample/accept", ("POST",)]
    assert recorded.success_status == 202

    # A route that omits ``success_status`` keeps the 200 default.
    _, default_handler = _register(reg, path="/api/sample/greet")
    default_resp = _run(default_handler(json_request("POST", "/api/sample/greet", body={"name": "ann"})))
    assert default_resp.status_code == 200


def test_declared_error_maps_to_status():
    reg = OperationRegistry()
    _, handler = _register(reg)
    resp = _run(handler(json_request("POST", "/api/sample/greet", body={"name": "missing"})))
    assert resp.status_code == 404
    assert response_json(resp) == {"error": "no such name"}

    resp = _run(handler(json_request("POST", "/api/sample/greet", body={"name": "conflict"})))
    assert resp.status_code == 409


def test_the_run_tool_seams_door_refusal_answers_500_with_its_own_words():
    from tai42_contract.doors import DoorMayNotStartError

    reg = OperationRegistry()

    @operation(
        name="refusing_op",
        summary="An operation whose dispatch its door may not start",
        tags=["sample"],
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def refusing_op() -> dict:
        raise DoorMayNotStartError("model-call", "api:x")

    handler = register_operation_route(
        SpecApp(),
        operation_metadata_of(refusing_op),
        path="/api/refusing",
        method="POST",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    resp = _run(handler(json_request("POST", "/api/refusing", body={})))
    assert resp.status_code == 500
    assert response_json(resp) == {
        "error": "a model-call started through door api:x, which is not declared to start it"
    }


def test_a_declared_error_reply_carries_the_errors_extra_body_fields():
    from tai42_skeleton.operations.errors import OperationFailedError

    reg = OperationRegistry()

    @operation(
        summary="Fail",
        tags=["sample"],
        request_model=GreetRequest,
        registry=reg,
        no_body_reason="test fixture: response body not under test",
        errors=[OperationFailedError],
    )
    async def fail(name: str) -> dict:
        raise OperationFailedError("the change landed but the roll ran", extra={"recycle": None})

    handler = register_operation_route(
        SpecApp(),
        operation_metadata_of(fail),
        path="/api/sample/fail",
        method="POST",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    resp = _run(handler(json_request("POST", "/api/sample/fail", body={"name": "ann"})))

    assert resp.status_code == 500
    assert response_json(resp) == {"error": "the change landed but the roll ran", "recycle": None}


def test_validation_error_is_422():
    reg = OperationRegistry()
    _, handler = _register(reg)
    resp = _run(handler(json_request("POST", "/api/sample/greet", body={})))
    assert resp.status_code == 422


def test_validation_error_422_omits_input_values():
    # The 422 lists the failing field path + error type, but never the rejected
    # input value (a pydantic error entry carries it, and it could hold a secret).
    reg = OperationRegistry()
    _, handler = _register(reg)
    resp = _run(handler(json_request("POST", "/api/sample/greet", body={"name": ["leaked-99"]})))
    assert resp.status_code == 422
    assert "leaked-99" not in bytes(resp.body).decode()
    body = response_json(resp)
    assert body["error"] == "invalid request body"
    entry = body["fields"][0]
    assert entry["loc"] == ["name"]
    assert "type" in entry
    assert "input" not in entry
    assert "ctx" not in entry


def test_malformed_body_is_400():
    reg = OperationRegistry()
    _, handler = _register(reg)

    resp = _run(handler(http_request("POST", "/api/sample/greet", body=b"not json")))
    assert resp.status_code == 400


@pytest.mark.parametrize(
    ("chunks", "status", "error"),
    [
        ([b'{"name": "', b"a" * 64, b'"}'], 413, "request body exceeds TAI_BODY_LIMIT_MAX_BODY_BYTES (32 bytes)"),
        ([b'{"name": "ann', b'", oops'], 400, "malformed request body"),
        ([b"\xff\xfe"], 400, "malformed request body"),
    ],
)
async def test_a_streamed_body_over_the_size_limit_is_413_and_a_malformed_one_400(
    monkeypatch: pytest.MonkeyPatch, chunks: list[bytes], status: int, error: str
):
    monkeypatch.setattr(body_limit, "body_limit_settings", lambda: BodyLimitSettings(max_body_bytes=32))
    _, handler = _register(OperationRegistry())

    async def door(scope: Scope, receive: Receive, send: Send) -> None:
        response = await handler(Request(scope, receive))
        await response(scope, receive, send)

    async def streamed() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    transport = httpx.ASGITransport(app=BodyLimitMiddleware(door))
    async with httpx.AsyncClient(transport=transport, base_url="http://door.example") as client:
        answer = await client.post("/api/sample/greet", content=streamed())
    assert (answer.status_code, answer.json()) == (status, {"error": error})


def test_a_deeply_nested_body_is_malformed():
    _, handler = _register(OperationRegistry())
    resp = _run(handler(http_request("POST", "/api/sample/greet", body=b"[" * 200_000)))
    assert (resp.status_code, response_json(resp)) == (400, {"error": "malformed request body"})


def test_reload_gate_honored_on_route_edge():
    reg = OperationRegistry()
    _, handler = _register(reg, reload_gated=True)

    async def run():
        async with reload_gate.driving():
            return await handler(json_request("POST", "/api/sample/greet", body={"name": "ann"}))

    resp = asyncio.run(run())
    assert resp.status_code == 503
    assert response_json(resp)["reloading"] is True


def test_an_operation_holding_the_writer_exit_declares_it_to_its_route():
    reg = OperationRegistry()
    _register(reg, path="/api/sample/held", holds_writer_exit=True)
    recorded = next(r for r in route_registry.routes() if r.path == "/api/sample/held")
    assert recorded.holds_writer_exit is True
    assert recorded.answers_leaving is True


def test_an_operation_declaring_no_hold_declares_none_to_its_route():
    reg = OperationRegistry()
    _register(reg, path="/api/sample/unheld")
    recorded = next(r for r in route_registry.routes() if r.path == "/api/sample/unheld")
    assert recorded.holds_writer_exit is False
    assert recorded.answers_leaving is False


class _NotToldError(CompletionOwedError):
    """A kind of owed completion an operation names among its errors."""


def test_an_operation_naming_an_owed_completion_declares_it_apart_from_its_retriable_503():
    reg = OperationRegistry()
    _register(reg, path="/api/sample/owed", errors=[_NotToldError])
    recorded = next(r for r in route_registry.routes() if r.path == "/api/sample/owed")
    assert recorded.answers_completion_owed is True
    assert 503 not in recorded.error_statuses


def test_an_operation_naming_an_owed_completion_and_a_retriable_503_declares_both():
    reg = OperationRegistry()
    _register(reg, path="/api/sample/owed-or-busy", errors=[_NotToldError, UnavailableError])
    recorded = next(r for r in route_registry.routes() if r.path == "/api/sample/owed-or-busy")
    assert recorded.answers_completion_owed is True
    assert 503 in recorded.error_statuses


def test_a_door_parsing_its_body_publishes_the_parse_refusals():
    reg = OperationRegistry()
    _register(reg, path="/api/sample/parsed-body")
    recorded = next(r for r in route_registry.routes() if r.path == "/api/sample/parsed-body")
    assert {400, 422} <= set(recorded.error_statuses)


def test_a_door_parsing_its_query_publishes_the_422_and_no_malformed_body_400():
    reg = OperationRegistry()
    _register(reg, method="GET", path="/api/sample/parsed-query")
    recorded = next(r for r in route_registry.routes() if r.path == "/api/sample/parsed-query")
    assert 422 in recorded.error_statuses
    assert 400 not in recorded.error_statuses


def test_a_door_parsing_only_its_query_model_publishes_the_422():
    _tagged_things_handler(path="/api/sample/query-model-only")
    recorded = next(r for r in route_registry.routes() if r.path == "/api/sample/query-model-only")
    assert 422 in recorded.error_statuses


def test_a_door_whose_extractor_replaces_the_parse_publishes_no_parse_refusal():
    reg = OperationRegistry()

    async def extractor(request):
        return {"name": "ann"}

    _register(reg, path="/api/sample/extracted", context_extractor=extractor)
    recorded = next(r for r in route_registry.routes() if r.path == "/api/sample/extracted")
    assert not {400, 422} & set(recorded.error_statuses)


def test_path_params_passed_through():
    reg = OperationRegistry()

    @operation(
        summary="Detach",
        tags=["mcp"],
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def detach(title: str) -> dict:
        """Detach a server."""
        return {"detached": title}

    meta = operation_metadata_of(detach)
    handler = register_operation_route(
        SpecApp(),
        meta,
        path="/api/mcp-status/{title}/deregister",
        method="POST",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    resp = _run(handler(json_request("POST", "/api/mcp-status/srv/deregister", body={}, title="srv")))
    assert response_json(resp) == {"data": {"detached": "srv"}}


def test_delete_route_records_its_operations_destructive_declaration():
    reg = OperationRegistry()

    @operation(
        summary="Remove",
        tags=["tools"],
        destructive=True,
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def remove_thing() -> dict:
        """Remove a thing."""
        return {"removed": True}

    register_operation_route(
        SpecApp(),
        operation_metadata_of(remove_thing),
        path="/api/things/remove",
        method="DELETE",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    recorded = next(r for r in route_registry.routes() if r.path == "/api/things/remove")
    assert recorded.destructive is True


def test_delete_not_declaring_destructive_is_registration_error():
    reg = OperationRegistry()

    @operation(
        summary="Remove",
        tags=["tools"],
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def remove_undeclared() -> dict:
        """Remove a thing."""
        return {"removed": True}

    with pytest.raises(ValueError, match="does not declare destructive=True"):
        register_operation_route(
            SpecApp(),
            operation_metadata_of(remove_undeclared),
            path="/api/things/remove-undeclared",
            method="DELETE",
            action="write",
            door=TEST_ROUTES_DOOR.name,
        )
    assert operation_metadata_of(remove_undeclared).destructive is False


def test_get_declaring_destructive_is_registration_error():
    reg = OperationRegistry()

    @operation(
        summary="List",
        tags=["tools"],
        destructive=True,
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def list_things() -> dict:
        """List things."""
        return {}

    with pytest.raises(ValueError, match="never destructive"):
        register_operation_route(
            SpecApp(),
            operation_metadata_of(list_things),
            path="/api/things",
            method="GET",
            action="read",
            door=TEST_ROUTES_DOOR.name,
        )


def test_basemodel_result_is_serialized():
    reg = OperationRegistry()

    class Out(BaseModel):
        value: int

    @operation(summary="Make", tags=["things"], registry=reg, response_model=Out)
    async def make_thing() -> Out:
        """Make a thing."""
        return Out(value=7)

    handler = register_operation_route(
        SpecApp(),
        operation_metadata_of(make_thing),
        path="/api/things/make",
        method="POST",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    resp = _run(handler(json_request("POST", "/api/things/make", body={})))
    assert response_json(resp) == {"data": {"value": 7}}


def test_a_result_nesting_models_is_serialized_each_model_by_its_own_config():
    reg = OperationRegistry()

    class Stamped(BaseModel):
        value: int
        at: datetime

    class Aliased(BaseModel):
        model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)
        schema_: dict[str, Any] = Field(alias="schema")

    class Listing(BaseModel):
        items: list[dict[str, Any]]

    @operation(summary="List", tags=["things"], registry=reg, response_model=Listing)
    async def list_made_things() -> dict[str, Any]:
        """List the things made."""
        return {
            "items": [{"thing": Stamped(value=7, at=datetime(2026, 1, 2, tzinfo=UTC)), "shape": Aliased(schema={})}]
        }

    handler = register_operation_route(
        SpecApp(),
        operation_metadata_of(list_made_things),
        path="/api/things/made",
        method="POST",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    resp = _run(handler(json_request("POST", "/api/things/made", body={})))
    assert response_json(resp) == {
        "data": {"items": [{"thing": {"value": 7, "at": "2026-01-02T00:00:00Z"}, "shape": {"schema": {}}}]}
    }


class _Measured(BaseModel):
    reading: Any


class _Spelled(BaseModel):
    """Renders a non-finite float as a text."""

    model_config = ConfigDict(ser_json_inf_nan="strings")
    reading: float


@pytest.mark.parametrize(
    ("result", "value"),
    [
        ({"v": math.nan}, "nan"),
        ([1.0, -math.inf], "-inf"),
        (_Measured(reading=math.nan), "nan"),
        ({"rows": [_Measured(reading={"x": math.inf})]}, "inf"),
        (_Spelled(reading=-math.inf), "-inf"),
        (_Spelled(reading=math.nan), "nan"),
    ],
    ids=["dict", "list", "model", "nested-model", "model-spelling-it-as-text", "model-spelling-a-nan-as-text"],
)
def test_a_result_holding_a_non_finite_float_is_refused_never_rendered_as_null(result: object, value: str):
    reg = OperationRegistry()

    @operation(summary="Measure", tags=["things"], registry=reg, no_body_reason="test fixture: result under test")
    async def measure_thing() -> object:
        """Measure a thing."""
        return result

    handler = register_operation_route(
        SpecApp(),
        operation_metadata_of(measure_thing),
        path="/api/things/measure",
        method="POST",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    with pytest.raises(ValueError, match=rf"holds a number JSON cannot carry \({value}\)"):
        _run(handler(json_request("POST", "/api/things/measure", body={})))


def test_a_result_whose_render_spells_no_non_finite_float_is_walked_by_the_render_alone(
    monkeypatch: pytest.MonkeyPatch,
):
    walked: list[object] = []
    monkeypatch.setattr(adapter, "refuse_non_finite_floats", lambda rendered, _subject: walked.append(rendered))
    assert json.loads(adapter._render_envelope({"rows": [1.5, "text"]})) == {"data": {"rows": [1.5, "text"]}}
    assert walked == []
    assert json.loads(adapter._render_envelope({"rows": [None, "NaN"]})) == {"data": {"rows": [None, "NaN"]}}
    assert walked == [{"rows": [None, "NaN"]}]


class _Part(BaseModel):
    name: str
    note: str | None = None


class _PartsRequest(BaseModel):
    parts: list[_Part]


def test_a_body_reaches_the_operation_as_its_request_model_validated_it():
    reg = OperationRegistry()
    received: list[_Part] = []

    @operation(
        summary="Take",
        tags=["things"],
        request_model=_PartsRequest,
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def take_parts(parts: list[_Part]) -> dict[str, Any]:
        """Take the parts."""
        received.extend(parts)
        return {}

    handler = register_operation_route(
        SpecApp(),
        operation_metadata_of(take_parts),
        path="/api/things/parts",
        method="POST",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    body = {"parts": [{"name": "a"}, {"name": "b", "note": None}]}
    assert _run(handler(json_request("POST", "/api/things/parts", body=body))).status_code == 200
    assert [(part, part.model_fields_set) for part in received] == [
        (_Part(name="a"), {"name"}),
        (_Part(name="b"), {"name", "note"}),
    ]


@pytest.mark.parametrize(
    ("media", "wire_type"),
    [
        ("image", "image"),
        ("audio", "audio"),
        ("file", "resource"),
    ],
)
def test_media_result_is_serialized_to_its_wire_block(media: str, wire_type: str):
    # A fastmcp media return (``Image`` / ``Audio`` / ``File``) is not JSON-native;
    # the adapter converts it to its MCP content block so an operation returning
    # ``str | MediaBlock`` serves media over the HTTP envelope.
    from fastmcp.utilities.types import Audio, File, Image

    payloads = {
        "image": Image(data=b"\x89PNG\r\n", format="png"),
        "audio": Audio(data=b"RIFF....", format="wav"),
        "file": File(data=b"payload", format="bin"),
    }

    reg = OperationRegistry()

    @operation(
        summary="Load",
        tags=["things"],
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def load_media() -> object:
        """Load media."""
        return payloads[media]

    handler = register_operation_route(
        SpecApp(),
        operation_metadata_of(load_media),
        path="/api/things/media",
        method="POST",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    resp = _run(handler(json_request("POST", "/api/things/media", body={})))
    block = response_data(resp)
    assert block["type"] == wire_type


def test_context_extractor_supplies_kwargs():
    reg = OperationRegistry()

    @operation(
        summary="Echo",
        tags=["sample"],
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def echo(token: str) -> dict:
        """Echo a token."""
        return {"token": token}

    async def extractor(request):
        return {"token": request.headers.get("x-token", "")}

    meta = operation_metadata_of(echo)
    handler = register_operation_route(
        SpecApp(),
        meta,
        path="/api/echo",
        method="POST",
        context_extractor=extractor,
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )

    resp = _run(handler(http_request("POST", "/api/echo", headers={"x-token": "abc"})))
    assert response_json(resp) == {"data": {"token": "abc"}}


def test_context_extractor_error_maps_to_status():
    reg = OperationRegistry()

    @operation(
        summary="Guard",
        tags=["sample"],
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def guarded(token: str) -> dict:
        """Never reached when the extractor rejects."""
        return {"token": token}

    async def extractor(_request):
        raise NotFoundError("no token presented")

    meta = operation_metadata_of(guarded)
    handler = register_operation_route(
        SpecApp(),
        meta,
        path="/api/guard",
        method="POST",
        context_extractor=extractor,
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    resp = _run(handler(json_request("POST", "/api/guard", body={})))
    assert resp.status_code == 404
    assert response_json(resp) == {"error": "no token presented"}


def _list_things_handler():
    reg = OperationRegistry()

    class Query(BaseModel):
        limit: int = 10

    @operation(
        summary="List",
        tags=["tools"],
        request_model=Query,
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def list_things(limit: int) -> dict:
        """List things."""
        return {"limit": limit}

    meta = operation_metadata_of(list_things)
    return register_operation_route(
        SpecApp(), meta, path="/api/things", method="GET", action="read", door=TEST_ROUTES_DOOR.name
    )


def test_get_reads_query_params():
    resp = _run(_list_things_handler()(http_request("GET", "/api/things", query="limit=5")))
    assert response_json(resp) == {"data": {"limit": 5}}


def test_get_refuses_a_repeated_query_param_its_request_model_takes_once():
    resp = _run(_list_things_handler()(http_request("GET", "/api/things", query="limit=1&limit=2")))
    assert resp.status_code == 422
    assert response_json(resp) == {
        "error": "invalid query parameters",
        "fields": [{"loc": ["limit"], "type": "int_type"}],
    }


def test_get_refuses_an_invalid_query_param_with_its_member():
    resp = _run(_list_things_handler()(http_request("GET", "/api/things", query="limit=many")))
    assert resp.status_code == 422
    assert response_json(resp) == {
        "error": "invalid query parameters",
        "fields": [{"loc": ["limit"], "type": "int_parsing"}],
    }


def _tagged_things_handler(method: str = "GET", path: str = "/api/things"):
    reg = OperationRegistry()

    class Query(BaseModel):
        model_config = ConfigDict(extra="forbid")

        tag: list[str] | None = None
        limit: int = 10

    @operation(
        summary="List by tag",
        tags=["tools"],
        destructive=method == "DELETE",
        query_model=Query,
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def tagged_things(tag: list[str] | None = None, limit: int = 10) -> dict:
        """List things by tag."""
        return {"tag": tag, "limit": limit}

    action = "read" if method == "GET" else "write"
    return register_operation_route(
        SpecApp(),
        operation_metadata_of(tagged_things),
        path=path,
        method=method,
        action=action,
        door=TEST_ROUTES_DOOR.name,
    )


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_a_query_model_is_parsed_with_every_repetition_of_a_list_field(method):
    resp = _run(_tagged_things_handler(method)(http_request(method, "/api/things", query="tag=a&tag=b&limit=5")))
    assert response_json(resp) == {"data": {"tag": ["a", "b"], "limit": 5}}


def test_a_query_model_field_given_once_is_a_one_item_list():
    resp = _run(_tagged_things_handler()(http_request("GET", "/api/things", query="tag=a")))
    assert response_json(resp) == {"data": {"tag": ["a"], "limit": 10}}


@pytest.mark.parametrize(
    ("query", "refusal"),
    [("limit=1&limit=2", ["limit", "int_type"]), ("colour=red", ["colour", "extra_forbidden"])],
)
def test_a_query_the_query_model_refuses_is_a_422_naming_the_member(query, refusal):
    resp = _run(_tagged_things_handler()(http_request("GET", "/api/things", query=query)))
    assert resp.status_code == 422
    assert response_json(resp) == {
        "error": "invalid query parameters",
        "fields": [{"loc": [refusal[0]], "type": refusal[1]}],
    }


def test_a_write_door_reads_its_body_and_its_query_model():
    reg = OperationRegistry()

    class Query(BaseModel):
        force: bool = False

    @operation(
        summary="Greet",
        tags=["sample"],
        request_model=GreetRequest,
        query_model=Query,
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def greet(name: str, force: bool = False) -> dict:
        """Greet by name."""
        return {"name": name, "force": force}

    handler = register_operation_route(
        SpecApp(),
        operation_metadata_of(greet),
        path="/api/greet",
        method="POST",
        action="write",
        door=TEST_ROUTES_DOOR.name,
    )
    resp = _run(handler(json_request("POST", "/api/greet", body={"name": "ann"}, query="force=true")))
    assert response_json(resp) == {"data": {"name": "ann", "force": True}}


def test_a_read_door_reads_its_request_model_and_its_query_model_from_the_query():
    reg = OperationRegistry()

    class Query(BaseModel):
        force: bool = False

    @operation(
        summary="Read",
        tags=["sample"],
        request_model=GreetRequest,
        query_model=Query,
        registry=reg,
        no_body_reason="test fixture: response body not under test",
    )
    async def read(name: str, force: bool = False) -> dict:
        """Read by name."""
        return {"name": name, "force": force}

    handler = register_operation_route(
        SpecApp(),
        operation_metadata_of(read),
        path="/api/read",
        method="GET",
        action="read",
        door=TEST_ROUTES_DOOR.name,
    )
    resp = _run(handler(http_request("GET", "/api/read", query="name=ann&force=true")))
    assert response_json(resp) == {"data": {"name": "ann", "force": True}}
