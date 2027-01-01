"""OpenAPI emission — status responses: the coverage gate, the 503 sources and
their shapes, and per-door documented status sets."""

from __future__ import annotations

import pytest
from jsonschema import Draft202012Validator, ValidationError

from tai42_skeleton.app.reload_gate import REJECT_MESSAGE
from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.cli.openapi import _COMPLETION_OWED_DESCRIPTION

from .conftest import _openapi_path, _operation

# -- Coverage gate -----------------------------------------------------------


def test_every_api_route_appears_in_the_spec(spec: dict, api_routes: list[RouteMetadata]) -> None:
    assert api_routes, "no /api routes enumerated — the registry is empty"
    for meta in api_routes:
        for method in meta.methods:
            _operation(spec, meta, method)


def test_every_route_meets_the_self_describe_bar(api_routes: list[RouteMetadata]) -> None:
    for meta in api_routes:
        assert meta.summary, f"{meta.path} missing a summary"
        assert meta.tags, f"{meta.path} missing tags"
        assert isinstance(meta.authed, bool), f"{meta.path} has a non-bool authed"
        # A request model is REQUIRED for every authed route that reads a body; a
        # public external route (authed=False) may accept an opaque provider body.
        if meta.authed and meta.reads_body:
            assert meta.request_model or meta.request_models_by_media_type, (
                f"{meta.path} reads a body but declares no request model"
            )
        # A route declares a typed body OR a reasoned no-body, never a bare None:
        # response_model=None REQUIRES a non-blank no_body_reason (the registration
        # guard enforces this; the bar is mirrored here as the offline backstop for
        # core routers, exactly like reads_body => a request model above).
        if meta.response_model is None:
            assert meta.no_body_reason, f"{meta.path} declares response_model=None but no no_body_reason"
            assert meta.no_body_reason.strip(), f"{meta.path} declares response_model=None but a blank no_body_reason"
        else:
            assert isinstance(meta.response_model, type)


def test_gated_routes_declare_the_retriable_503(spec: dict, api_routes: list[RouteMetadata]) -> None:
    gated = [m for m in api_routes if m.reload_gated]
    assert gated, "no reload-gated routes derived — the reload-gate derivation is broken"
    for meta in gated:
        for method in meta.methods:
            op = _operation(spec, meta, method)
            assert "503" in op["responses"], f"gated route {method} {meta.path} lacks the 503 response"
            response = op["responses"]["503"]
            assert response["headers"]["Retry-After"]["schema"]["type"] == "integer"


# -- The four sources of a 503, and the SHAPE each publishes -----------------
#
# A 503 reaches a route from four independent sources that answer DIFFERENT bodies, so
# the published shape has to follow the source rather than the status:
#
# * a declared ``503`` (an operation's ``UnavailableError``, or a native handler that
#   declares one) answers the plain ``{"error": <message>}`` envelope — ``Error``;
# * the reload gate (``reload_gated``) answers the constant-message ``ReloadingError``
#   body plus a ``Retry-After`` header;
# * the leaving refusal (``answers_leaving``: every route holding the writer's exit, and run-tool,
#   which relays a projected change's refusal) answers ``{"error": …, "leaving": <reason>}`` —
#   ``LeavingError``: a worker that decided to leave refuses the change before it begins;
# * a landed change's owed completion (``answers_completion_owed``) answers
#   ``{"error": …, "completion_owed": true}`` — ``CompletionOwedError``: a change the request
#   made landed. Run-tool relays a projected change's.
#
# Every route publishing a 503 is pinned into its class below, so a route changing
# source — or a new one arriving — trips here and its shape is re-confirmed.
_ERROR = "Error"
_RELOADING = "ReloadingError"
_LEAVING = "LeavingError"
_COMPLETION_OWED = "CompletionOwedError"

_EXPECTED_503_GATE_ONLY: set[tuple[str, str]] = {
    ("DELETE", "/api/presets/{name}"),
    ("DELETE", "/api/sub-mcp/{slug}"),
    ("POST", "/api/checkpoints/sweep"),
    ("POST", "/api/mcp-status/reload-failed"),
    ("POST", "/api/mcp-status/{title}/deregister"),
    ("POST", "/api/mcp-status/{title}/reload"),
    # ``/api/presets`` create refuses a store-less deploy with a 501 (NotSupportedError),
    # not a declared 503, so only the reload gate's 503 remains here.
    ("POST", "/api/presets"),
    ("POST", "/api/presets/{name}/rename"),
    # The runs-index prune is reload-gated (a deployment-wide destructive purge, exactly
    # like the checkpoint sweep) and declares NO 503 of its own: with the store OFF it
    # reports a skip, never a 503. So the reload gate is its only 503 source.
    ("POST", "/api/runs/prune"),
    ("POST", "/api/sub-mcp"),
    ("POST", "/api/tools/reload"),
    ("POST", "/api/tools/remove"),
}

# The versioning store-unconfigured refusal is a 501, not a 503, so ``validate`` and
# the version-tags PUT (neither reload-gated) declare NO 503 at all and are absent
# from this set.
_EXPECTED_503_DECLARED_ONLY: set[tuple[str, str]] = {
    # The operator thread/person doors — the forget-thread DELETE, the erase-person DELETE and
    # the operator-send POST — declare the per-thread FIFO's full-queue UnavailableError
    # (retriable), and none is reload-gated, so each carries that 503 alone.
    ("DELETE", "/api/conversations/{route_name}/thread"),
    ("DELETE", "/api/conversations/persons/{person_id}"),
    # The person-locale PUT refuses a person being erased with a retriable 503 and changes
    # nothing; it is not reload-gated, so it carries that 503 alone.
    ("PUT", "/api/conversations/persons/{person_id}/locale"),
    # The served-media door answers a declared 503 (a record present but the blob provider
    # gone) with the plain ``{"error": ...}`` envelope; it is not reload-gated, so both its
    # GET and HEAD carry that 503 alone.
    ("GET", "/api/interactions/media/{media_id}"),
    ("HEAD", "/api/interactions/media/{media_id}"),
    # The member listing refuses a principal two accounts providers claim with a 503; it is not
    # reload-gated, so it carries that 503 alone.
    ("GET", "/api/auth/members"),
    ("GET", "/api/schedules"),
    # The open and the fork refuse a kind whose state lifetime or engine hosts declaration is not
    # valid, the files door answers a transfer the compute's end interrupted, and the media door a
    # media store that is unavailable, each with a 503; none is reload-gated, so each carries that
    # 503 alone.
    ("GET", "/api/sessions/{session_id}/files/{path:path}"),
    ("POST", "/api/media"),
    ("POST", "/api/sessions"),
    ("POST", "/api/sessions/{session_id}/fork"),
    ("PUT", "/api/sessions/{session_id}/files/{path:path}"),
    # The profile's create and edit ask the sandbox provider about a cap given, and a provider that
    # does not answer is a 503; neither is reload-gated, so each carries that 503 alone.
    ("POST", "/api/sandbox/profiles"),
    ("PUT", "/api/sandbox/profiles/{name}"),
    # A publish from a session whose files the compute's end interrupted answers a 503; it is not
    # reload-gated, so it carries that 503 alone.
    ("POST", "/api/publications/{name}/versions"),
    # A model call that loses its hold on its thread while it runs answers a 503 of its own.
    ("POST", "/api/model-call"),
    # The limits doors refuse a principal two accounts providers claim with a 503; none is
    # reload-gated, so each carries that 503 alone.
    ("GET", "/api/me/limits"),
    ("GET", "/api/limits/{person}"),
    ("PUT", "/api/limits/{person}"),
    # The advertised-tools read answers a 503 while the server's start is in progress
    # (``mcp-server-starting``) or while this worker has not loaded it (``mcp-server-not-loaded``);
    # it is not reload-gated, so it carries that 503 alone.
    ("GET", "/api/mcp-status/{title}/advertised-tools"),
    ("POST", "/api/conversations/{route_name}/thread/messages"),
    # The send door and the message-reaction door declare the transient channel-delivery
    # UnavailableError (503, retryable, carrying the medium's retry_after); neither is
    # reload-gated, so each carries that 503 alone.
    ("POST", "/api/notifications"),
    ("POST", "/api/conversations/{route_name}/messages/{message_id}/reaction"),
    # The states doors that read, scan or migrate records wait for the subject's or the state's pending
    # saves first: a save that does not finish within the drain timeout is a retriable 503.
    ("POST", "/api/state-retention/prune"),
    ("DELETE", "/api/states/{name}"),
    ("PUT", "/api/states/{name}"),
    ("PUT", "/api/state-templates/{name}"),
    ("DELETE", "/api/states/{name}/attachments/{template}"),
    ("PATCH", "/api/states/{name}/attachments/{template}"),
    ("PUT", "/api/states/{name}/attachments/{template}"),
    ("POST", "/api/states/{name}/records/search"),
    ("GET", "/api/states/{name}/records/check"),
    ("DELETE", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"),
    ("GET", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"),
    ("PATCH", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"),
    ("PUT", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"),
    ("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/deltas"),
    ("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/fold"),
    ("GET", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/template-jq/{program}"),
    ("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/template-jq/{program}"),
    ("GET", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/writes"),
    ("GET", "/api/states/{name}/stats"),
    ("GET", "/api/states/{name}/subjects"),
}

# The fleet soft restart holds the writer's exit and is neither reload-gated nor declares an
# ``UnavailableError``, so the leaving refusal is its only 503.
_EXPECTED_503_LEAVING_ONLY: set[tuple[str, str]] = {
    ("POST", "/api/fleet/reload-config"),
}

_EXPECTED_503_DECLARED_AND_GATE: set[tuple[str, str]] = {
    ("DELETE", "/api/schedules/{schedule_name}"),
    ("POST", "/api/schedules/{schedule_name}/share"),
    ("POST", "/api/schedules/{schedule_name}/unshare"),
    ("POST", "/api/conversations/{route_name}/events"),
    ("POST", "/api/conversations/{route_name}/messages"),
    ("POST", "/api/schedules"),
    # tool-runs keeps its declared 503: it is the per-worker CAPACITY UnavailableError
    # (retry later), independent of the store gate, which is a 501.
    ("POST", "/api/tool-runs"),
}

# Every reload-gated door that writes through the config service's write exclusion, or
# soft-restarts the fleet, holds the writer's exit: its leaving refusal sits beside the gate's own.
# The backup import is refused whole the same way.
_EXPECTED_503_GATE_AND_LEAVING: set[tuple[str, str]] = {
    ("PUT", "/api/mcp-config/entries/{title}/settings"),
    ("POST", "/api/backup/import"),
    ("DELETE", "/api/agents-config/entries/{title}"),
    ("DELETE", "/api/mcp-config/entries/{title}"),
    ("DELETE", "/api/tools-config/entries/{title}"),
    ("POST", "/api/agents-config/entries"),
    ("POST", "/api/api-tools"),
    ("POST", "/api/config/reload"),
    ("POST", "/api/tools-config/entries"),
    ("POST", "/api/tools/{name}/extensions"),
    ("POST", "/api/tools/{name}/extensions/combos"),
}

_EXPECTED_503_ALL_THREE: set[tuple[str, str]] = {
    # The marketplace mutations keep a declared 503 beside the reload gate and the leaving
    # refusal: it is the transient fleet-advisory-lock UnavailableError (retriable), NOT the store
    # gate, which refuses with a 501. An update whose new version changes an MCP tool selection
    # also refuses the listing 503s named below.
    ("POST", "/api/marketplace/install"),
    ("POST", "/api/marketplace/uninstall"),
    ("POST", "/api/marketplace/update"),
    ("POST", "/api/marketplace/upgrade-all"),
    # The writes that can change an MCP tool selection check the tools still used against the
    # listing this worker bound the server from; with no listing held they refuse a 503 while the
    # server's start is in progress (``mcp-server-starting``) or while this worker has not loaded
    # it (``mcp-server-not-loaded``), beside the reload gate's and the leaving refusal's own.
    ("POST", "/api/config/env"),
    ("POST", "/api/config/profiles/{name}/apply"),
    ("POST", "/api/manifest/replace"),
    ("POST", "/api/mcp-config"),
    ("POST", "/api/mcp-config/entries"),
    ("POST", "/api/mcp-config/secret-env"),
    ("PUT", "/api/mcp-config/entries/{title}/tool-filter"),
}

_EXPECTED_503_ALL_FOUR: set[tuple[str, str]] = {
    # The synchronous run-tool door declares the pending-save UnavailableError (a subject of the
    # run still has a pending state save after the drain timeout) and relays a projected change's
    # leaving refusal and its owed completion.
    ("POST", "/api/run-tool"),
}

_EXPECTED_503_COMPLETION_OWED_ONLY: set[tuple[str, str]] = {
    # The transfer answers a 503 where the record landed and its former owner is not yet told; it is not
    # reload-gated, so it carries that 503 alone.
    ("POST", "/api/ownership/team-things/{kind}/{name:path}/transfer"),
    # A principal's create, change and removal answer a 503 where it landed and a step it owes failed
    # or a reader of it is not yet told; none is reload-gated, so each carries that 503 alone.
    ("POST", "/api/auth/principals"),
    ("PUT", "/api/auth/principals/{user_id}"),
    ("DELETE", "/api/auth/principals/{user_id}"),
    # A member action whose end landed and its step failed or a reader of it is not yet told answers
    # that 503 once the provider finished its steps; it is not reload-gated, so it carries that 503 alone.
    ("POST", "/api/auth/member-actions/invoke"),
}

_EXPECTED_503_GATE_AND_COMPLETION_OWED: set[tuple[str, str]] = {
    # A save and a rollback answer a 503 where the version landed and an activation cascade of its
    # preset raised; both are reload-gated.
    ("POST", "/api/presets/{name}/rollback"),
    ("POST", "/api/presets/{name}/versions"),
    # Setting a place's lines is its kind's own save.
    ("PUT", "/api/media-formats/places/{kind}/{name}"),
}

# The shapes each class publishes, in the order the 503 slot lists them.
_EXPECTED_503_CLASSES: dict[tuple[str, ...], set[tuple[str, str]]] = {
    (_RELOADING,): _EXPECTED_503_GATE_ONLY,
    (_ERROR,): _EXPECTED_503_DECLARED_ONLY,
    (_LEAVING,): _EXPECTED_503_LEAVING_ONLY,
    (_COMPLETION_OWED,): _EXPECTED_503_COMPLETION_OWED_ONLY,
    (_ERROR, _RELOADING): _EXPECTED_503_DECLARED_AND_GATE,
    (_RELOADING, _LEAVING): _EXPECTED_503_GATE_AND_LEAVING,
    (_RELOADING, _COMPLETION_OWED): _EXPECTED_503_GATE_AND_COMPLETION_OWED,
    (_ERROR, _RELOADING, _LEAVING): _EXPECTED_503_ALL_THREE,
    (_ERROR, _RELOADING, _LEAVING, _COMPLETION_OWED): _EXPECTED_503_ALL_FOUR,
}

_EXPECTED_503_SHAPES: list[tuple[str, str, tuple[str, ...]]] = sorted(
    (method, path, shapes) for shapes, routes in _EXPECTED_503_CLASSES.items() for method, path in routes
)


def _503_source_classes(api_routes: list[RouteMetadata]) -> dict[tuple[str, ...], set[tuple[str, str]]]:
    classes: dict[tuple[str, ...], set[tuple[str, str]]] = {}
    for meta in api_routes:
        shapes = tuple(
            shape
            for shape, present in (
                (_ERROR, 503 in meta.error_statuses),
                (_RELOADING, meta.reload_gated),
                (_LEAVING, meta.answers_leaving),
                (_COMPLETION_OWED, meta.answers_completion_owed),
            )
            if present
        )
        if shapes:
            classes.setdefault(shapes, set()).update((method, meta.path) for method in meta.methods)
    return classes


def test_503_source_classes_match_ground_truth(api_routes: list[RouteMetadata]) -> None:
    assert _503_source_classes(api_routes) == _EXPECTED_503_CLASSES


@pytest.mark.parametrize(("method", "path", "shapes"), _EXPECTED_503_SHAPES)
def test_each_503_publishes_the_shape_of_each_of_its_sources(
    spec: dict, method: str, path: str, shapes: tuple[str, ...]
) -> None:
    # One source publishes its body's ``$ref``; several publish one slot admitting each body. The
    # ``Retry-After`` header rides exactly the slots the reload gate is a source of.
    response = spec["paths"][_openapi_path(path)][method.lower()]["responses"]["503"]
    refs = [{"$ref": f"#/components/schemas/{shape}"} for shape in shapes]
    expected_schema = refs[0] if len(refs) == 1 else {"anyOf": refs}
    assert response["content"]["application/json"]["schema"] == expected_schema
    if _RELOADING in shapes:
        assert response["headers"]["Retry-After"]["schema"] == {"type": "integer"}
    else:
        assert "headers" not in response


def test_a_declared_only_503_names_the_unavailable_reason(spec: dict) -> None:
    response = spec["paths"]["/api/notifications"]["post"]["responses"]["503"]
    assert response["description"] == "The server cannot serve this request right now; retry shortly."


@pytest.mark.parametrize(("method", "path"), sorted(_EXPECTED_503_COMPLETION_OWED_ONLY))
def test_an_owed_completion_503_is_described_as_landed_not_retriable(spec: dict, method: str, path: str) -> None:
    response = spec["paths"][_openapi_path(path)][method.lower()]["responses"]["503"]
    assert response["description"] == _COMPLETION_OWED_DESCRIPTION


def test_the_run_tool_503_names_the_retriable_reasons_then_the_owed_completion(spec: dict) -> None:
    response = spec["paths"]["/api/run-tool"]["post"]["responses"]["503"]
    assert response["description"] == (
        "The server cannot serve this request right now, or the server is applying a config reload, "
        f"or this worker is leaving and begins no change; retry shortly. {_COMPLETION_OWED_DESCRIPTION}"
    )


@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param({"error": REJECT_MESSAGE, "reloading": True}, id="reloading"),
        pytest.param({"error": "leaving — this worker is leaving", "leaving": "a restart"}, id="leaving"),
        pytest.param({"error": "Service Unavailable", "detail": "Initializing..."}, id="starting"),
        pytest.param({"error": "the api:tools door's identity cannot be bound: gone"}, id="unbound identity"),
        pytest.param({"error": "principal p was disabled", "completion_owed": False}, id="marker not true"),
    ],
)
def test_the_owed_completion_shape_admits_its_marked_body_and_no_refusal(spec: dict, refusal: dict) -> None:
    components = {"components": spec["components"]}
    owed = Draft202012Validator({"$ref": "#/components/schemas/CompletionOwedError", **components})
    owed.validate({"error": "principal p was disabled; its end is not yet complete: down", "completion_owed": True})
    with pytest.raises(ValidationError):
        owed.validate(refusal)


def test_the_leaving_shape_requires_the_message_and_the_reason(spec: dict) -> None:
    components = {"components": spec["components"]}
    leaving = Draft202012Validator({"$ref": "#/components/schemas/LeavingError", **components})
    leaving.validate({"error": "leaving — this worker is leaving (a restart) and begins no change", "leaving": "a"})
    with pytest.raises(ValidationError):
        leaving.validate({"error": "leaving — this worker is leaving (a restart) and begins no change"})
    with pytest.raises(ValidationError):
        leaving.validate({"leaving": "a restart"})


def test_the_combined_503_schema_admits_every_body_and_oneof_would_not(spec: dict) -> None:
    """The combined shape is ``anyOf`` for a reason, pinned by validating real bodies.

    ``Error`` constrains only ``error``, so a reloading, a leaving or an owed body satisfies two
    branches. Under ``anyOf`` each real body validates; under ``oneOf`` — exactly one
    branch — the route's own answer would fail the spec it is published under.
    """
    combined = spec["paths"]["/api/run-tool"]["post"]["responses"]["503"]["content"]["application/json"]["schema"]
    # The published component schemas ride along so the document-relative ``$ref``s in the
    # combined schema resolve exactly as they do in the spec.
    components = {"components": spec["components"]}
    reloading_body = {"error": REJECT_MESSAGE, "reloading": True}
    leaving_body = {"error": "leaving — this worker is leaving (a restart) and begins no change", "leaving": "a"}
    owed_body = {"error": "preset p is usr-2's now; its former owner is not yet told: down", "completion_owed": True}
    unavailable_body = {"error": "a subject of the run has a pending save"}

    any_of = Draft202012Validator({**combined, **components})
    for body in (reloading_body, leaving_body, owed_body, unavailable_body):
        any_of.validate(body)

    one_of = Draft202012Validator({"oneOf": combined["anyOf"], **components})
    for body in (reloading_body, leaving_body, owed_body):
        with pytest.raises(ValidationError):
            one_of.validate(body)


# The reload-gated routes, hand-maintained as ground truth. ``reload_gated`` is
# DECLARED per route (an operation's metadata, or a native handler's explicit
# declaration). Pinning the declared set to this list turns any change to the
# gated surface into a test failure, forcing the author to confirm the 503
# coverage.
_EXPECTED_RELOAD_GATED: set[tuple[str, str]] = {
    ("POST", "/api/agents-config/entries"),
    ("DELETE", "/api/agents-config/entries/{title}"),
    ("POST", "/api/api-tools"),
    ("POST", "/api/backup/import"),
    ("POST", "/api/checkpoints/sweep"),
    ("POST", "/api/config/env"),
    ("POST", "/api/config/profiles/{name}/apply"),
    ("POST", "/api/config/reload"),
    ("POST", "/api/conversations/{route_name}/events"),
    ("POST", "/api/conversations/{route_name}/messages"),
    ("POST", "/api/manifest/replace"),
    ("POST", "/api/marketplace/install"),
    ("POST", "/api/marketplace/uninstall"),
    ("POST", "/api/marketplace/update"),
    ("POST", "/api/marketplace/upgrade-all"),
    ("POST", "/api/mcp-config"),
    ("POST", "/api/mcp-config/entries"),
    ("DELETE", "/api/mcp-config/entries/{title}"),
    ("PUT", "/api/mcp-config/entries/{title}/tool-filter"),
    ("PUT", "/api/mcp-config/entries/{title}/settings"),
    ("POST", "/api/mcp-config/secret-env"),
    ("POST", "/api/mcp-status/reload-failed"),
    ("POST", "/api/mcp-status/{title}/deregister"),
    ("POST", "/api/mcp-status/{title}/reload"),
    ("PUT", "/api/media-formats/places/{kind}/{name}"),
    ("POST", "/api/presets"),
    ("DELETE", "/api/presets/{name}"),
    ("POST", "/api/presets/{name}/rename"),
    ("POST", "/api/presets/{name}/rollback"),
    ("POST", "/api/presets/{name}/versions"),
    ("POST", "/api/run-tool"),
    ("POST", "/api/runs/prune"),
    ("POST", "/api/schedules"),
    ("DELETE", "/api/schedules/{schedule_name}"),
    ("POST", "/api/schedules/{schedule_name}/share"),
    ("POST", "/api/schedules/{schedule_name}/unshare"),
    ("POST", "/api/sub-mcp"),
    ("DELETE", "/api/sub-mcp/{slug}"),
    ("POST", "/api/tool-runs"),
    ("POST", "/api/tools-config/entries"),
    ("DELETE", "/api/tools-config/entries/{title}"),
    ("POST", "/api/tools/reload"),
    ("POST", "/api/tools/remove"),
    ("POST", "/api/tools/{name}/extensions"),
    ("POST", "/api/tools/{name}/extensions/combos"),
}

# The body-reading routes, hand-maintained as ground truth (same coverage intent as
# the gated set: ``reads_body`` is declared per route, so pinning the full set trips
# on any change to the body-reading surface).
_EXPECTED_READS_BODY: set[tuple[str, str]] = {
    ("POST", "/api/model-call"),
    ("POST", "/api/sessions"),
    ("POST", "/api/sessions/{session_id}/input"),
    ("POST", "/api/sessions/{session_id}/close"),
    ("POST", "/api/sessions/{session_id}/agent-version"),
    ("POST", "/api/sessions/{session_id}/rewind"),
    ("POST", "/api/sessions/{session_id}/fork"),
    ("PUT", "/api/sessions/{session_id}/files/{path:path}"),
    ("POST", "/api/media"),
    ("POST", "/api/media-formats/conversions"),
    ("PUT", "/api/media-formats/conversions/{from_format}/{to_format}/default"),
    ("POST", "/api/media-formats/my-conversions"),
    ("PUT", "/api/media-formats/my-conversions/{from_format}/{to_format}/default"),
    ("PUT", "/api/media-formats/places/{kind}/{name}"),
    ("POST", "/api/agents-config/entries"),
    ("POST", "/api/agents"),
    ("POST", "/api/agents/validate"),
    ("POST", "/api/agents/{name}/rename"),
    ("POST", "/api/agents/{name}/rollback"),
    ("POST", "/api/agents/{name}/share"),
    ("POST", "/api/agents/{name}/versions"),
    ("PUT", "/api/agents/{name}/versions/{version}/tags"),
    ("POST", "/api/api-tools"),
    ("POST", "/api/auth/api-keys"),
    ("PUT", "/api/auth/api-keys/{user_id}"),
    ("POST", "/api/auth/api-keys/{user_id}/policy/rollback"),
    ("POST", "/api/auth/api-keys/{user_id}/scopes"),
    ("POST", "/api/auth/claim-links"),
    ("POST", "/api/auth/member-actions/invoke"),
    ("POST", "/api/auth/roles"),
    ("PUT", "/api/auth/roles/{name}"),
    ("POST", "/api/auth/roles/{name}/grants"),
    ("POST", "/api/auth/roles/{name}/rollback"),
    ("POST", "/api/auth/scopes"),
    ("DELETE", "/api/auth/scopes/urls"),
    ("POST", "/api/auth/public-routes"),
    ("DELETE", "/api/auth/public-routes"),
    ("POST", "/api/auth/validate-condition"),
    ("POST", "/api/fleet/reload-config"),
    ("POST", "/api/backup/export"),
    ("POST", "/api/backup/import"),
    ("POST", "/api/backup/publication-files"),
    ("POST", "/api/config/env"),
    ("POST", "/api/config/reload"),
    ("PUT", "/api/config/profiles/{name}"),
    ("POST", "/api/config/profiles/{name}/rollback"),
    ("POST", "/api/connections/start"),
    ("POST", "/api/connections/{connection_id}/confirm-ask"),
    ("POST", "/api/connections/{connection_id}/reconnect"),
    ("PUT", "/api/connections/{connection_id}/sub-services"),
    ("PUT", "/api/connections/{connection_id}/settings"),
    ("POST", "/api/connections/{connection_id}/share"),
    ("POST", "/api/connections/oauth/complete"),
    ("POST", "/api/connectors"),
    ("POST", "/api/connectors/discover"),
    ("PUT", "/api/connectors/{connector_id}"),
    ("POST", "/api/connectors/{connector_id}/share"),
    ("PUT", "/api/connectors/{connector_id}/vendor-app"),
    ("POST", "/api/conversations/{route_name}"),
    ("POST", "/api/conversations/{route_name}/share"),
    ("POST", "/api/conversations/{route_name}/events"),
    ("POST", "/api/conversations/{route_name}/messages"),
    ("POST", "/api/conversations/{route_name}/messages/{message_id}/reaction"),
    ("POST", "/api/conversations/{route_name}/thread/messages"),
    ("PUT", "/api/conversations/{route_name}/thread/mode"),
    ("PUT", "/api/conversations/persons/{person_id}/locale"),
    ("PUT", "/api/conversation-configs/{target_kind}/{target_name}"),
    ("POST", "/api/delete-template"),
    ("POST", "/api/delete-template-dir"),
    ("POST", "/api/hooks"),
    ("POST", "/api/hooks/{name}/share"),
    ("POST", "/api/hooks/trigger-links/{name}/share"),
    ("POST", "/api/hooks/trigger-links"),
    ("PUT", "/api/hooks/topics/{topic}/verifier"),
    ("POST", "/api/interactions/{interaction_id}/answer"),
    ("POST", "/api/interactions/{interaction_id}/react"),
    ("PUT", "/api/jq-library/files"),
    ("POST", "/api/jq-library/files/{key:path}/share"),
    ("POST", "/api/setup"),
    ("POST", "/api/auth/principals"),
    ("PUT", "/api/auth/principals/{user_id}"),
    ("DELETE", "/api/auth/principals/{user_id}"),
    ("PUT", "/api/limits/{person}"),
    ("POST", "/api/ownership/team-things/{kind}/{name:path}/transfer"),
    ("POST", "/api/login/claim"),
    ("POST", "/api/manifest/replace"),
    ("POST", "/api/marketplace/install"),
    ("POST", "/api/marketplace/install/preview"),
    ("POST", "/api/marketplace/uninstall"),
    ("POST", "/api/marketplace/update"),
    ("POST", "/api/mcp-config"),
    ("POST", "/api/mcp-config/entries"),
    ("POST", "/api/mcp-config/secret-env"),
    ("POST", "/api/mcp-status/reload-failed"),
    ("POST", "/api/mcp-status/{title}/deregister"),
    ("POST", "/api/mcp-status/{title}/reload"),
    ("PUT", "/api/mcp-config/entries/{title}/tool-filter"),
    ("PUT", "/api/mcp-config/entries/{title}/settings"),
    ("POST", "/api/notifications"),
    ("POST", "/api/presets"),
    ("POST", "/api/presets/validate"),
    ("POST", "/api/presets/{name}/versions/validate"),
    ("POST", "/api/presets/{name}/rename"),
    ("POST", "/api/presets/{name}/rollback"),
    ("POST", "/api/presets/{name}/share"),
    ("POST", "/api/presets/{name}/versions"),
    ("PUT", "/api/presets/{name}/versions/{version}/tags"),
    ("PUT", "/api/state-templates/{name}"),
    ("POST", "/api/state-templates/{name}/share"),
    ("PUT", "/api/states/{name}"),
    ("POST", "/api/states/{name}/share"),
    ("DELETE", "/api/states/{name}/attachments/{template}"),
    ("PUT", "/api/states/{name}/attachments/{template}"),
    ("PATCH", "/api/states/{name}/attachments/{template}"),
    ("POST", "/api/states/{name}/attachments/{template}/check"),
    ("POST", "/api/states/{name}/records/search"),
    ("POST", "/api/states/{name}/records/validate"),
    ("PUT", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"),
    ("PATCH", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"),
    ("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/deltas"),
    ("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/fold"),
    ("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/template-jq/{program}"),
    ("POST", "/api/render-template"),
    ("POST", "/api/publications"),
    ("POST", "/api/publications/{name}/live"),
    ("POST", "/api/publications/{name}/rename"),
    ("PUT", "/api/publications/{name}/settings"),
    ("POST", "/api/publications/{name}/share"),
    ("POST", "/api/publications/{name}/versions"),
    ("POST", "/api/resources/get"),
    ("POST", "/api/run-tool"),
    ("POST", "/api/sandbox/profiles"),
    ("PUT", "/api/sandbox/profiles/{name}"),
    ("POST", "/api/sandbox/profiles/{name}/share"),
    ("POST", "/api/schedules"),
    ("POST", "/api/schedules/{schedule_name}/share"),
    ("POST", "/api/storage/resources"),
    ("POST", "/api/storage/resources/{resource_id:path}/share"),
    ("POST", "/api/sub-mcp"),
    ("POST", "/api/template"),
    ("PATCH", "/api/tool-meta/tools/{tool_name}"),
    ("POST", "/api/tool-meta/folders"),
    ("POST", "/api/tool-meta/folders/{folder_id}/move"),
    ("POST", "/api/tool-meta/folders/{folder_id}/rename"),
    ("POST", "/api/tool-runs"),
    ("POST", "/api/tools-config/entries"),
    ("POST", "/api/tools/reload"),
    ("POST", "/api/tools/remove"),
    ("POST", "/api/tools/{name}/extensions"),
    ("POST", "/api/tools/{name}/extensions/combos"),
    ("POST", "/api/upload-template"),
    ("POST", "/api/variables"),
    ("PUT", "/api/variables/{name}"),
    ("POST", "/api/variables/{name}/share"),
}


def test_declared_reload_gated_set_matches_ground_truth(api_routes: list[RouteMetadata]) -> None:
    declared = {(method, meta.path) for meta in api_routes if meta.reload_gated for method in meta.methods}
    assert declared == _EXPECTED_RELOAD_GATED


def test_declared_reads_body_set_matches_ground_truth(api_routes: list[RouteMetadata]) -> None:
    declared = {(method, meta.path) for meta in api_routes if meta.reads_body for method in meta.methods}
    assert declared == _EXPECTED_READS_BODY


def test_every_publications_route_declares_the_refusal_while_publishing_is_off(api_routes: list[RouteMetadata]) -> None:
    family = [meta for meta in api_routes if meta.path.startswith(("/api/publications", "/api/publishing"))]
    undeclared = {meta.path for meta in family if 501 not in meta.error_statuses}
    assert (len(family), undeclared) == (15, {"/api/publishing/tls-ask"})


def test_tool_runs_submission_documents_the_202_accepted(spec: dict) -> None:
    responses = spec["paths"]["/api/tool-runs"]["post"]["responses"]
    assert "202" in responses, "the detached tool-run submission returns 202, not 200"
    assert "200" not in responses
    assert responses["202"]["content"]["application/json"]["schema"]["required"] == ["data"]


def test_callback_documents_html_get_and_json_post(spec: dict) -> None:
    # The callback door is one registration with two methods that answer different
    # media types: GET serves the browser confirm page (HTML) while POST is the
    # programmatic answer door returning the ``{"data": ...}`` JSON envelope.
    callback = spec["paths"]["/api/interactions/callback/{ticket}"]
    get_content = callback["get"]["responses"]["200"]["content"]
    assert list(get_content) == ["text/html"]
    post_content = callback["post"]["responses"]["200"]["content"]
    assert list(post_content) == ["application/json"]
    assert post_content["application/json"]["schema"]["required"] == ["data"]


def test_callback_documents_its_error_statuses(spec: dict, api_routes: list[RouteMetadata]) -> None:
    # The callback door declares the full set it answers: 400 (malformed JSON body),
    # 401 (failed verification), 404 (unknown/expired ticket), 409 (a caller ask,
    # answerable only by its calling run), 413 (oversized body/query), 500 (verifier
    # error), 502 (a submit check that failed). Pinned as ground truth so a change to
    # the declared set trips here.
    (callback,) = [m for m in api_routes if m.path == "/api/interactions/callback/{ticket}"]
    assert set(callback.error_statuses) == {400, 401, 404, 409, 413, 500, 502}
    responses = spec["paths"]["/api/interactions/callback/{ticket}"]["post"]["responses"]
    for status in ("400", "401", "404", "409", "413", "500", "502"):
        assert status in responses, f"callback POST is missing the {status} response"


# The one observability route that issues no backend read: it serves the reader's pure
# declarations (``list_capability``, ``metrics_capability``, ``max_page_size``), which never
# raise ``MonitoringReadNotSupportedError``.
_OBSERVABILITY_DECLARATION_ROUTE = "/api/observability/capabilities"


def test_observability_routes_document_the_501(api_routes: list[RouteMetadata]) -> None:
    # Every observability route that reads the backend answers 501 when monitoring reads
    # are unsupported (MonitoringReadNotSupportedError), so each declares it.
    observability = [m for m in api_routes if m.path.startswith("/api/observability/")]
    assert observability, "no observability routes enumerated"
    reads = [m for m in observability if m.path != _OBSERVABILITY_DECLARATION_ROUTE]
    assert len(reads) == len(observability) - 1, "the capabilities route is not enumerated"
    for meta in reads:
        assert 501 in meta.error_statuses, f"{meta.path} lost the 501"


def test_observability_capabilities_route_declares_no_501(api_routes: list[RouteMetadata]) -> None:
    (capabilities,) = [m for m in api_routes if m.path == _OBSERVABILITY_DECLARATION_ROUTE]
    assert 501 not in capabilities.error_statuses


# The uniform-gating doors that refuse with a 501 ``NotSupportedError`` (carrying
# a machine-readable ``code``) when their DB-backed feature is OFF — the honest
# refusal a mutation answers on an unconfigured store, and the SSE stream's
# before-body 501. Same declared-error mechanics as the observability 501 precedent:
# ``NotSupportedError`` in the operation's ``errors=`` (or the custom route's
# ``error_statuses``) puts a 501 in the emitted spec, and the ``code`` rides the
# error body exactly as observability's does. Pinned as a subset each door must
# declare, so a lost 501 trips here.
_OFF_GATE_501_DOORS: set[tuple[str, str]] = {
    ("POST", "/api/tool-runs"),
    ("GET", "/api/interactions/stream"),
    ("POST", "/api/notifications"),
    ("POST", "/api/marketplace/install"),
    ("POST", "/api/marketplace/install/preview"),
    ("POST", "/api/marketplace/uninstall"),
    ("POST", "/api/marketplace/update"),
    ("POST", "/api/marketplace/upgrade-all"),
    ("PATCH", "/api/tool-meta/tools/{tool_name}"),
    ("POST", "/api/tool-meta/folders"),
    ("POST", "/api/media-formats/conversions"),
    ("PUT", "/api/media-formats/conversions/{from_format}/{to_format}/default"),
    ("DELETE", "/api/media-formats/conversions/{from_format}/{to_format}/{tool}"),
    ("POST", "/api/media-formats/my-conversions"),
    ("PUT", "/api/media-formats/my-conversions/{from_format}/{to_format}/default"),
    ("DELETE", "/api/media-formats/my-conversions/{from_format}/{to_format}/{tool}"),
    ("POST", "/api/connections/start"),
    ("POST", "/api/presets"),
    ("POST", "/api/presets/validate"),
    ("POST", "/api/presets/{name}/versions/validate"),
    ("PUT", "/api/presets/{name}/versions/{version}/tags"),
    ("POST", "/api/auth/api-keys"),
    ("PUT", "/api/auth/api-keys/{user_id}"),
    ("DELETE", "/api/auth/api-keys/{user_id}"),
    # The residual access-control mutations gate OFF identically when
    # ACCESS_CONTROL_ENABLE=false — scope/public-route/claim/policy writes all refuse
    # with the same 501 rather than operate the store under the synthetic admin.
    ("POST", "/api/auth/scopes"),
    ("DELETE", "/api/auth/scopes/urls"),
    ("DELETE", "/api/auth/scopes/{scope_id}"),
    ("POST", "/api/auth/public-routes"),
    ("DELETE", "/api/auth/public-routes"),
    ("POST", "/api/auth/claim-links"),
    ("POST", "/api/auth/api-keys/{user_id}/policy/rollback"),
    # The media door refuses a deployment with no redis conversations backend, which holds its metadata.
    ("POST", "/api/media"),
}


@pytest.mark.parametrize(("method", "path"), sorted(_OFF_GATE_501_DOORS))
def test_off_gate_doors_document_the_501(spec: dict, api_routes: list[RouteMetadata], method: str, path: str) -> None:
    # Both halves are pinned: the route declares the 501 in its metadata, and the
    # emitted operation publishes a 501 response — so a dropped OFF gate trips here.
    (meta,) = [m for m in api_routes if m.path == path and method in m.methods]
    assert 501 in meta.error_statuses, f"{method} {path} lost its OFF-gate 501"
    assert "501" in spec["paths"][path][method.lower()]["responses"], f"{method} {path} 501 missing from the spec"


def test_the_interactions_stream_documents_its_resume_refusals(spec: dict, api_routes: list[RouteMetadata]) -> None:
    # A malformed Last-Event-ID answers 400 and one no longer in the retained stream 410,
    # both before the SSE body; the route declares them and the spec publishes them.
    (meta,) = [m for m in api_routes if m.path == "/api/interactions/stream" and "GET" in m.methods]
    assert set(meta.error_statuses) == {400, 401, 410, 501}
    assert {"400", "410"} <= set(_operation(spec, meta, "GET")["responses"])


_STORED_OBJECT_DELETE_DOORS: dict[tuple[str, str], set[int]] = {
    ("POST", "/api/delete-template"): {400, 401, 403, 404, 409, 500, 501},
    ("POST", "/api/delete-template-dir"): {400, 401, 403, 404, 409, 500, 501},
    ("DELETE", "/api/storage/resources/{resource_id:path}"): {400, 401, 403, 404, 409, 500, 501},
    ("DELETE", "/api/storage/dirs/{dir_path:path}"): {400, 401, 403, 404, 409, 500, 501},
}


@pytest.mark.parametrize(("method", "path"), sorted(_STORED_OBJECT_DELETE_DOORS))
def test_a_stored_object_delete_door_documents_the_held_409(
    spec: dict, api_routes: list[RouteMetadata], method: str, path: str
) -> None:
    # A delete refused because a stored object names what it removes is a 409; a holder
    # that cannot be read is a 500.
    (meta,) = [m for m in api_routes if m.path == path and method in m.methods]
    assert set(meta.error_statuses) == _STORED_OBJECT_DELETE_DOORS[(method, path)]
    assert "409" in _operation(spec, meta, method)["responses"]


@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_the_session_files_doors_document_the_501_of_a_verb_the_provider_lacks(
    spec: dict, api_routes: list[RouteMetadata], method: str
) -> None:
    path = "/api/sessions/{session_id}/files/{path:path}"
    (meta,) = [m for m in api_routes if m.path == path and method in m.methods]
    assert 501 in meta.error_statuses
    assert "501" in _operation(spec, meta, method)["responses"]


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_resource_load_doors_document_the_files_extra_501(
    spec: dict, api_routes: list[RouteMetadata], method: str
) -> None:
    # A deployment without the ``files`` extra answers the typed 501 on both resource doors.
    (meta,) = [m for m in api_routes if m.path == "/api/resources/get" and method in m.methods]
    assert 501 in meta.error_statuses
    assert "501" in spec["paths"]["/api/resources/get"][method.lower()]["responses"]


def test_the_install_preview_documents_the_500_of_an_unreadable_stored_install(
    spec: dict, api_routes: list[RouteMetadata]
) -> None:
    # A stored install whose ref or spec does not read is corrupt local state, a 500.
    (meta,) = [m for m in api_routes if m.path == "/api/marketplace/install/preview" and "POST" in m.methods]
    assert 500 in meta.error_statuses
    assert "500" in _operation(spec, meta, "POST")["responses"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/api/auth/scopes/urls"),
        ("DELETE", "/api/auth/public-routes"),
    ],
)
def test_scope_url_delete_doors_document_the_400(
    spec: dict, api_routes: list[RouteMetadata], method: str, path: str
) -> None:
    # Both delete doors validate their JSON body at the request edge (a blank/missing
    # ``url`` is a 400) before the operation runs (a url that was never mapped is a 404),
    # and refuse with a 501 when access control is disabled (the OFF gate), so each
    # documents {400, 401, 404, 501} — the 400 the extractor answers must be in the spec,
    # not just the runtime.
    (meta,) = [m for m in api_routes if m.path == path and method in m.methods]
    assert set(meta.error_statuses) == {400, 401, 404, 501}
    responses = spec["paths"][path][method.lower()]["responses"]
    assert "400" in responses, f"{method} {path} is missing the 400 response"


# The five run-any-tool doors and the exact status set each declares, hand-maintained as
# ground truth. All five dispatch a named tool and share one error story: a typed
# ``PermissionDeniedError`` from under the dispatch passes through (403 on every one) and any
# other raise is enveloped as an ``OperationFailedError`` (500 on every one). The sets are the
# statuses each door answers with the plain ``{"error": ...}`` envelope — its ``errors=``
# list plus the 401 the authed flag adds. The reload gate's 503 and the leaving refusal's are NOT
# among them (each answers a body of its own); the doors among these that answer one carry it via
# ``reload_gated`` or ``answers_leaving``, and the test adds the 503 to the expected SPEC responses
# from those flags.
#
# Declared is not the same as reachable, and nothing here says a door cannot answer a
# status it leaves undeclared. ``PermissionDeniedError`` is only the sharpest case of the
# passthrough: the dispatch re-raises EVERY ``OperationError`` the inner tool raises, so
# a tool whose body raises its own ``NotFoundError`` answers 404 through a door whose set
# below holds none. That status belongs to the inner tool, not to the door's contract —
# the equality is over what each door DECLARES, which is what a client reads off the spec.
_EXPECTED_TOOL_DISPATCH_DOOR_STATUSES: dict[tuple[str, str], set[int]] = {
    # BadRequestError, 401 authed, PermissionDeniedError, NotFoundError, ConflictError (409 — a
    # subject of the run is held by a failed pending state save), UpstreamError (502 — a tool
    # result no JSON encoder can render is a bad-tool-output fault), UnavailableError (503 — a
    # subject's pending state save did not finish in time), NotSupportedError (501 — a tool that
    # needs an optional extra the deployment lacks), OperationFailedError — and the reload gate's
    # and the relayed leaving refusal's own 503 beside it.
    ("POST", "/api/run-tool"): {400, 401, 403, 404, 409, 500, 501, 502, 503},
    # 401 authed, PermissionDeniedError, OperationFailedError, NotSupportedError, UnavailableError
    # (503 — this door is not reload-gated, so the dispatch seam is its only source).
    ("GET", "/api/schedules"): {401, 403, 500, 501, 503},
    # BadRequestError, 401 authed, PermissionDeniedError, NotFoundError, ConflictError (409 — the
    # schedule's state binding names an occupied attach path), OperationFailedError,
    # NotSupportedError, UnavailableError (503) — and the reload gate's own 503 beside it.
    ("POST", "/api/schedules"): {400, 401, 403, 404, 409, 500, 501, 503},
    # 401 authed, PermissionDeniedError and OwnerUnboundError (403), RecordOutOfReachError (404 —
    # the schedule is not the caller's or does not exist), OwnerEndedError (409 — the owner has
    # ended), OperationFailedError, NotSupportedError, UnavailableError (503) — and the reload
    # gate's own 503 beside it.
    ("DELETE", "/api/schedules/{schedule_name}"): {401, 403, 404, 409, 500, 501, 503},
}


@pytest.mark.parametrize(("method", "path"), sorted(_EXPECTED_TOOL_DISPATCH_DOOR_STATUSES))
def test_tool_dispatch_doors_declare_their_exact_status_sets(
    spec: dict, api_routes: list[RouteMetadata], method: str, path: str
) -> None:
    # Both halves are pinned by EQUALITY: the route's declared error set, and the emitted
    # operation's response codes. Beyond the declared set an emitted operation carries its
    # ``200`` success (none of the five declares a second success code —
    # ``test_declared_additional_success_set_matches_ground_truth`` pins that) and, for a
    # door answering the reload gate's or the leaving refusal's 503, that 503; so an extra or a
    # missing code in the spec fails here.
    expected = _EXPECTED_TOOL_DISPATCH_DOOR_STATUSES[(method, path)]
    (meta,) = [m for m in api_routes if m.path == path and method in m.methods]
    assert set(meta.error_statuses) == expected
    published = {str(status) for status in expected} | {"200"}
    if meta.reload_gated or meta.answers_leaving:
        published.add("503")
    responses = spec["paths"][path][method.lower()]["responses"]
    assert set(responses) == published, (
        f"{method} {path} publishes {sorted(responses)}, expected the error set plus the 200 success"
    )


def _assert_optional_non_empty_runs_as(schema: dict) -> None:
    # ``runs_as`` is optional in the body — the write rule requires it with access control on
    # and refuses it with it off — and non-empty where given.
    assert "runs_as" not in schema.get("required", [])
    (string_variant,) = [v for v in schema["properties"]["runs_as"]["anyOf"] if v.get("type") == "string"]
    assert string_variant["minLength"] == 1
    assert {"type": "null"} in schema["properties"]["runs_as"]["anyOf"]


def test_hook_registration_documents_the_optional_runs_as(spec: dict) -> None:
    _assert_optional_non_empty_runs_as(spec["components"]["schemas"]["HookRegister"])


def test_hook_registration_omits_the_server_derived_fingerprint(spec: dict) -> None:
    # ``runs_as_fingerprint`` is server-derived at bind, never a client field, so
    # the published request contract must not list it.
    reg = spec["paths"]["/api/hooks"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert reg["$ref"].endswith("/HookRegister")
    schema = spec["components"]["schemas"]["HookRegister"]
    assert "runs_as_fingerprint" not in schema.get("properties", {})
    assert "runs_as_fingerprint" not in schema.get("required", [])


@pytest.mark.parametrize("field", ["name", "topic", "target_name"])
def test_hook_registration_documents_every_identifier_as_non_empty(spec: dict, field: str) -> None:
    # An empty name, topic or target name is a record no door can reach; the trigger-link mint
    # refuses the empty topic too, so both writers of a topic agree.
    schema = spec["components"]["schemas"]["HookRegister"]
    assert field in schema["required"]
    assert schema["properties"][field]["minLength"] == 1


def test_trigger_link_mint_documents_the_optional_runs_as_and_the_door_requirement(spec: dict) -> None:
    # Same for a trigger link, plus the door's own authentication requirement, which
    # defaults to token-only (the QR-on-a-wall case).
    schema = spec["components"]["schemas"]["TriggerLinkCreate"]
    _assert_optional_non_empty_runs_as(schema)
    assert "require_api_key" not in schema["required"]
    assert schema["properties"]["require_api_key"]["default"] is False


@pytest.mark.parametrize("path", ["/api/hooks", "/api/hooks/trigger-links"])
def test_the_runs_as_bind_doors_document_their_refusals(spec: dict, api_routes: list[RouteMetadata], path: str) -> None:
    # The bind gate answers 403 (not owned, or absent — identical, so the door is no
    # existence oracle) and 404 (unknown key, for an admin); both doors document both.
    (meta,) = [m for m in api_routes if m.path == path and "POST" in m.methods]
    assert {403, 404} <= set(meta.error_statuses)
    responses = spec["paths"][path]["post"]["responses"]
    for status in ("403", "404"):
        assert status in responses, f"POST {path} is missing the {status} response"


def test_conversation_message_door_documents_both_success_codes(spec: dict) -> None:
    # 202 when the answer is delivered out of band, 200 when a bounded wait carries it
    # inline; both documented as the ``{"data": ...}`` envelope.
    responses = spec["paths"]["/api/conversations/{route_name}/messages"]["post"]["responses"]
    assert "202" in responses
    assert "200" in responses
    for status in ("200", "202"):
        assert responses[status]["content"]["application/json"]["schema"]["required"] == ["data"]


def test_declared_additional_success_set_matches_ground_truth(api_routes: list[RouteMetadata]) -> None:
    # Ground-truth set: the conversation send and event doors declare a second success code.
    declared = {
        (method, meta.path): meta.additional_success_statuses
        for meta in api_routes
        if meta.additional_success_statuses
        for method in meta.methods
    }
    assert declared == {
        ("POST", "/api/conversations/{route_name}/events"): (200,),
        ("POST", "/api/conversations/{route_name}/messages"): (200,),
    }


def test_conversation_message_body_requires_speaker_and_text(spec: dict) -> None:
    # Speaker and text are both required and non-empty, so an unroutable message is
    # refused at the request edge rather than stored.
    schema = spec["components"]["schemas"]["ConversationMessage"]
    assert set(schema["required"]) == {"external_user_id", "text"}
    for field in ("external_user_id", "text"):
        assert schema["properties"][field]["minLength"] == 1


def test_conversation_message_body_documents_the_optional_wait_seconds(spec: dict) -> None:
    # ``wait_seconds`` is a body field on the write door, so a client reading the spec can
    # discover the sync-wait option: optional (absent from ``required``) and non-negative.
    schema = spec["components"]["schemas"]["ConversationMessage"]
    assert "wait_seconds" not in schema["required"]
    prop = schema["properties"]["wait_seconds"]
    (int_variant,) = [v for v in prop["anyOf"] if v.get("type") == "integer"]
    assert int_variant["minimum"] == 0
    assert {"type": "null"} in prop["anyOf"]

    body = spec["paths"]["/api/conversations/{route_name}/messages"]["post"]["requestBody"]
    assert body["content"]["application/json"]["schema"]["$ref"].endswith("/ConversationMessage")


@pytest.mark.parametrize("variant", ["ApiConversationRouteCreate", "ChannelConversationRouteCreate"])
def test_conversation_route_create_requires_the_target_and_documents_the_optional_runs_as(
    spec: dict, variant: str
) -> None:
    # Target kind/name are required: a route naming no target cannot be stored.
    schema = spec["components"]["schemas"][variant]
    assert {"route_name", "door", "target_kind", "target_name"} <= set(schema["required"])
    assert schema["properties"]["target_name"]["minLength"] == 1
    _assert_optional_non_empty_runs_as(schema)


@pytest.mark.parametrize("variant", ["ApiConversationRouteCreate", "ChannelConversationRouteCreate"])
def test_conversation_route_create_omits_the_server_minted_fields(spec: dict, variant: str) -> None:
    # ``callback_secret`` and ``runs_as_fingerprint`` are both server-derived, so
    # the create request contract lists neither.
    schema = spec["components"]["schemas"][variant]
    for field in ("callback_secret", "runs_as_fingerprint"):
        assert field not in schema.get("properties", {})
        assert field not in schema.get("required", [])


def test_the_failed_listing_documents_no_refusal_verdict(spec: dict, api_routes: list[RouteMetadata]) -> None:
    # The failed-delivery listing lists the failed records of the routes the caller reads and
    # refuses no caller: a route out of reach leaves the listing, so no 403, 404 or 409 is its.
    path = "/api/conversations/messages/failed"
    (meta,) = [m for m in api_routes if m.path == path and "GET" in m.methods]
    assert not {403, 404, 409} & set(meta.error_statuses)
    assert not {"403", "404", "409"} & set(spec["paths"][path]["get"]["responses"])


@pytest.mark.parametrize(
    "path",
    [
        "/api/conversations/{route_name}/threads",
        "/api/conversations/{route_name}/messages/search",
        "/api/conversations/{route_name}/transcript",
        "/api/conversations/{route_name}/messages/{message_id}",
    ],
)
def test_route_reader_doors_document_the_one_checks_refusals(
    spec: dict, api_routes: list[RouteMetadata], path: str
) -> None:
    # The route's readers read these doors through the one check, as the route's own read: a
    # route out of reach is its 404, a disabled one a sharee reads its 409, and no 403 verdict.
    (meta,) = [m for m in api_routes if m.path == path and "GET" in m.methods]
    assert {404, 409} <= set(meta.error_statuses)
    assert 403 not in meta.error_statuses
    responses = spec["paths"][path]["get"]["responses"]
    assert {"404", "409"} <= set(responses)
    assert "403" not in responses


def _assert_door_variants(spec: dict, api: str, channel: str) -> None:
    """The api variant's ``door`` is the one api conversation door; the channel variant's any ``channel:<name>``."""
    schemas = spec["components"]["schemas"]
    for name in (api, channel):
        assert "door" in schemas[name]["required"]
    assert schemas[api]["properties"]["door"]["const"] == "api:conversations-messages"
    assert schemas[channel]["properties"]["door"]["pattern"] == "^channel:[^:]*[^:\\s][^:]*$"


def test_conversation_route_create_body_is_the_door_kind_union(spec: dict) -> None:
    body = spec["paths"]["/api/conversations/{route_name}"]["post"]["requestBody"]["content"]["application/json"]
    assert body["schema"] == {"$ref": "#/components/schemas/ConversationRouteCreateBody"}
    component = spec["components"]["schemas"]["ConversationRouteCreateBody"]
    assert component["oneOf"] == [
        {"$ref": "#/components/schemas/ApiConversationRouteCreate"},
        {"$ref": "#/components/schemas/ChannelConversationRouteCreate"},
    ]
    _assert_door_variants(spec, "ApiConversationRouteCreate", "ChannelConversationRouteCreate")


def test_conversation_route_reads_serve_the_door_kind_view(spec: dict) -> None:
    one = spec["paths"]["/api/conversations/{route_name}"]["get"]["responses"]["200"]["content"]["application/json"]
    data = one["schema"]["properties"]["data"]
    assert data == {"$ref": "#/components/schemas/ConversationRouteViewBody"}
    view = spec["components"]["schemas"]["ConversationRouteViewBody"]
    assert view["oneOf"] == [
        {"$ref": "#/components/schemas/ApiConversationRouteView"},
        {"$ref": "#/components/schemas/ChannelConversationRouteView"},
    ]
    _assert_door_variants(spec, "ApiConversationRouteView", "ChannelConversationRouteView")


_COMPLETED = {"data": {"kind": "success", "connection_id": "c1", "return_url": "/connectors"}}
_CANCELLED = {"data": {"kind": "cancelled", "message": "Sign-in cancelled."}}
_FAILED = {"data": {"kind": "failed", "reason": "this sign-in is no longer valid: start again"}}
_NOT_CONFIGURED = {"data": {"kind": "not_configured"}}


@pytest.mark.parametrize(
    ("status", "answered", "elsewhere"),
    [
        ("200", [_COMPLETED, _CANCELLED], [_FAILED, _NOT_CONFIGURED]),
        ("400", [_FAILED, _NOT_CONFIGURED], [_COMPLETED, _CANCELLED, {"error": "state is required"}]),
    ],
)
def test_the_sign_in_completion_documents_the_body_each_status_answers(
    spec: dict, status: str, answered: list[dict], elsewhere: list[dict]
) -> None:
    response = spec["paths"]["/api/connections/oauth/complete"]["post"]["responses"][status]
    schema = {**response["content"]["application/json"]["schema"], "components": spec["components"]}
    validator = Draft202012Validator(schema)
    for body in answered:
        validator.validate(body)
    for body in elsewhere:
        with pytest.raises(ValidationError):
            validator.validate(body)


def test_the_route_catalog_declares_the_500_of_a_process_that_serves_no_routes(spec: dict) -> None:
    assert "500" in spec["paths"]["/api/auth/routes"]["get"]["responses"]
