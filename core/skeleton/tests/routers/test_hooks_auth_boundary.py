"""The hooks router's auth boundary, pinned with access control ENABLED.

The ``/api/hooks`` management doors are AUTHED (list/register/unregister carry
and mutate hook config); the ``/universal_webhook/{topic}`` ingress and the
``/trigger/{token}`` route are PUBLIC BY DECLARATION (registered ``authed=False``),
so external systems reach them with no Studio credential and no route-table pin.
This asserts the split: a management call with no credential is rejected, while the
ingress and trigger routes are reachable unauthenticated straight from their
registration — a bound topic's verifier, not access control, is the ingress door's
only lock.
"""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.hooks import TopicVerifierBinding
from tai42_identity_redis.settings import redis_identity_settings
from tai42_kit.utils.data.string_util import hash_api_key

import tai42_skeleton.routers.hooks as router
from tai42_skeleton.access_control.adapter import AuthAdapter
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.hooks.runs.models import AcceptResult
from tai42_skeleton.hooks.trigger_links import TriggerLinkRecord

from .._deployment_settings import turn_default_database_on
from .._fakes.access_control_gate import set_access_control, set_execution_gate
from ..access_control.conftest import (
    FakeAccessControlPg,
    FakeRedis,
    install_access_control_stores,
)
from ._auth_boundary import AUTHED, boundary_client

# The credential the identity store admits in the credentialed client.
_VALID_KEY = "trigger-caller-key"

# tier 1: path -> template key. The management doors (hooks + trigger-links) map to one
# protected template. The public webhook ingress and trigger routes carry NO pattern and NO
# route row — they are public by their ``authed=False`` registration, which the verifier's
# declared-public tier grants above the route table.
_PATH_PATTERNS = {
    r"/api/hooks": "/hooks-api",
    r"/api/hooks/.+": "/hooks-api",
}
_STANCES = dict.fromkeys(_PATH_PATTERNS, AUTHED)


class _Manager:
    async def list_hooks(self) -> dict:
        return {}

    async def register(self, params) -> bool:
        return True

    async def unregister(self, name: str) -> bool:
        return False

    async def assert_topic_fires_a_hook(self, topic: str, *, door: str) -> None:
        return None

    async def on_event(self, topic: str, payload: dict, **kwargs) -> AcceptResult:
        return AcceptResult(status="accepted", run_ids=())

    async def get_topic_verifier(self, topic: str) -> TopicVerifierBinding | None:
        return None

    async def all_topic_verifiers(self) -> dict[str, TopicVerifierBinding]:
        return {}

    async def set_topic_verifier(self, topic: str, binding: dict) -> None:
        return None

    async def delete_topic_verifier(self, topic: str) -> bool:
        return False


def _wire_router(monkeypatch) -> None:
    """Point the router's collaborators at in-memory stand-ins: the hooks manager, the
    payload parser, and the trigger resolver (``api-key-token`` is the link minted
    ``require_api_key``, every other token is a plain one). The gate is on; the write
    rule and ownership are off."""
    set_access_control(monkeypatch, enable=True)
    turn_default_database_on(monkeypatch)
    manager = _Manager()
    monkeypatch.setattr(router, "get_hooks_manager", lambda: manager)

    async def _parse(request, include_query=True):
        return {"ok": True}

    monkeypatch.setattr(router, "parse_any_payload", _parse)

    async def _resolve(token):
        return TriggerLinkRecord(
            owner="k-fire",
            name="l1",
            created_at="2026-01-01T00:00:00+00:00",
            topic="events",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            require_api_key=token == "api-key-token",
            tool_kwargs=None,
        )

    monkeypatch.setattr(router, "resolve_trigger_token", _resolve)
    set_execution_gate(monkeypatch, enable=False)


def _routes() -> list[Route]:
    return [
        Route("/api/hooks", router.list_hooks, methods=["GET"]),
        Route("/api/hooks", router.register_hook, methods=["POST"]),
        Route("/api/hooks/verifiers", router.list_verifiers, methods=["GET"]),
        Route("/api/hooks/{name}", router.unregister_hook, methods=["DELETE"]),
        Route("/api/hooks/topics/{topic}/verifier", router.set_topic_verifier, methods=["PUT"]),
        Route("/api/hooks/topics/{topic}/verifier", router.delete_topic_verifier, methods=["DELETE"]),
        Route("/api/hooks/trigger-links", router.create_trigger_link, methods=["POST"]),
        Route("/api/hooks/trigger-links", router.list_trigger_links, methods=["GET"]),
        Route("/api/hooks/trigger-links/{name}", router.delete_trigger_link, methods=["DELETE"]),
        Route("/universal_webhook/{topic}", router.universal_webhook, methods=["POST", "GET"]),
        Route("/trigger/{token}", router.trigger_link, methods=["POST", "GET"]),
    ]


@pytest.fixture
def guarded_client(monkeypatch, bound_app):
    _wire_router(monkeypatch)
    return boundary_client(monkeypatch, _routes(), _STANCES)


@pytest.fixture
def credentialed_client(monkeypatch, bound_app):
    """The same doors behind the same real stack, plus a credential the identity store
    ADMITS — the only way to drive the POSITIVE leg of the ``require_api_key`` door.

    ``_authenticated_caller`` is ``request.user.is_authenticated``, which is decided by
    ``AccessControlAuthBackend`` and by the resource guard that runs after it. A stub
    request user cannot see either: carving ``/trigger`` into
    ``always_public_path_prefixes``, for instance, makes the backend return an
    unauthenticated user for every credential, and every ``require_api_key`` link then
    answers 403 forever while the negative-leg assertions all still pass."""
    _wire_router(monkeypatch)

    ac_settings = AccessControlSettings(path_patterns=_PATH_PATTERNS)
    # The identity record the redis provider resolves the presented key to, plus the
    # policy row and the route rows the enforcement reads.
    fake = FakeRedis(
        hashes={
            redis_identity_settings().record_key(hash_api_key(_VALID_KEY)): {
                "user_id": "u1",
                "description": "d",
                # Every api key belongs to a principal, so the record carries the owner claim.
                "owner_user_id": "owner1",
            }
        }
    )
    pg = FakeAccessControlPg()
    pg.add_route("/hooks-api", "hooks-api-protected")
    # A non-admin holding the management doors' own resource scope, so any refusal is
    # the route's action class rather than the scope layer.
    pg.add_policy("u1", scopes=["hooks", "hooks-api-protected"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    # The owner principal's ["*"] policy caps nothing (the key stays non-admin, scoped).
    pg.add_policy("owner1", scopes=["*"])

    install_access_control_stores(monkeypatch, pg, fake)

    app = Starlette(routes=_routes(), middleware=AuthAdapter(ac_settings).get_middleware())
    return TestClient(app)


def test_list_rejected_without_auth(guarded_client):
    assert guarded_client.get("/api/hooks").status_code in (401, 403)


def test_register_rejected_without_auth(guarded_client):
    resp = guarded_client.post(
        "/api/hooks", json={"name": "a", "topic": "t", "target_kind": "tool", "target_name": "notify"}
    )
    assert resp.status_code in (401, 403)


def test_unregister_rejected_without_auth(guarded_client):
    assert guarded_client.delete("/api/hooks/a").status_code in (401, 403)


def test_list_verifiers_rejected_without_auth(guarded_client):
    assert guarded_client.get("/api/hooks/verifiers").status_code in (401, 403)


def test_set_topic_verifier_rejected_without_auth(guarded_client):
    resp = guarded_client.put("/api/hooks/topics/events/verifier", json={"verifier": "shared_secret", "config": {}})
    assert resp.status_code in (401, 403)


def test_delete_topic_verifier_rejected_without_auth(guarded_client):
    assert guarded_client.delete("/api/hooks/topics/events/verifier").status_code in (401, 403)


def test_webhook_ingress_reachable_unauthenticated(guarded_client):
    # The public ingress is reached (handler runs) with no credential.
    resp = guarded_client.get("/universal_webhook/events")
    assert resp.status_code == 200
    assert resp.json() == {"status": "accepted", "topic": "events"}


#: The header each locked topic's secret rides in.
_LOCKED_TOPICS = {"locked": "X-Secret", "locked-by-authorization": "Authorization"}


class _LockedManager(_Manager):
    """A manager that binds the ``shared_secret`` verifier to each of ``_LOCKED_TOPICS`` (every
    other topic is unbound); its accept (inherited) treats every delivery id as fresh."""

    async def get_topic_verifier(self, topic: str) -> TopicVerifierBinding | None:
        header = _LOCKED_TOPICS.get(topic)
        if header is None:
            return None
        return TopicVerifierBinding(
            verifier="shared_secret",
            config={"header": header, "secret_env": "E2E_HOOK_SECRET", "id_header": "X-Id"},
        )


@pytest.fixture
def locked_webhook_client(monkeypatch, process_app_bound):
    """The webhook ingress behind the real auth stack with a verifier-BOUND topic. Admission
    is by declaration (no route row); the bound topic's real ``shared_secret`` verifier is the
    door's only lock, reachable through ``tai42_app.webhook_verifiers``."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.webhooks.builtin.shared_secret import SharedSecretVerifier
    from tai42_skeleton.webhooks.registry import WebhookVerifierRegistry

    _wire_router(monkeypatch)
    monkeypatch.setattr(router, "get_hooks_manager", lambda: _LockedManager())
    monkeypatch.setenv("E2E_HOOK_SECRET", "s3cret")

    registry = WebhookVerifierRegistry()
    registry.register("shared_secret", SharedSecretVerifier())

    class _WebhookApp:
        webhook_verifiers = registry

    with tai42_app.bound(_WebhookApp()):
        yield boundary_client(monkeypatch, _routes(), _STANCES)


def test_unsigned_post_is_refused_by_the_topic_verifier_not_access_control(locked_webhook_client):
    # The named proof: an UNSIGNED POST to a verifier-bound topic is admitted by declaration
    # (no 403 "Forbidden: Route not configured" from access control) and then REFUSED by the
    # topic's shared_secret verifier — 401 with the constant no-oracle message.
    unsigned = locked_webhook_client.post("/universal_webhook/locked", json={"any": "payload"})
    assert unsigned.status_code == 401
    assert unsigned.json() == {"error": "webhook verification failed"}
    # A correctly-headed POST passes the verifier and is accepted.
    good = locked_webhook_client.post(
        "/universal_webhook/locked", headers={"X-Secret": "s3cret", "X-Id": "abc"}, json={"any": "payload"}
    )
    assert good.status_code == 200
    assert good.json() == {"status": "accepted", "topic": "locked"}
    # An UNBOUND topic has no verifier, so the declared-public route accepts straight away.
    unbound = locked_webhook_client.post("/universal_webhook/other", json={"any": "payload"})
    assert unbound.status_code == 200
    assert unbound.json() == {"status": "accepted", "topic": "other"}


def test_a_topic_locked_by_the_authorization_header_is_opened_by_its_secret_alone(locked_webhook_client):
    # The secret in ``Authorization`` is the verifier's to judge, never read as a platform credential.
    def deliver(authorization: str):
        return locked_webhook_client.post(
            "/universal_webhook/locked-by-authorization",
            headers={"Authorization": authorization, "X-Id": "abc"},
            json={"any": "payload"},
        )

    accepted = deliver("s3cret")
    assert accepted.status_code == 200
    assert accepted.json() == {"status": "accepted", "topic": "locked-by-authorization"}
    refused = deliver("Bearer garbage")
    assert refused.status_code == 401
    assert refused.json() == {"error": "webhook verification failed"}


def test_create_trigger_link_rejected_without_auth(guarded_client):
    resp = guarded_client.post("/api/hooks/trigger-links", json={"topic": "t", "ttl_seconds": None})
    assert resp.status_code in (401, 403)


def test_list_trigger_links_rejected_without_auth(guarded_client):
    assert guarded_client.get("/api/hooks/trigger-links").status_code in (401, 403)


def test_delete_trigger_link_rejected_without_auth(guarded_client):
    assert guarded_client.delete("/api/hooks/trigger-links/some-name").status_code in (401, 403)


def test_trigger_route_reachable_unauthenticated(guarded_client):
    # The public trigger-link route is reached (handler runs) with no credential —
    # public by its ``authed=False`` registration, exactly like the webhook ingress route.
    resp = guarded_client.get("/trigger/some-token")
    assert resp.status_code == 200
    assert resp.json() == {"status": "accepted"}


def test_trigger_route_post_reachable_unauthenticated(guarded_client):
    # The trigger route serves POST as well as GET, and POST is public by the same
    # declaration — a curl POST reaches the handler with no credential.
    resp = guarded_client.post("/trigger/some-token", json={"any": "payload"})
    assert resp.status_code == 200
    assert resp.json() == {"status": "accepted"}


def test_api_key_trigger_door_403s_without_a_credential(guarded_client):
    # A link minted ``require_api_key`` demands an authenticated principal on top of the
    # token; the 403 is reachable only by a token holder, and nothing is dispatched.
    resp = guarded_client.get("/trigger/api-key-token")
    assert resp.status_code == 403
    assert resp.json()["error"] == router._API_KEY_REQUIRED


def test_api_key_trigger_door_runs_with_an_admitted_credential(credentialed_client):
    # Positive leg through the REAL auth stack: the link that 403s a bare token holder
    # dispatches for a caller the identity store admits.
    resp = credentialed_client.get("/trigger/api-key-token", headers={"X-Api-Key": _VALID_KEY})
    assert resp.status_code == 200
    assert resp.json() == {"status": "accepted"}


def test_unregister_hook_reachable_by_an_authenticated_non_admin(credentialed_client):
    # Control leg: an ordinary hooks WRITE door is reachable by this principal, so the
    # verifier refusals below are the fence, not the credential. The 404 is the
    # operation's own answer — the door ran.
    assert credentialed_client.delete("/api/hooks/some-hook", headers={"X-Api-Key": _VALID_KEY}).status_code == 404


def test_set_topic_verifier_refused_for_an_authenticated_non_admin(credentialed_client):
    # A verifier binding is the topic's only ingress lock and binding REPLACES it, so
    # the door is admin-only even for a principal that may register hooks.
    resp = credentialed_client.put(
        "/api/hooks/topics/events/verifier",
        json={"verifier": "shared_secret", "config": {}},
        headers={"X-Api-Key": _VALID_KEY},
    )
    assert resp.status_code == 403


def test_delete_topic_verifier_refused_for_an_authenticated_non_admin(credentialed_client):
    # Unbinding reopens the topic's webhook to anyone, and its hooks then fire under
    # keys this caller could never pass the bind gate to delegate.
    resp = credentialed_client.delete("/api/hooks/topics/events/verifier", headers={"X-Api-Key": _VALID_KEY})
    assert resp.status_code == 403


def test_topic_verifier_routes_are_fenced_at_every_grant_level():
    from tai42_skeleton.access_control.role_gate import (
        DenialCause,
        grant_map_admits,
        reset_route_index,
        resolve_route_meta,
    )

    reset_route_index()
    for method in ("PUT", "DELETE"):
        meta = resolve_route_meta("/api/hooks/topics/events/verifier", method)
        assert meta is not None, f"{method} /api/hooks/topics/events/verifier did not resolve"
        assert meta.action == "fenced"
        # No per-tag level opens a fence — ``hooks: write`` included.
        for level in ("none", "read", "write"):
            allowed, cause = grant_map_admits(meta, method, {"hooks": level})
            assert allowed is False
            assert cause is DenialCause.HARD_FENCE


def test_trigger_door_validates_a_presented_credential(guarded_client):
    # The trigger route is public but no pre-auth surface: a link may require a key, so the auth
    # layer validates any PRESENTED credential and 401s a garbage one.
    resp = guarded_client.get("/trigger/some-token", headers={"Authorization": "Bearer garbage"})
    assert resp.status_code in (401, 403)


# -- per-tag grant matrix through the real role gate -------------------------

_TRIGGER_ROUTES = [
    ("/api/hooks/trigger-links", "POST"),
    ("/api/hooks/trigger-links", "GET"),
    ("/api/hooks/trigger-links/some-name", "DELETE"),
]


def test_trigger_routes_grant_matrix():
    from tai42_skeleton.access_control.role_gate import grant_map_admits, reset_route_index, resolve_route_meta

    reset_route_index()
    for path, method in _TRIGGER_ROUTES:
        meta = resolve_route_meta(path, method)
        assert meta is not None, f"{method} {path} did not resolve"
        assert "hooks" in meta.tags
        # Grantable read/write — never the admin-only fence, so admin (all grants)
        # admits it and editors reach it via the hooks tag.
        assert meta.action in ("read", "write")

        write_ok, _ = grant_map_admits(meta, method, {"hooks": "write"})
        read_ok, _ = grant_map_admits(meta, method, {"hooks": "read"})
        none_ok, _ = grant_map_admits(meta, method, {"hooks": "none"})

        assert write_ok is True  # hooks:write reaches all three
        assert none_ok is False  # hooks:none is denied everywhere
        if method == "GET":
            assert read_ok is True  # hooks:read lists
        else:
            assert read_ok is False  # hooks:read cannot mint/revoke
