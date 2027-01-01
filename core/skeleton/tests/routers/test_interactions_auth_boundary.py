"""The interactions auth boundary, pinned with access control ENABLED.

A small ASGI app mounts the interactions routes behind the real three-middleware
stack (Authentication -> AuthContext -> ResourceGuard). The two callback routes and
the served-media route are public through the verifier's declared-public tier: they
are registered ``authed=False`` and the tier publics them straight from that
declaration, with NO per-deployment route row or path pattern (the pattern table is
empty). The pin needs no authenticated identity: it asserts those routes reach the
handlers with NO credentials, and that the ``authed=True`` ``/stream`` and
``/answer`` stay gated (rejected without auth).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest
from starlette.routing import Route
from tai42_kit.clients.testing import client_ctx_yielding
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.access_control import verifier as verifier_module
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.route_registry.metadata import CORE_OWNER
from tai42_skeleton.app.route_registry.registry import RouteRegistry
from tai42_skeleton.app.route_registry.route_action import RouteAction
from tai42_skeleton.interactions import callback_claim, served_media
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.routers import interactions as router
from tai42_skeleton.webhooks.builtin.shared_secret import SharedSecretVerifier
from tai42_skeleton.webhooks.verify import VERIFY_FAILED

from .._deployment_settings import set_public_base_url
from .._fakes.interactions_redis import FakeRedis as InteractionsFake
from .._fakes.webhook_verifier import RecordingVerifier
from .._interaction_doors import wire_door_client, wire_door_settings
from .._interactions_store import configure_interactions_store
from ._auth_boundary import boundary_client


def _record(
    registry: RouteRegistry, path: str, methods: list[str], *, public: bool, action: RouteAction | None = None
) -> None:
    registry.record(
        path=path,
        methods=methods,
        name=None,
        handler=router.callback,
        summary="s",
        tags=["t"],
        authed=not public,
        action=action,
        request_model=None,
        response_model=None,
        no_body_reason="test fixture: response body not under test",
        owner=CORE_OWNER,
        public=public,
        door=TEST_ROUTES_DOOR.name,
    )


def _interactions_registry() -> RouteRegistry:
    """The interactions routes as production registers them: the callback and served-media
    routes ``authed=False`` (declared public), the studio surfaces ``authed=True`` (gated).
    The authed ``answer`` is recorded BEFORE the public ``callback`` so the equal-specificity
    same-owner overlap on ``/api/interactions/callback/answer`` resolves to the authed route."""
    registry = RouteRegistry()
    _record(registry, "/api/interactions/stream", ["GET"], public=False, action="read")
    _record(registry, "/api/interactions/pending", ["GET"], public=False, action="read")
    _record(registry, "/api/interactions/{interaction_id}/answer", ["POST"], public=False, action="write")
    _record(registry, "/api/interactions/media/{media_id}", ["GET"], public=True)
    _record(registry, "/api/interactions/callback/{ticket}", ["GET", "POST"], public=True)
    return registry


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    # The callback door answers its uniform 404 when the interactions store is OFF
    # this boundary test exercises the ON door (a fake store stands in), so
    # configure it so the handler is reached.
    configure_interactions_store(monkeypatch)


_ROUTES = [
    Route("/api/interactions/stream", router.stream, methods=["GET"]),
    Route("/api/interactions/pending", router.list_pending_interactions, methods=["GET"]),
    Route("/api/interactions/media/{media_id}", router.media, methods=["GET"]),
    Route("/api/interactions/{interaction_id}/answer", router.answer, methods=["POST"]),
    Route("/api/interactions/callback/{ticket}", router.callback, methods=["GET", "POST"]),
]


@dataclass
class _InteractionsSeam:
    """The fake store and the settings the interactions handlers read, for a test that seeds a bound question."""

    fake: InteractionsFake
    settings: InteractionsSettings


@pytest.fixture
def interactions_seam(monkeypatch) -> _InteractionsSeam:
    # The callback handlers must not reach real Redis — a resolve of an unknown
    # ticket returning 404 is the "handler was reached" signal.
    interactions_fake = InteractionsFake()
    set_public_base_url(monkeypatch, "https://cb.example")
    isettings = InteractionsSettings()

    interactions_ctx = client_ctx_yielding(interactions_fake)

    wire_door_client(monkeypatch, interactions_ctx)
    wire_door_settings(monkeypatch, isettings)
    monkeypatch.setattr(callback_claim, "client_ctx", interactions_ctx)
    monkeypatch.setattr(callback_claim, "interactions_settings", lambda: isettings)
    monkeypatch.setattr(served_media, "client_ctx", interactions_ctx)
    monkeypatch.setattr(served_media, "interactions_settings", lambda: isettings)
    return _InteractionsSeam(fake=interactions_fake, settings=isettings)


@pytest.fixture
def guarded_client(monkeypatch, interactions_seam):
    """The interactions routes behind the real auth stack, access control on."""
    # An EMPTY pattern table: the public grant provably flows from the authed=False
    # DECLARATION (the declared-public tier), not a pattern row.
    assert AccessControlSettings(path_patterns={}).compiled_patterns == []

    # The declared-public tier reads the route registry; seed it with the interactions
    # routes so the public grant flows from their registration. The authed routes resolve
    # to nothing (gated) against an empty policy store.
    monkeypatch.setattr(verifier_module, "route_registry", _interactions_registry())
    return boundary_client(monkeypatch, _ROUTES, {})


def test_callback_post_reachable_unauthenticated(guarded_client):
    resp = guarded_client.post("/api/interactions/callback/UNKNOWN", content=b"{}")
    # 404 from the handler (unknown ticket) proves the request reached it.
    assert resp.status_code == 404
    assert resp.json() == {"error": "not found"}


def test_callback_get_reachable_unauthenticated(guarded_client):
    resp = guarded_client.get("/api/interactions/callback/UNKNOWN")
    assert resp.status_code == 404


def test_media_reachable_unauthenticated(guarded_client):
    # A well-formed but absent media id reaches the handler and returns its uniform 404,
    # proving the served-media route is public through the real middleware stack.
    resp = guarded_client.get("/api/interactions/media/" + "a" * 43)
    assert resp.status_code == 404
    assert resp.json() == {"error": "not found"}


def test_stream_rejected_without_auth(guarded_client):
    resp = guarded_client.get("/api/interactions/stream")
    assert resp.status_code in (401, 403)


def test_answer_rejected_without_auth(guarded_client):
    resp = guarded_client.post("/api/interactions/i1/answer", json={"answer": "x"})
    assert resp.status_code in (401, 403)


def test_pending_rejected_without_auth(guarded_client):
    # The parked-interactions audit is an authed operator door, gated exactly like the
    # stream/answer surfaces — an unauthenticated request never reaches the handler.
    resp = guarded_client.get("/api/interactions/pending")
    assert resp.status_code in (401, 403)


async def _seed_bound_question(fake, settings, ticket: str, verifier: dict) -> str:
    from datetime import UTC, datetime, timedelta

    from tai42_contract.interactions import AnswerFormat, InteractionRequest

    store = InteractionStore(settings.key_prefix)
    now = datetime.now(UTC)
    request = InteractionRequest(
        interaction_id="i1",
        group_id="g1",
        question="Sign?",
        answer_format=AnswerFormat.EXTERNAL,
        format_payload={"url": "https://ext.example/resource", "verifier": verifier},
        reply_to=store.reply_key("i1"),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
    )
    await store.add(fake, request, idle_ttl=86400, ticket=ticket, ticket_ttl=60)
    return "i1"


def test_post_only_empty_body_query_answer_denied_unauthenticated(guarded_client, interactions_seam, verifier_registry):
    # The security fix holds through the real middleware stack with NO credentials:
    # a post_only verifier + empty body + ``?approved=true`` is denied (400), the
    # answer never injected — proving the public route still reaches the handler.
    verifier_registry.register("prov", RecordingVerifier(post_only=True))
    asyncio.run(
        _seed_bound_question(
            interactions_seam.fake,
            interactions_seam.settings,
            "TKT",
            {"verifier": "prov", "config": {}},
        )
    )
    resp = guarded_client.post("/api/interactions/callback/TKT?approved=true", content=b"")
    assert resp.status_code == 400
    assert resp.json()["error"] == router._POST_ONLY_EMPTY_BODY_DENY


@pytest.fixture
def locked_question_client(guarded_client, interactions_seam, verifier_registry, monkeypatch):
    """The callback door with the real ``shared_secret`` verifier; ``ask(header)`` opens ticket ``TKT`` locked by it."""
    monkeypatch.setenv("CALLBACK_SECRET", "s3cret")
    verifier_registry.register("shared_secret", SharedSecretVerifier())

    def ask(header: str) -> None:
        binding = {
            "verifier": "shared_secret",
            "config": {"header": header, "secret_env": "CALLBACK_SECRET", "id_header": "X-Id"},
        }
        asyncio.run(_seed_bound_question(interactions_seam.fake, interactions_seam.settings, "TKT", binding))

    return guarded_client, ask


def _status_of(fake, settings) -> str:
    state = asyncio.run(InteractionStore(settings.key_prefix).get_state(fake, "i1"))
    assert state is not None
    return state.status


@pytest.mark.parametrize("header", ["X-Secret", "Authorization"])
@pytest.mark.parametrize("wrong", [None, "guess", "Bearer guess"])
def test_a_locked_question_is_answered_with_its_secret_alone(
    locked_question_client, interactions_seam, header: str, wrong: str | None
):
    client, ask = locked_question_client
    ask(header)

    def answer(secret: str | None):
        headers = {"X-Id": "abc"} if secret is None else {"X-Id": "abc", header: secret}
        return client.post("/api/interactions/callback/TKT", headers=headers, json={"approved": True})

    refused = answer(wrong)
    assert refused.status_code == 401
    assert refused.json() == {"error": VERIFY_FAILED}
    assert _status_of(interactions_seam.fake, interactions_seam.settings) == "pending"

    accepted = answer("s3cret")
    assert accepted.status_code == 200
    assert accepted.json() == {"data": {"interaction_id": "i1", "status": "answered"}}
    assert _status_of(interactions_seam.fake, interactions_seam.settings) == "answered"


def test_a_locked_question_shows_no_page_whatever_credential_is_presented(locked_question_client):
    client, ask = locked_question_client
    ask("Authorization")
    for headers in ({}, {"Authorization": "s3cret"}, {"Authorization": "Bearer guess"}):
        assert client.get("/api/interactions/callback/TKT", headers=headers).status_code == 404
