"""Access control reasons on the SAME form the router matches for a raw-path record door.

A state record ``{key}`` legitimately carries ``/`` (a thread key is
``bridge:{route}:{quote(principal)}/{id}``), sent as one percent-encoded segment. The
record doors are raw-path-matched, so the resolver keeps the encoded slash to ONE segment
and resolves them to their protected resource — while an encoded slash on ANY OTHER route
is fenced off fail-closed (the router would decode it and serve a different path).

A request whose path holds an empty or dot segment is refused before any handler: the router
serves the path as sent, the folded form names another route.
"""

from __future__ import annotations

from collections.abc import Iterator
from importlib import import_module
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import Message

from tai42_skeleton.access_control.adapter import AuthAdapter
from tai42_skeleton.access_control.path_canon import MalformedPathError, request_canonical_path
from tai42_skeleton.access_control.role_gate import reset_route_index, resolve_route_meta
from tai42_skeleton.access_control.settings import AccessControlSettings

from .conftest import FakeAccessControlPg

_RECORD = "/api/states/s/records/agent/a-42/thread/bridge:web:acme.example.com%2F+1555%2Fu-42"


@pytest.fixture(autouse=True)
def _routes_imported() -> Iterator[None]:
    """Bind the app for the test and import the states router so the resolver's route index
    reflects the record doors (raw-path-matched) and the SPA catch-all."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app.build import build_app

    with tai42_app.bound(build_app()):
        import_module("tai42_skeleton.routers.login")
        import_module("tai42_skeleton.routers.manifest")
        import_module("tai42_skeleton.routers.sessions")

        import_module("tai42_skeleton.routers.states")
        import_module("tai42_skeleton.routers.storage")  # registers the doors the tests resolve

        reset_route_index()
        yield


def test_encoded_slash_key_resolves_to_the_record_route():
    meta = resolve_route_meta(_RECORD, "GET")
    assert meta is not None
    assert meta.name == "read_state_record"
    assert meta.raw_path_matched is True


def test_a_plain_key_resolves_to_the_same_record_route():
    meta = resolve_route_meta("/api/states/s/records/agent/a-42/thread/plainkey", "GET")
    assert meta is not None
    assert meta.name == "read_state_record"


@pytest.mark.parametrize(
    ("path", "method", "name"),
    [
        ("/api/mcp-config/entries/{}", "DELETE", "remove_mcp_entry"),
        ("/api/mcp-config/entries/{}/tool-filter", "PUT", "set_mcp_tool_filter"),
        ("/api/mcp-config/entries/{}/settings", "PUT", "set_mcp_server_settings"),
        ("/api/tools-config/entries/{}", "DELETE", "remove_tools_entry"),
        ("/api/agents-config/entries/{}", "DELETE", "remove_agents_entry"),
        ("/api/mcp-status/{}/reload", "POST", "reload_mcp"),
        ("/api/mcp-status/{}/advertised-tools", "GET", "list_mcp_advertised_tools"),
        ("/api/mcp-status/{}/deregister", "POST", "deregister_mcp"),
    ],
)
def test_a_slashed_title_resolves_to_its_entrys_door(path: str, method: str, name: str):
    meta = resolve_route_meta(path.format("io.github.acme%2Fsearch"), method)
    assert meta is not None
    assert meta.name == name


def test_double_encoded_slash_stays_distinct_and_still_resolves():
    # ``%252F`` is a thread key whose principal itself carried ``/`` (double-encoded). It
    # is DISTINCT from a single ``%2F`` and still a legitimate record key — it resolves to
    # the record door rather than being conflated with a single encoded slash.
    single = resolve_route_meta("/api/states/s/records/agent/a-42/thread/a%2Fb", "GET")
    double = resolve_route_meta("/api/states/s/records/agent/a-42/thread/a%252Fb", "GET")
    assert single is not None
    assert single.name == "read_state_record"
    assert double is not None
    assert double.name == "read_state_record"


def test_encoded_slash_on_a_non_raw_route_is_refused_fail_closed():
    # A state NAME with an encoded slash resolves to no raw-path-matched route: the router
    # would decode ``%2F`` to a real ``/`` and route a different path, so authz must not
    # reason on this form — it raises (a fail-closed deny), never returns a route.
    with pytest.raises(MalformedPathError):
        resolve_route_meta("/api/states/a%2Fb", "GET")


def test_encoded_slash_matching_the_spa_catch_all_is_refused():
    # The greedy public SPA catch-all would otherwise swallow an encoded-slash path and
    # read it as public; it is not raw-path-matched, so it is refused fail-closed.
    with pytest.raises(MalformedPathError):
        resolve_route_meta("/api%2Fsecret", "GET")


def test_a_traversal_in_a_stored_path_is_normalized_not_followed_to_the_door():
    # A ``..`` (plain or percent-encoded) of a stored or configured path is dot-resolved per
    # decoded segment BEFORE route matching: it pops the segment ahead of it and lands on a
    # different path, which is not the record route.
    for traversal in ("thread/..", "thread/%2E%2E"):
        meta = resolve_route_meta(f"/api/states/s/records/agent/a-42/{traversal}/plain", "GET")
        assert meta is None or meta.name != "read_state_record"
    # A ``..`` that climbs out of ``/api`` normalizes to ``/etc/passwd`` — a non-/api path
    # that lands on the public SPA shell, never re-entering the API/control-plane surface.
    climbed = resolve_route_meta("/api/../../../etc/passwd", "GET")
    assert climbed is not None
    assert climbed.name == "serve_spa"
    assert climbed.public is True


def test_a_key_whose_tail_is_a_subaction_resolves_to_the_record_door():
    # A key ending in ``writes`` addresses the record door, not the ``/writes`` sub-action.
    meta = resolve_route_meta("/api/states/s/records/agent/a-42/thread/conv%2Fwrites", "GET")
    assert meta is not None
    assert meta.name == "read_state_record"
    # …while the real ``/writes`` sub-action of the same slashed key resolves to its own door.
    writes = resolve_route_meta("/api/states/s/records/agent/a-42/thread/conv%2Fx/writes", "GET")
    assert writes is not None
    assert writes.name == "list_state_writes"


def test_the_address_of_a_whole_workspace_resolves_to_the_files_route():
    # The final ``.`` names the workspace itself: it is a segment of its own, plain or encoded.
    for sent in ("/api/sessions/s1/files/%2E", "/api/sessions/s1/files/."):
        canonical = request_canonical_path({"raw_path": sent.encode("ascii"), "path": "/api/sessions/s1/files/."})
        assert canonical == "/api/sessions/s1/files/."
        meta = resolve_route_meta(canonical, "GET")
        assert meta is not None
        assert meta.path == "/api/sessions/{session_id}/files/{path:path}"


_PUBLIC_PROBE = "/api/probe-page"


async def _answer(request: Request) -> Response:
    return PlainTextResponse("reached")


async def _unauthenticated_status(raw_target: str) -> int:
    """The status of a request with no credential, through the access-control stack and a real router."""
    app = Starlette(
        routes=[
            Route(path, _answer, methods=["GET"])
            for path in (
                "/api/login/methods",
                "/api/storage/entries/{resource_id:path}",
                _PUBLIC_PROBE,
                f"{_PUBLIC_PROBE}/{{rest:path}}",
            )
        ],
        middleware=AuthAdapter(AccessControlSettings()).get_middleware(),
    )
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": raw_target.replace("%2E", "."),
        "raw_path": raw_target.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [],
    }
    await app(scope, receive, send)
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


@pytest.mark.parametrize(
    ("raw_target", "status"),
    [
        ("/api/login/methods", 200),
        ("/api/probe-page", 200),
        ("/api/storage/entries/a", 401),
        ("/api/storage/entries/../../login/methods", 403),
        ("/api/storage/entries/%2E%2E/%2E%2E/login/methods", 403),
        ("/api/probe-page/x/..", 403),
        ("/api/probe-page//", 403),
        ("/api/probe-page/./", 403),
        ("/api/probe-page/.", 401),
        ("/api/probe-page/%2E", 401),
    ],
)
async def test_no_spelling_of_a_public_address_reaches_a_protected_handler_without_a_sign_in(
    ac_env: FakeAccessControlPg, raw_target: str, status: int
) -> None:
    ac_env.add_route(_PUBLIC_PROBE, AccessControlSettings().public_resource_id)
    ac_env.add_route("/api/probe-records", "things", pattern=rf"^{_PUBLIC_PROBE}/.+$")
    assert await _unauthenticated_status(raw_target) == status
