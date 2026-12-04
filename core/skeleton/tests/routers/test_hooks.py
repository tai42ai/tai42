"""The /universal_webhook route: a parsed payload is accepted and handed to the
hooks manager on a background task; a payload that fails to parse is rejected
with a 400. Parsing and the manager are faked at their seams."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import cast

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.hooks import HOOK_KIND, HookParams, TopicVerifierBinding
from tai42_contract.ownership import RecordDisabledError
from tests.hooks.test_payload_parser import MULTIPART_WITH_FILE

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.hooks.managers.base_hooks_manager import TopicFiresNoHookError
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.runs.models import AcceptResult, DispatchKey, ReplayClaim
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.hooks.trigger_links import ListedTriggerLink, TriggerLinkRecord
from tai42_skeleton.operations import hooks as hooks_ops
from tai42_skeleton.operations import trigger_links as trigger_link_ops
from tai42_skeleton.routers import hooks

from .._fakes.access_control_gate import set_access_control
from .._fakes.recording_storage import MappedStorage


@pytest.fixture(autouse=True)
def access_control_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control OFF for every route oracle here: the bind gate short-circuits and
    a fire builds its identity from the bound key alone, so each test reads the route's
    own envelope, validation and dispatch behavior."""
    set_access_control(monkeypatch, enable=False)


class _FakeRequest:
    """A structural stand-in for the ingress route: it reads ``path_params``,
    ``url.query``, ``method``, ``headers``, streams a bounded body, and carries the
    ASGI ``scope`` the door builds its bounded-body request over."""

    def __init__(
        self,
        topic: str,
        *,
        query: str = "",
        method: str = "POST",
        body: bytes = b"",
        headers: dict | None = None,
        authenticated: bool | None = False,
    ) -> None:
        self.path_params = {"topic": topic}
        self.url = SimpleNamespace(query=query)
        self.method = method
        self.headers = headers or {}
        self._chunks = [body] if body else []
        self.scope = {
            "type": "http",
            "method": method,
            "path": "/",
            "query_string": query.encode(),
            "headers": [(key.lower().encode(), value.encode()) for key, value in self.headers.items()],
            "path_params": dict(self.path_params),
        }
        # ``None`` means no ``user`` attribute at all — the shape a request has on an
        # access-control-DISABLED deployment, where no auth middleware ran.
        if authenticated is not None:
            self.user = SimpleNamespace(is_authenticated=authenticated)

    async def stream(self):
        for chunk in self._chunks:
            yield chunk
        yield b""


class _FakeManager:
    def __init__(self, verifier_binding: dict | None = None) -> None:
        self.events: list[tuple[str, dict]] = []
        self._binding = verifier_binding
        # An in-memory seen-set so a replay claim is answered exactly as the real managers
        # do: the first accept of a (topic, key) keeps its runs, a repeat is already seen.
        self._seen: set[tuple[str, str]] = set()
        self.claims: list[tuple[str, str, int]] = []
        # The refusal ``assert_topic_fires_a_hook`` raises, or ``None`` for a topic that fires a hook.
        self.fire_refusal: Exception | None = None
        self.fire_checks: list[tuple[str, str]] = []

    async def assert_topic_fires_a_hook(self, topic: str, *, door: str) -> None:
        self.fire_checks.append((topic, door))
        if self.fire_refusal is not None:
            raise self.fire_refusal

    async def on_event(
        self,
        topic: str,
        payload: dict,
        *,
        tool_kwargs_override: dict | None = None,
        dispatch_key: DispatchKey | None = None,
        replay_claim: ReplayClaim | None = None,
        monitoring_disabled: bool = False,
    ) -> AcceptResult:
        if replay_claim is not None:
            self.claims.append((topic, replay_claim.key, replay_claim.ttl_seconds))
            pair = (topic, replay_claim.key)
            if pair in self._seen:
                return AcceptResult(status="already_seen", run_ids=())
            self._seen.add(pair)
        self.events.append((topic, payload))
        return AcceptResult(status="accepted", run_ids=("run-1",))

    async def get_topic_verifier(self, topic: str) -> TopicVerifierBinding | None:
        return None if self._binding is None else TopicVerifierBinding.model_validate(self._binding)


def _body(response: Response) -> dict:
    return json.loads(bytes(response.body))


async def test_accepts_parsed_payload_and_schedules_event(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager()

    async def fake_parse(request, include_query=True):
        return {"hello": "world"}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)

    # starlette's Request is a concrete class the handler only reads
    # ``path_params`` off; it can't be matched structurally, so cast the stand-in.
    response = await hooks.universal_webhook(cast(Request, _FakeRequest("events")))

    assert isinstance(response, JSONResponse)
    assert response.status_code == 200
    assert _body(response) == {"status": "accepted", "topic": "events"}

    # The runs are kept before the door answers.
    assert manager.events == [("events", {"hello": "world"})]


async def test_rejects_unparseable_payload_with_400(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_parse(request, include_query=True):
        raise ValueError("bad body")

    manager = _FakeManager()
    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)

    # See the note above: cast the structural stand-in to the concrete Request.
    response = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"{bad")))

    assert isinstance(response, JSONResponse)
    assert response.status_code == 400
    body = _body(response)
    assert body["status"] == "rejected"
    assert body["topic"] == "events"
    assert "bad body" in body["error"]
    # A parse rejection dispatches nothing — no background task, no event fired.
    assert manager.events == []


# -- Hook management routes (AUTHED) -----------------------------------------


class _MgmtManager:
    """A hooks manager stubbed at the methods the management routes drive."""

    def __init__(self, existing: dict[str, HookParams] | None = None, verifiers: dict[str, dict] | None = None) -> None:
        self._hooks: dict[str, HookParams] = existing or {}
        self._verifiers: dict[str, dict] = verifiers or {}
        self.registered: list[HookParams] = []
        self.unregistered: list[str] = []

    async def list_hooks(self) -> dict[str, HookParams]:
        return self._hooks

    async def list_hooks_by_topic(self, topic: str) -> dict[str, HookParams]:
        return {name: p for name, p in self._hooks.items() if p.topic == topic}

    async def register(self, params: HookParams) -> bool:
        self.registered.append(params)
        return True

    async def unregister(self, name: str) -> bool:
        self.unregistered.append(name)
        return name in self._hooks

    async def all_topic_verifiers(self) -> dict[str, TopicVerifierBinding]:
        return {topic: TopicVerifierBinding.model_validate(binding) for topic, binding in self._verifiers.items()}

    async def set_topic_verifier(self, topic: str, binding: dict) -> None:
        self._verifiers[topic] = binding

    async def delete_topic_verifier(self, topic: str) -> bool:
        return self._verifiers.pop(topic, None) is not None


class _GetReq:
    def __init__(self, topic: str | None = None) -> None:
        self.query_params: dict[str, str] = {} if topic is None else {"topic": topic}


class _JsonReq:
    def __init__(self, body: object) -> None:
        self._body = body

    async def json(self) -> object:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _DelReq:
    def __init__(self, name: str) -> None:
        self.path_params = {"name": name}


def _hooks_fixture() -> dict[str, HookParams]:
    return {
        "a": HookParams(
            owner="k-fire", name="a", topic="events", tool="notify", runs_as="k-fire", runs_as_fingerprint="fp-fire"
        ),
        "b": HookParams(
            owner="k-fire", name="b", topic="alerts", tool="page", runs_as="k-fire", runs_as_fingerprint="fp-fire"
        ),
    }


async def test_list_hooks_returns_all(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _MgmtManager(_hooks_fixture(), verifiers={"events": {"verifier": "shared_secret", "config": {}}})
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    response = await hooks.list_hooks(cast(Request, _GetReq()))
    body = _body(response)
    assert body["data"]["total"] == 2
    assert {item["name"] for item in body["data"]["items"]} == {"a", "b"}
    # The GET response carries the per-topic verifier bindings.
    assert body["data"]["topic_verifiers"] == {"events": {"verifier": "shared_secret", "config": {}}}


async def test_list_hooks_filters_by_topic(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _MgmtManager(_hooks_fixture())
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    response = await hooks.list_hooks(cast(Request, _GetReq(topic="alerts")))
    body = _body(response)
    assert body["data"]["total"] == 1
    assert body["data"]["items"][0]["name"] == "b"


async def test_register_hook_validates_and_registers(
    monkeypatch: pytest.MonkeyPatch, serve_tools: Callable[..., None]
) -> None:
    serve_tools("notify")
    manager = _MgmtManager()
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    payload = {"name": "c", "topic": "events", "tool": "notify", "runs_as": None}
    response = await hooks.register_hook(cast(Request, _JsonReq(payload)))
    assert response.status_code == 200
    assert _body(response)["data"] == {"registered": True, "name": "c"}
    assert len(manager.registered) == 1
    assert manager.registered[0].name == "c"


async def test_register_hook_rejects_non_object_body(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _MgmtManager()
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    response = await hooks.register_hook(cast(Request, _JsonReq([1, 2])))
    assert response.status_code == 400
    assert manager.registered == []


async def test_register_hook_rejects_invalid_params(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _MgmtManager()
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    # Missing the required ``tool`` field.
    response = await hooks.register_hook(cast(Request, _JsonReq({"name": "c", "topic": "events"})))
    assert response.status_code == 400
    assert "invalid hook params" in _body(response)["error"]
    assert manager.registered == []


@pytest.mark.parametrize("field", ["name", "topic"])
async def test_register_hook_rejects_bad_charset_naming_the_rule(field: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # A ``/`` in the topic would mint a hook the webhook URL can never route to; the
    # charset guard rejects it at the registration door with a 400 that names the rule.
    manager = _MgmtManager()
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    payload = {"name": "c", "topic": "events", "tool": "notify", "runs_as": None}
    payload[field] = "bad/segment"
    response = await hooks.register_hook(cast(Request, _JsonReq(payload)))
    assert response.status_code == 400
    error = _body(response)["error"]
    assert "invalid hook params" in error
    assert field in error
    assert "one lowercase URL path segment" in error
    assert manager.registered == []


async def test_register_hook_rejects_bad_json(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _MgmtManager()
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    response = await hooks.register_hook(cast(Request, _JsonReq(ValueError("bad"))))
    assert response.status_code == 400
    assert manager.registered == []


async def test_register_hook_maps_manager_jq_error_to_400(
    monkeypatch: pytest.MonkeyPatch, serve_tools: Callable[..., None]
) -> None:
    serve_tools("notify")

    class _RaisingManager(_MgmtManager):
        async def register(self, params: HookParams) -> bool:
            raise ValueError(f"hook {params.name!r}: condition is not valid jq")

    manager = _RaisingManager()
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    payload = {
        "name": "c",
        "topic": "events",
        "tool": "notify",
        "runs_as": None,
        "condition": {"content": "{{bad"},
    }
    response = await hooks.register_hook(cast(Request, _JsonReq(payload)))
    assert response.status_code == 400
    assert "not valid jq" in _body(response)["error"]


async def test_register_hook_refuses_a_condition_id_the_store_lacks(
    monkeypatch: pytest.MonkeyPatch, serve_tools: Callable[..., None]
) -> None:
    serve_tools("notify")
    monkeypatch.setattr(instance.app._storage_registry, "_provider", MappedStorage({}))
    manager = InMemoryHooksManager(HooksSettings())
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    payload = {
        "name": "c",
        "topic": "events",
        "tool": "notify",
        "runs_as": None,
        "condition": {"id": "jq/gate"},
    }
    response = await hooks.register_hook(cast(Request, _JsonReq(payload)))
    assert response.status_code == 400
    assert _body(response)["error"] == "invalid hook params: stored id 'jq/gate' at condition is not a stored template"
    assert await manager.list_hooks() == {}


async def test_unregister_hook_removes(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _MgmtManager(_hooks_fixture())
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    response = await hooks.unregister_hook(cast(Request, _DelReq("a")))
    assert response.status_code == 200
    assert _body(response)["data"] == {"removed": True, "name": "a"}
    assert manager.unregistered == ["a"]


async def test_unregister_hook_missing_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _MgmtManager(_hooks_fixture())
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    response = await hooks.unregister_hook(cast(Request, _DelReq("nope")))
    assert response.status_code == 404
    assert "is not yours or does not exist" in _body(response)["error"]


# -- Per-topic verifier bindings + ingress hardening -------------------------


class _PutReq:
    def __init__(self, topic: str, body: object) -> None:
        self.path_params = {"topic": topic}
        self._body = body

    async def json(self) -> object:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _TopicDelReq:
    def __init__(self, topic: str) -> None:
        self.path_params = {"topic": topic}


class _FakeVerifier:
    """A controllable verifier: records each ``verify`` call, optionally raises,
    and declares its ``post_only`` delivery constraint. Its replay defense defaults
    to a :class:`FreshnessWindow` (no seen-set); a test wanting the dedup path passes
    ``replay=`` a :class:`ReplayDefense` (or a callable ``(body, headers, config)``
    that returns one / raises)."""

    def __init__(
        self,
        *,
        post_only: bool = False,
        raise_exc: Exception | None = None,
        order: list | None = None,
        replay=None,
    ):
        from tai42_contract.webhooks import FreshnessWindow

        self.post_only = post_only
        self._raise = raise_exc
        self._order = order
        self._replay = replay if replay is not None else FreshnessWindow()
        self.calls: list = []

    async def verify(self, body, headers, config):
        if self._order is not None:
            self._order.append("verify")
        self.calls.append((body, dict(headers), config))
        if self._raise is not None:
            raise self._raise

    def replay_defense(self, body, headers, config):
        if self._order is not None:
            self._order.append("replay_defense")
        if callable(self._replay):
            return self._replay(body, headers, config)
        return self._replay


@pytest.fixture
def registry():
    """The process app's webhook-verifier registry, with ``tai42_app`` bound to that
    same app so the route resolves verifiers from it; cleared after the test."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app.instance import build_app

    app = build_app()
    tai42_app.bind(app)
    reg = app._webhook_verifier_registry
    # The registry lives on the process app singleton, and importing a builtin verifier
    # module (e.g. shared_secret) registers onto it as a side effect. Reset at BOTH ends so
    # the test sees exactly the verifiers it registers, independent of any prior import.
    reg.reset()
    try:
        yield reg
    finally:
        reg.reset()


async def test_put_binding_sets_and_get_reflects(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    registry.register("prov", _FakeVerifier())
    manager = _MgmtManager()
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)

    resp = await hooks.set_topic_verifier(cast(Request, _PutReq("events", {"verifier": "prov", "config": {"k": "v"}})))
    assert resp.status_code == 200
    assert _body(resp)["data"] == {"topic": "events", "verifier": "prov"}
    # GET now reflects it under topic_verifiers.
    listed = await hooks.list_hooks(cast(Request, _GetReq()))
    assert _body(listed)["data"]["topic_verifiers"] == {"events": {"verifier": "prov", "config": {"k": "v"}}}


async def test_put_binding_replaces(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    registry.register("prov", _FakeVerifier())
    manager = _MgmtManager(verifiers={"events": {"verifier": "prov", "config": {"old": 1}}})
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    await hooks.set_topic_verifier(cast(Request, _PutReq("events", {"verifier": "prov", "config": {"new": 2}})))
    assert manager._verifiers["events"] == {"verifier": "prov", "config": {"new": 2}}


async def test_put_binding_unknown_verifier_rejected_at_bind_time(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    manager = _MgmtManager()
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    resp = await hooks.set_topic_verifier(cast(Request, _PutReq("events", {"verifier": "nope", "config": {}})))
    assert resp.status_code == 400
    assert "unknown webhook verifier" in _body(resp)["error"]
    assert manager._verifiers == {}


async def test_put_binding_malformed_body_400(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    manager = _MgmtManager()
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    for bad in ([1, 2], {"config": {}}, {"verifier": "prov", "config": "x"}, ValueError("bad json")):
        resp = await hooks.set_topic_verifier(cast(Request, _PutReq("events", bad)))
        assert resp.status_code == 400
    assert manager._verifiers == {}


async def test_put_binding_empty_verifier_400_not_500(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    # An empty ``verifier`` name is a clean 400 (the contract model's ``min_length=1``,
    # surfaced by the router as a client error), never a 500 — nothing is stored.
    manager = _MgmtManager()
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    resp = await hooks.set_topic_verifier(cast(Request, _PutReq("events", {"verifier": "", "config": {}})))
    assert resp.status_code == 400
    assert _body(resp)["error"] == "invalid verifier binding: verifier: String should have at least 1 character"
    assert manager._verifiers == {}


async def test_delete_binding_removes_and_missing_404(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _MgmtManager(verifiers={"events": {"verifier": "prov", "config": {}}})
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    resp = await hooks.delete_topic_verifier(cast(Request, _TopicDelReq("events")))
    assert resp.status_code == 200
    assert _body(resp)["data"]["removed"] is True
    missing = await hooks.delete_topic_verifier(cast(Request, _TopicDelReq("events")))
    assert missing.status_code == 404


async def test_list_verifiers_returns_sorted_names(registry) -> None:
    # Two verifiers registered on the real registry — the catalog is their names,
    # sorted, and nothing else (no verifier objects, no config).
    registry.register("zebra", _FakeVerifier())
    registry.register("alpha", _FakeVerifier())
    resp = await hooks.list_verifiers(cast(Request, _GetReq()))
    assert resp.status_code == 200
    assert _body(resp)["data"] == ["alpha", "zebra"]


async def test_list_verifiers_empty_registry_returns_empty_list(registry) -> None:
    # No verifier lifecycle module loaded is a valid state — an empty list, not an error.
    resp = await hooks.list_verifiers(cast(Request, _GetReq()))
    assert resp.status_code == 200
    assert _body(resp)["data"] == []


async def test_unbound_topic_ingress_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager(verifier_binding=None)

    async def fake_parse(request, include_query=True):
        return {"hello": "world"}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b'{"hello":"world"}')))
    assert resp.status_code == 200
    assert _body(resp) == {"status": "accepted", "topic": "events"}
    # nosniff + no-store on the ingress response.
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Cache-Control"] == "no-store"


async def test_bound_topic_verifies_before_parse(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    order: list[str] = []
    registry.register("prov", _FakeVerifier(order=order))
    manager = _FakeManager(verifier_binding={"verifier": "prov", "config": {"c": 1}})

    async def fake_parse(request, include_query=True):
        order.append("parse")
        return {"hello": "world"}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b'{"hello":"world"}')))
    assert resp.status_code == 200
    # Verify ran, then replay defense, and both ran BEFORE the parse.
    assert order == ["verify", "replay_defense", "parse"]


async def test_bound_topic_verify_failure_401_nothing_dispatched(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    from tai42_contract.webhooks import WebhookVerificationError

    registry.register("prov", _FakeVerifier(raise_exc=WebhookVerificationError("bad sig")))
    manager = _FakeManager(verifier_binding={"verifier": "prov", "config": {}})
    parsed = {"called": False}

    async def fake_parse(request, include_query=True):
        parsed["called"] = True
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert resp.status_code == 401
    assert _body(resp)["error"] == "webhook verification failed"
    # Nothing parsed, nothing kept.
    assert manager.events == []
    assert parsed["called"] is False


async def test_bound_post_only_verifier_strips_query_from_payload(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    # A body-signature (post_only) verifier authenticates the raw body only, so the
    # dispatched payload must exclude the unauthenticated query string (else a
    # captured signed delivery replays with attacker-appended ?key=val params).
    registry.register("body-sig", _FakeVerifier(post_only=True))
    manager = _FakeManager(verifier_binding={"verifier": "body-sig", "config": {}})
    seen: dict = {}

    async def fake_parse(request, include_query=True):
        seen["include_query"] = include_query
        return {"hello": "world"}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b'{"hello":"world"}')))
    assert resp.status_code == 200
    assert seen["include_query"] is False


async def test_bound_header_verifier_keeps_query_in_payload(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    # A header verifier (not post_only) does not sign the body; a legitimate GET/POST
    # may carry payload in the query string, so the query is NOT stripped.
    registry.register("hdr", _FakeVerifier(post_only=False))
    manager = _FakeManager(verifier_binding={"verifier": "hdr", "config": {}})
    seen: dict = {}

    async def fake_parse(request, include_query=True):
        seen["include_query"] = include_query
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert resp.status_code == 200
    assert seen["include_query"] is True


async def test_bound_post_only_verifier_rejects_get(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    registry.register("body-sig", _FakeVerifier(post_only=True))
    manager = _FakeManager(verifier_binding={"verifier": "body-sig", "config": {}})
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", method="GET")))
    assert resp.status_code == 405


async def test_bound_missing_secret_fails_closed_500(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    registry.register("prov", _FakeVerifier(raise_exc=KeyError("SECRET_ENV")))
    manager = _FakeManager(verifier_binding={"verifier": "prov", "config": {"secret_env": "SECRET_ENV"}})
    parsed = {"called": False}

    async def fake_parse(request, include_query=True):
        parsed["called"] = True
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert resp.status_code == 500
    assert parsed["called"] is False


async def test_bound_unresolvable_verifier_fails_closed_500(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    # A topic bound to a verifier NAME that does not resolve (its module absent
    # from the manifest) must deny, not dispatch unverified — a loud 500, and nothing
    # parsed or dispatched.
    manager = _FakeManager(verifier_binding={"verifier": "ghost", "config": {}})
    parsed = {"called": False}

    async def fake_parse(request, include_query=True):
        parsed["called"] = True
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert resp.status_code == 500
    assert parsed["called"] is False


async def test_seen_set_claim_first_delivery_dispatches_replay_refused(
    monkeypatch: pytest.MonkeyPatch, registry
) -> None:
    # A verifier yielding a per-delivery SeenSetClaim: the FIRST delivery of an id is
    # claimed and dispatched; a SECOND with the SAME id is a replay — the idempotent
    # already_seen 200, dispatching nothing (no hook re-fires).
    from tai42_contract.webhooks import SeenSetClaim

    registry.register("prov", _FakeVerifier(replay=SeenSetClaim(key="d-1", ttl_seconds=300)))
    manager = _FakeManager(verifier_binding={"verifier": "prov", "config": {}})

    async def fake_parse(request, include_query=True):
        return {"hello": "world"}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)

    first = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert first.status_code == 200
    assert _body(first) == {"status": "accepted", "topic": "events"}

    second = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert second.status_code == 200
    assert _body(second) == {"status": "already_seen", "topic": "events"}
    # The replay keeps nothing: only the first delivery's runs were kept.
    assert manager.events == [("events", {"hello": "world"})]
    # Both accepts carried the same (topic, key) claim with the declared TTL.
    assert manager.claims == [("events", "d-1", 300), ("events", "d-1", 300)]


async def test_distinct_delivery_ids_are_not_dropped(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    # Two DISTINCT delivery ids (same body) both pass — a legitimate distinct event is
    # never conflated, which is why the key is a delivery id and not a body hash.
    from tai42_contract.webhooks import SeenSetClaim

    ids = iter(["a", "b"])

    def replay(body, headers, config):
        return SeenSetClaim(key=next(ids), ttl_seconds=300)

    registry.register("prov", _FakeVerifier(replay=replay))
    manager = _FakeManager(verifier_binding={"verifier": "prov", "config": {}})

    async def fake_parse(request, include_query=True):
        return {"same": "body"}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)

    for _ in range(2):
        resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"same")))
        assert _body(resp)["status"] == "accepted"

    assert manager.events == [("events", {"same": "body"}), ("events", {"same": "body"})]


async def test_seen_set_store_error_fails_closed_500(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    # The store is unreachable during the accept that takes the delivery's claim: nothing
    # is kept and no id is claimed, so the door answers a loud 500 and the sender's
    # redelivery is processed fresh.
    from tai42_contract.webhooks import SeenSetClaim

    registry.register("prov", _FakeVerifier(replay=SeenSetClaim(key="d-1", ttl_seconds=300)))

    class _BrokenManager(_FakeManager):
        async def on_event(self, topic, payload, **kwargs):
            raise RuntimeError("redis down")

    manager = _BrokenManager(verifier_binding={"verifier": "prov", "config": {}})

    async def fake_parse(request, include_query=True):
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert resp.status_code == 500
    assert _body(resp)["error"] == "webhook verification error"


async def test_a_real_store_keeps_the_runs_a_200_answers_and_no_claim_on_a_500(
    monkeypatch: pytest.MonkeyPatch, registry
) -> None:
    # Over the real in-memory store: a 200 means the delivery's runs are kept; a store fault
    # while keeping them answers a 500 and takes no claim, so the redelivery is kept afresh.
    from tai42_contract.webhooks import SeenSetClaim

    from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
    from tai42_skeleton.hooks.runs import runtime
    from tai42_skeleton.hooks.settings import HooksSettings

    registry.register("prov", _FakeVerifier(replay=SeenSetClaim(key="d-1", ttl_seconds=300)))
    manager = InMemoryHooksManager(HooksSettings())
    await manager.register(
        HookParams(owner="deployment", name="h", topic="events", tool="t", runs_as=None, runs_as_fingerprint=None)
    )
    await manager.set_topic_verifier("events", {"verifier": "prov", "config": {}})
    monkeypatch.setattr(runtime, "on_serving_loop", lambda: False)
    monkeypatch.setattr(runtime, "manager", lambda: manager)

    async def fake_parse(request, include_query=True):
        return {"n": 1}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)

    def _refuse(run_id, score):
        raise OSError("the run store refused the write")

    with monkeypatch.context() as broken:
        broken.setattr(manager, "_index_due", _refuse)
        failed = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert failed.status_code == 500
    assert manager.settings.webhook_seen_key("events", "d-1") not in manager._webhook_seen

    accepted = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert accepted.status_code == 200
    assert _body(accepted) == {"status": "accepted", "topic": "events"}
    kept = (await manager.list_hook_runs(None, 50, None)).items
    assert [(run.hook, run.payload, run.status) for run in kept] == [("h", {"n": 1}, "pending")]


async def test_unbound_topic_store_error_fails_loud_500(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # A store fault while keeping the runs of an unverified topic is a loud, logged 500:
    # the door never answers accepted for runs it did not keep.
    class _BrokenManager(_FakeManager):
        async def on_event(self, topic, payload, **kwargs):
            raise RuntimeError("redis down")

    manager = _BrokenManager()

    async def fake_parse(request, include_query=True):
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    with caplog.at_level(logging.ERROR):
        resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert resp.status_code == 500
    assert _body(resp)["error"] == "accept failed"
    assert any("webhook accept failed for topic events" in r.getMessage() for r in caplog.records)


async def test_replay_id_header_missing_fails_closed_401(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    # A verifier whose replay_defense raises WebhookVerificationError (a validly-signed
    # delivery carrying no replay-id header) is refused 401 — never dispatched undefended.
    from tai42_contract.webhooks import WebhookVerificationError

    def replay(body, headers, config):
        raise WebhookVerificationError("delivery id header missing")

    registry.register("prov", _FakeVerifier(replay=replay))
    manager = _FakeManager(verifier_binding={"verifier": "prov", "config": {}})
    parsed = {"called": False}

    async def fake_parse(request, include_query=True):
        parsed["called"] = True
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert resp.status_code == 401
    assert _body(resp)["error"] == "webhook verification failed"
    assert parsed["called"] is False


async def test_freshness_window_verifier_does_no_seen_set_claim(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    # A FreshnessWindow verifier defends replay in verify itself, so the accept carries
    # no seen-set claim and keeps the runs normally.
    registry.register("prov", _FakeVerifier())  # default replay == FreshnessWindow
    manager = _FakeManager(verifier_binding={"verifier": "prov", "config": {}})

    async def fake_parse(request, include_query=True):
        return {"hello": "world"}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert resp.status_code == 200
    assert _body(resp) == {"status": "accepted", "topic": "events"}
    assert manager.claims == []


async def test_unrecognized_replay_defense_fails_closed_500(monkeypatch: pytest.MonkeyPatch, registry) -> None:
    # A verifier returning a ReplayDefense that is NEITHER a SeenSetClaim nor a
    # FreshnessWindow is an unrecognized, undefended declaration: the ingress must
    # never dispatch it — a loud 500, nothing parsed or dispatched.
    from tai42_contract.webhooks import ReplayDefense

    class _CustomDefense(ReplayDefense):
        # The abstract base's __init__ raises; a concrete subclass overrides it so the
        # test can construct an unrecognized-but-typed defense.
        def __init__(self) -> None:
            pass

    registry.register("prov", _FakeVerifier(replay=_CustomDefense()))
    manager = _FakeManager(verifier_binding={"verifier": "prov", "config": {}})
    parsed = {"called": False}

    async def fake_parse(request, include_query=True):
        parsed["called"] = True
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert resp.status_code == 500
    assert parsed["called"] is False
    assert manager.claims == []


async def test_replay_defense_non_verification_error_fails_closed_500(
    monkeypatch: pytest.MonkeyPatch, registry
) -> None:
    # replay_defense raising a NON-WebhookVerificationError (a binding misconfiguration,
    # e.g. a shared_secret binding with no id_header -> ValueError) is a fail-closed 500,
    # distinct from the 401 a WebhookVerificationError gets — nothing parsed or dispatched.
    def replay(body, headers, config):
        raise ValueError("shared_secret verifier config requires a non-empty 'id_header'")

    registry.register("prov", _FakeVerifier(replay=replay))
    manager = _FakeManager(verifier_binding={"verifier": "prov", "config": {}})
    parsed = {"called": False}

    async def fake_parse(request, include_query=True):
        parsed["called"] = True
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"x")))
    assert resp.status_code == 500
    assert parsed["called"] is False
    assert manager.claims == []


async def test_over_cap_body_413(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager()
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    monkeypatch.setattr(hooks, "webhook_ingress_settings", lambda: SimpleNamespace(max_body_bytes=8))
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", body=b"0123456789")))
    assert resp.status_code == 413


async def test_over_cap_query_413(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager()
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    monkeypatch.setattr(hooks, "webhook_ingress_settings", lambda: SimpleNamespace(max_body_bytes=8))
    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events", query="a=0123456789")))
    assert resp.status_code == 413


# -- Trigger-link resolver (PUBLIC) ------------------------------------------


class _ResolverManager:
    """A hooks manager spied at ``on_event``, recording the override, the link's key and the door too."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict, dict | None]] = []
        self.dispatch_keys: list[DispatchKey | None] = []
        self.doors: list[str] = []
        self.fire_refusal: Exception | None = None
        self.fire_checks: list[tuple[str, str]] = []

    async def assert_topic_fires_a_hook(self, topic: str, *, door: str) -> None:
        self.fire_checks.append((topic, door))
        if self.fire_refusal is not None:
            raise self.fire_refusal

    async def on_event(
        self,
        topic: str,
        payload: dict,
        *,
        tool_kwargs_override: dict | None = None,
        dispatch_key: DispatchKey | None = None,
        replay_claim: ReplayClaim | None = None,
        monitoring_disabled: bool = False,
        door: str,
    ) -> AcceptResult:
        self.events.append((topic, payload, tool_kwargs_override))
        self.dispatch_keys.append(dispatch_key)
        self.doors.append(door)
        return AcceptResult(status="accepted", run_ids=("run-1",))


def _trig_req(token: str = "tok", **kw) -> _FakeRequest:
    req = _FakeRequest(token, **kw)
    req.path_params = {"token": token}
    return req


async def _parse_empty(request, include_query=True) -> dict:
    return {}


def _wire_resolver(monkeypatch, manager, *, topic="events", tool_kwargs=None, require_api_key=False, resolve_exc=None):
    from tai42_skeleton.hooks.trigger_links import TriggerLinkError

    async def _resolve(token):
        if resolve_exc is not None:
            raise resolve_exc
        return TriggerLinkRecord(
            owner="k-fire",
            name="l1",
            created_at="2026-01-01T00:00:00+00:00",
            topic=topic,
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            require_api_key=require_api_key,
            tool_kwargs=tool_kwargs,
        )

    monkeypatch.setattr(hooks, "resolve_trigger_token", _resolve)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    return TriggerLinkError


async def test_trigger_get_dispatches_payload_and_override(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, topic="events", tool_kwargs={"a": 1})

    async def fake_parse(request, include_query=True):
        return {"x": "1"}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET", query="x=1")))
    assert resp.status_code == 200
    body = _body(resp)
    assert body == {"status": "accepted"}  # NO topic echoed
    assert resp.headers["Cache-Control"] == "no-store"
    assert manager.events == [("events", {"x": "1"}, {"a": 1})]
    # The link's fire enters through the trigger-link door.
    assert manager.doors == [hooks.TRIGGER_LINK_DOOR.name]


async def test_trigger_none_override_for_paramless_link(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, topic="t", tool_kwargs=None)

    async def fake_parse(request, include_query=True):
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET")))
    assert resp.status_code == 200
    assert manager.events == [("t", {}, None)]


async def test_trigger_post_json_honored(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, topic="t")

    async def fake_parse(request, include_query=True):
        return {"from": "body"}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", body=b'{"from":"body"}')))
    assert resp.status_code == 200
    assert manager.events[0][1] == {"from": "body"}


async def test_trigger_miss_uniform_404_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.hooks.trigger_links import TriggerLinkError

    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, resolve_exc=TriggerLinkError(404, "unknown or expired trigger link"))

    async def fake_parse(request, include_query=True):
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET")))
    assert resp.status_code == 404
    assert _body(resp)["error"] == "unknown or expired trigger link"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["Cache-Control"] == "no-store"
    assert manager.events == []  # nothing dispatched


async def test_trigger_parse_error_400_without_topic(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, topic="secret-topic")

    async def fake_parse(request, include_query=True):
        raise ValueError("bad body")

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", body=b"{bad")))
    assert resp.status_code == 400
    body = _body(resp)
    assert body["status"] == "rejected"
    assert "topic" not in body  # the link hides its topic even on rejection
    assert "secret-topic" not in json.dumps(body)
    assert resp.headers["Cache-Control"] == "no-store"
    assert manager.events == []


async def test_trigger_oversize_query_and_body_413(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager)
    monkeypatch.setattr(hooks, "webhook_ingress_settings", lambda: SimpleNamespace(max_body_bytes=8))
    resp_q = await hooks.trigger_link(cast(Request, _trig_req("tok", query="a=0123456789")))
    assert resp_q.status_code == 413
    assert resp_q.headers["Cache-Control"] == "no-store"
    resp_b = await hooks.trigger_link(cast(Request, _trig_req("tok", body=b"0123456789")))
    assert resp_b.status_code == 413


# -- the api-key trigger door -------------------------------------------------


async def test_api_key_link_403s_an_unauthenticated_token_holder(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # A link minted ``require_api_key`` demands an authenticated principal beside the
    # token: a bare token holder is refused with an actionable 403 and NOTHING fires.
    set_access_control(monkeypatch, enable=True)
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, require_api_key=True)
    monkeypatch.setattr(hooks, "parse_any_payload", lambda request, include_query=True: {})

    with caplog.at_level(logging.WARNING):
        resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET", authenticated=False)))

    assert resp.status_code == 403
    assert _body(resp)["error"] == hooks._API_KEY_REQUIRED
    # The uniform-404 doctrine is intact for everyone else: this branch is reachable
    # only by a token holder, and it dispatched nothing.
    assert manager.events == []
    # The control firing leaves its own server-side record, naming the cause — the
    # resolver's preceding line reports only that the token resolved.
    assert any(
        "cause=api-key-required" in record.getMessage() and "events" in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    )


async def test_api_key_link_fires_for_an_authenticated_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, topic="events", require_api_key=True)

    async def fake_parse(request, include_query=True):
        return {"x": 1}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET", authenticated=True)))

    assert resp.status_code == 200
    assert manager.events == [("events", {"x": 1}, None)]


async def test_token_only_link_needs_no_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    # The default door is token-only — the QR-on-a-wall case — so an unauthenticated
    # holder still fires it. The requirement is per-record, not per-route.
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, topic="events", require_api_key=False)

    async def fake_parse(request, include_query=True):
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET", authenticated=False)))

    assert resp.status_code == 200
    assert manager.events == [("events", {}, None)]


def test_the_route_gate_derives_the_door_level_from_the_method() -> None:
    # The door only asks whether a principal is authenticated; the required LEVEL comes
    # from the ordinary route gate, derived from the method. Pinned against the real
    # gate, so losing the registry entry or the ``hooks`` tag fails here.
    from tai42_skeleton.access_control.role_gate import (
        DenialCause,
        grant_map_admits,
        reset_route_index,
        resolve_route_meta,
    )

    reset_route_index()
    read_only = {"hooks": "read"}
    get_meta = resolve_route_meta("/trigger/some-token", "GET")
    post_meta = resolve_route_meta("/trigger/some-token", "POST")
    assert get_meta is not None
    assert post_meta is not None
    assert "hooks" in get_meta.tags
    assert grant_map_admits(get_meta, "GET", read_only) == (True, None)
    assert grant_map_admits(post_meta, "POST", read_only) == (False, DenialCause.LEVEL_MISS)


async def test_an_unowned_role_less_key_is_not_level_governed_on_this_door() -> None:
    # The level pass only reaches the grant map when the GOVERNING policy carries a role
    # pointer; an unowned scoped key holds none, so it is admitted at both methods.
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.access_control.role_grants import role_level_decision

    scoped_only = AccessPolicy(scopes=["storage"])
    for method in ("GET", "POST"):
        assert await role_level_decision(scoped_only, None, "/trigger/some-token", method, 0) == (True, None)


async def test_an_owned_role_less_key_is_governed_by_its_OWNERS_role_on_this_door(monkeypatch) -> None:
    # An OWNED key inherits its owner's role grants, so it is still level-governed even
    # with no pointer of its own. Only an unowned AND pointer-free key escapes the pass.
    from tai42_contract.access_control import OWNER_USER_ID_CLAIM
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import DenialCause, reset_route_index
    from tai42_skeleton.access_control.role_grants import role_level_decision
    from tai42_skeleton.access_control.roles import ROLE_POINTER_KEY

    async def _grants(role_name: str, version: int) -> dict[str, str]:
        return {"hooks": "read"}

    monkeypatch.setattr(role_grants_module, "resolve_role_grants", _grants)
    reset_route_index()

    owned = AccessPolicy(scopes=["storage"], policy_data={OWNER_USER_ID_CLAIM: "viewer-user"})
    owner = AccessPolicy(scopes=["storage"], policy_data={ROLE_POINTER_KEY: "viewer"})

    assert await role_level_decision(owned, owner, "/trigger/some-token", "GET", 0) == (True, None)
    assert await role_level_decision(owned, owner, "/trigger/some-token", "POST", 0) == (
        False,
        DenialCause.LEVEL_MISS,
    )


async def test_api_key_link_fires_on_a_gate_off_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    # With access control disabled the request carries no ``user`` attribute at all; a
    # ``require_api_key`` link still fires rather than 403ing or raising.
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, topic="events", require_api_key=True)
    monkeypatch.setattr(hooks, "access_control_settings", lambda: AccessControlSettings(enable=False))
    monkeypatch.setattr(hooks, "parse_any_payload", _parse_empty)

    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET", authenticated=None)))

    assert resp.status_code == 200
    assert manager.events == [("events", {}, None)]


# -- the link's key rides on the kept runs ------------------------------------


async def test_the_link_key_is_kept_on_the_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    # The door keeps the runs with the link's key as their dispatch key; every attempt
    # binds it, so killing the key is checked on each attempt.
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, topic="events")
    monkeypatch.setattr(hooks, "parse_any_payload", _parse_empty)

    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET")))
    assert resp.status_code == 200
    assert manager.dispatch_keys == [DispatchKey("k-fire", "fp-fire", owner="k-fire")]


async def test_trigger_store_error_fails_loud_500_without_topic(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # A store fault while keeping the runs is a loud, logged 500; the body still hides the topic.
    class _BrokenManager(_ResolverManager):
        async def on_event(self, topic, payload, **kwargs):
            raise RuntimeError("redis down")

    _wire_resolver(monkeypatch, _BrokenManager(), topic="secret-topic")
    monkeypatch.setattr(hooks, "parse_any_payload", _parse_empty)
    with caplog.at_level(logging.ERROR):
        resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET")))
    assert resp.status_code == 500
    assert _body(resp) == {"error": "accept failed"}
    assert resp.headers["Cache-Control"] == "no-store"
    assert any("trigger accept failed for topic 'secret-topic'" in r.getMessage() for r in caplog.records)


async def test_trigger_disallowed_method_405_no_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    # The door accepts exactly GET|POST; a PUT is a 405 at the route and never
    # reaches the handler, so nothing dispatches.
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager)
    monkeypatch.setattr(hooks, "parse_any_payload", lambda request, include_query=True: {})
    app = Starlette(routes=[Route("/trigger/{token}", hooks.trigger_link, methods=["GET", "POST"])])
    client = TestClient(app)
    assert client.put("/trigger/tok").status_code == 405
    assert manager.events == []


# -- Trigger-link management routes (AUTHED) ---------------------------------


async def test_create_trigger_link_route_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _create(**kwargs):
        return {"name": "n", "trigger_path": "/trigger/tok", "token": "tok", "topic": "t", "expires_at": None}

    monkeypatch.setattr(trigger_link_ops.trigger_links, "create_trigger_link", _create)
    resp = await hooks.create_trigger_link(
        cast(Request, _JsonReq({"topic": "t", "runs_as": None, "ttl_seconds": None}))
    )
    assert resp.status_code == 200
    assert _body(resp)["data"]["trigger_path"] == "/trigger/tok"


async def test_create_trigger_link_route_ttl_absent_400(monkeypatch: pytest.MonkeyPatch) -> None:
    # The ttl_seconds KEY absent from the body → 400 (the request model requires it).
    # Every other required field is supplied, so the ttl field alone produces the 400.
    resp = await hooks.create_trigger_link(cast(Request, _JsonReq({"topic": "t", "runs_as": None})))
    assert resp.status_code == 400


@pytest.mark.parametrize("bad_ttl", ["3600", 3600.0, 3600.5, True])
async def test_create_trigger_link_route_wrong_type_ttl_400(monkeypatch: pytest.MonkeyPatch, bad_ttl) -> None:
    resp = await hooks.create_trigger_link(
        cast(Request, _JsonReq({"topic": "t", "runs_as": None, "ttl_seconds": bad_ttl}))
    )
    assert resp.status_code == 400


async def test_create_trigger_link_route_status_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.hooks.trigger_links import TriggerLinkError

    async def _raise(**kwargs):
        raise TriggerLinkError(409, "trigger link name already exists")

    monkeypatch.setattr(trigger_link_ops.trigger_links, "create_trigger_link", _raise)
    resp = await hooks.create_trigger_link(
        cast(Request, _JsonReq({"topic": "t", "runs_as": None, "name": "dup", "ttl_seconds": None}))
    )
    assert resp.status_code == 409


async def test_trigger_link_route_roundtrip_and_token_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    # A stateful fake store behind the routes: create → list → delete, and the
    # create reply's token never appears in the list output.
    store: dict[str, dict] = {}

    async def _create(
        *, topic, name, ttl_seconds, tool_kwargs, runs_as, runs_as_fingerprint, require_api_key, ownership
    ):
        link_name = name or "trg-link-deadbeef"
        store[link_name] = {"name": link_name, "topic": topic, "token_hash_prefix": "abc123abc123", "expires_at": None}
        return {
            "name": link_name,
            "trigger_path": "/trigger/SECRETTOKEN",
            "token": "SECRETTOKEN",
            "topic": topic,
            "expires_at": None,
        }

    async def _list():
        return [
            ListedTriggerLink(
                record=TriggerLinkRecord(
                    owner="deployment",
                    name=row["name"],
                    topic=row["topic"],
                    runs_as=None,
                    runs_as_fingerprint=None,
                    require_api_key=False,
                    created_at="2026-01-01T00:00:00+00:00",
                ),
                token_hash_prefix=row["token_hash_prefix"],
                trigger_auth="token",
            )
            for row in store.values()
        ]

    async def _get(name):
        rows = {row.record.name: row.record for row in await _list()}
        return rows.get(name)

    async def _revoke(name):
        store.pop(name)

    monkeypatch.setattr(trigger_link_ops.trigger_links, "create_trigger_link", _create)
    monkeypatch.setattr(trigger_link_ops.trigger_links, "list_trigger_links", _list)
    monkeypatch.setattr(trigger_link_ops.trigger_links, "revoke_trigger_link", _revoke)
    monkeypatch.setattr(trigger_link_ops.trigger_links, "get_trigger_link", _get)

    created = _body(
        await hooks.create_trigger_link(
            cast(Request, _JsonReq({"topic": "t", "runs_as": None, "name": "n", "ttl_seconds": None}))
        )
    )["data"]
    listed = _body(await hooks.list_trigger_links(cast(Request, _GetReq())))["data"]
    assert {item["name"] for item in listed["items"]} == {"n"}
    assert "SECRETTOKEN" not in json.dumps(listed)  # the token is never in list output
    deleted = _body(await hooks.delete_trigger_link(cast(Request, _DelReq("n"))))["data"]
    assert deleted == {"removed": True, "name": "n"}
    assert _body(await hooks.list_trigger_links(cast(Request, _GetReq())))["data"]["total"] == 0
    assert created["token"] == "SECRETTOKEN"


async def test_topic_with_newline_does_not_break_log(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    manager = _FakeManager()

    async def fake_parse(request, include_query=True):
        return {}

    monkeypatch.setattr(hooks, "parse_any_payload", fake_parse)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    with caplog.at_level("INFO"):
        await hooks.universal_webhook(cast(Request, _FakeRequest("events\r\ninjected", body=b"{}")))
    # The CR/LF are stripped from the interpolated topic in the log line.
    logged = "".join(rec.getMessage() for rec in caplog.records)
    assert "eventsinjected" in logged
    assert "\n" not in logged.split("INCOMING EVENT ON TOPIC:")[-1].split("---")[0]


_MULTIPART_TYPE = {"content-type": "multipart/form-data; boundary=xyz"}


async def test_a_webhook_file_part_is_rejected_400_and_nothing_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager()
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    request = _FakeRequest("events", body=MULTIPART_WITH_FILE, headers=_MULTIPART_TYPE)
    resp = await hooks.universal_webhook(cast(Request, request))
    assert resp.status_code == 400
    assert _body(resp) == {"status": "rejected", "topic": "events", "error": "file parts are not supported: doc"}
    assert manager.events == []


async def test_a_verified_webhook_file_part_is_rejected_400_and_claims_no_delivery_id(
    monkeypatch: pytest.MonkeyPatch, registry
) -> None:
    from tai42_contract.webhooks import SeenSetClaim

    registry.register("prov", _FakeVerifier(replay=SeenSetClaim(key="d-1", ttl_seconds=300)))
    manager = _FakeManager(verifier_binding={"verifier": "prov", "config": {}})
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    request = _FakeRequest("events", body=MULTIPART_WITH_FILE, headers=_MULTIPART_TYPE)
    resp = await hooks.universal_webhook(cast(Request, request))
    assert resp.status_code == 400
    assert _body(resp)["error"] == "file parts are not supported: doc"
    assert manager.events == []
    assert manager.claims == []


async def test_a_trigger_file_part_is_rejected_400_and_nothing_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager)
    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", body=MULTIPART_WITH_FILE, headers=_MULTIPART_TYPE)))
    assert resp.status_code == 400
    assert _body(resp) == {"status": "rejected", "error": "file parts are not supported: doc"}
    assert manager.events == []


# -- A topic that fires no hook, refused at the ingress -----------------------


@pytest.mark.parametrize(
    "refusals",
    [
        {"h1": IdentityBindError(door="hook", cause="it names no key")},
        {"h1": RecordDisabledError(HOOK_KIND, "h1")},
        {"a": RecordDisabledError(HOOK_KIND, "a"), "b": IdentityBindError(door="hook", cause="it names no key")},
    ],
    ids=["unbound", "disabled", "every-hook-refused"],
)
async def test_a_webhook_whose_topic_fires_no_hook_is_rejected_503_and_keeps_nothing(
    monkeypatch: pytest.MonkeyPatch, refusals: dict[str, IdentityBindError | RecordDisabledError]
) -> None:
    manager = _FakeManager()
    manager.fire_refusal = TopicFiresNoHookError(refusals)
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    monkeypatch.setattr(hooks, "parse_any_payload", _parse_empty)

    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events")))

    assert resp.status_code == 503
    assert _body(resp) == {
        "status": "rejected",
        "topic": "events",
        "error": "; ".join(str(refusals[name]) for name in sorted(refusals)),
    }
    assert resp.headers["Cache-Control"] == "no-store"
    assert manager.fire_checks == [("events", hooks.HOOK_DOOR.name)]
    assert manager.events == []


async def test_a_webhook_whose_topic_fires_a_hook_is_accepted_over_the_topic(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager()
    monkeypatch.setattr(hooks, "get_hooks_manager", lambda: manager)
    monkeypatch.setattr(hooks, "parse_any_payload", _parse_empty)

    resp = await hooks.universal_webhook(cast(Request, _FakeRequest("events")))

    assert resp.status_code == 200
    assert _body(resp) == {"status": "accepted", "topic": "events"}
    assert manager.fire_checks == [("events", hooks.HOOK_DOOR.name)]
    assert [topic for topic, _payload in manager.events] == ["events"]


async def test_a_trigger_link_whose_topic_fires_no_hook_is_rejected_503_without_topic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _ResolverManager()
    refusal = IdentityBindError(door="trigger-link", cause="it names no key")
    manager.fire_refusal = TopicFiresNoHookError({"h1": refusal})
    _wire_resolver(monkeypatch, manager, topic="secret-topic")
    monkeypatch.setattr(hooks, "parse_any_payload", _parse_empty)

    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET")))

    assert resp.status_code == 503
    assert _body(resp) == {
        "status": "rejected",
        "error": "the trigger-link door's identity cannot be bound: it names no key",
    }
    assert manager.fire_checks == [("secret-topic", hooks.TRIGGER_LINK_DOOR.name)]
    assert manager.events == []


async def test_a_trigger_link_whose_topic_fires_a_hook_is_accepted_over_the_topic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _ResolverManager()
    _wire_resolver(monkeypatch, manager, topic="secret-topic")
    monkeypatch.setattr(hooks, "parse_any_payload", _parse_empty)

    resp = await hooks.trigger_link(cast(Request, _trig_req("tok", method="GET")))

    assert resp.status_code == 200
    assert _body(resp) == {"status": "accepted"}
    assert manager.fire_checks == [("secret-topic", hooks.TRIGGER_LINK_DOOR.name)]
    assert [event[0] for event in manager.events] == ["secret-topic"]
