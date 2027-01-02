"""The builtin conversation-door tools, over the REAL doors and the REAL tool-edge authorization.

Each tool applies the SAME gate the HTTP door applies (``authz.check`` over the door route's
registered template) and then calls the real in-process door under the run's execution identity.
The authorization tests bind a real execution identity and assert the verdict — a scope miss, a
narrowed owner, a failing jq condition, or no bound identity — matches the HTTP door's; the
receipt/principal tests drive the real doors over the conversation suite's fakes and read the
accountable principal off the persisted record.
"""

from __future__ import annotations

import importlib

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.app import tai42_app
from tai42_contract.conversations import ConversationEvent, ConversationEventSubmission
from tai42_identity_redis.settings import redis_identity_settings
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.data.string_util import hash_api_key
from tests._route_generations import ProbeRoute, commit_generation

import tai42_skeleton.conversations as conversations_package
from tai42_skeleton.access_control import policy_version
from tai42_skeleton.access_control import role_grants as role_grants_module
from tai42_skeleton.access_control.adapter import AuthAdapter
from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz.check import reset_tool_edge_verifier
from tai42_skeleton.authz.execution import bind_execution_identity
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn.errors import UnauthenticatedApiCallerError
from tai42_skeleton.conversations.turn.keys import _api_bucket_key
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.states.outbox.apply import outbox_apply_scope
from tai42_skeleton.tools.builtin import doors

from ..._fakes.access_control_gate import set_access_control
from ...access_control.conftest import (
    FakeAccessControlPg,
    install_access_control_redis,
    install_access_control_stores,
)
from ...access_control.conftest import FakeRedis as ACFakeRedis
from ...conversations.conftest import (
    FakeManager,
    _accepting_callback,
    _all_record_ids,
    _api_route,
    _connected,
    _settle,
    _store,
    _tool_api_route,
    _wire,
    _wire_tool,
    echo,
)


@pytest.fixture
def door_routes_registered():
    """Register the conversation door routes on the route registry, then rebuild the resolver index.

    The tools pin their authorization to the door route's registered template, so the route must
    be recorded (its module registers it at import, with the real app bound exactly as boot does)
    and the resolver index rebuilt against it.
    """
    from tai42_skeleton.app.instance import app as skeleton_app

    with tai42_app.bound(skeleton_app):
        importlib.import_module("tai42_skeleton.routers.conversations")

    reset_route_index()
    yield
    reset_route_index()


@pytest.fixture
def ac(monkeypatch) -> FakeAccessControlPg:
    """Wire the access-control fakes the tool-edge check reads through and return the fake PG to seed.

    Concrete route rows map the synthesized door path to a scope; a policy row carries the run
    key's scopes and its per-mint fingerprint. Access control is on.
    """
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    install_access_control_stores(monkeypatch, pg, ACFakeRedis())
    role_grants_module.reset_role_grants_cache()
    reset_tool_edge_verifier()
    return pg


def _seed_key(pg: FakeAccessControlPg, user_id: str, scopes: list[str], **policy_fields) -> None:
    policy_data = {KEY_FINGERPRINT_CLAIM: f"fp-{user_id}"}
    policy_data.update(policy_fields.pop("policy_data", {}))
    pg.add_policy(user_id, scopes=scopes, policy_data=policy_data, **policy_fields)


# -- the message door tool ----------------------------------------------------


async def test_message_tool_posts_to_an_authorized_route_as_the_run_identity(
    conversations_env,
    ac,
    bound_app,
    door_routes_registered,
    monkeypatch,
):
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    conversations_env.seed_route("chat")
    _wire_tool(monkeypatch, echo)
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    ac.add_route("/api/conversations/chat/messages", "conv-x")
    _seed_key(ac, "runner", ["conv-x"])

    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        result = await doors.send_conversation_message("chat", "u-7", "hello")
    await _settle()

    # The receipt is the accepted id pair, nothing else.
    assert set(result) == {"message_id", "thread_id"}
    # The accountable principal persisted on the record is the RUN's execution identity.
    record = await _store().get_record(result["message_id"])
    assert record is not None
    assert record.caller_principal == "runner"


async def test_message_tool_is_refused_on_a_route_the_run_lacks_scope_for(
    conversations_env,
    ac,
    bound_app,
    door_routes_registered,
    monkeypatch,
):
    _wire(monkeypatch, FakeManager(_api_route("other", target_kind="tool")))
    conversations_env.seed_route("other")
    ac.add_route("/api/conversations/other/messages", "conv-y")
    _seed_key(ac, "runner", ["conv-x"])

    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        with pytest.raises(PermissionDeniedError):
            await doors.send_conversation_message("other", "u-7", "hello")

    # The refusal is the gate's, before the door — nothing was submitted.
    assert await _all_record_ids(_store()) == []


async def test_a_star_identity_posts_anywhere(
    conversations_env,
    ac,
    bound_app,
    door_routes_registered,
    monkeypatch,
):
    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    conversations_env.seed_route("chat")
    _wire_tool(monkeypatch, echo)
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    # No route row scopes the door, yet a ``*`` identity still passes the scope test.
    ac.add_route("/api/conversations/chat/messages", "conv-x")
    _seed_key(ac, "super", ["*"])

    async with bind_execution_identity("super", bound_fingerprint="fp-super", door="schedule", owner=None):
        result = await doors.send_conversation_message("chat", "u-7", "hi")
    await _settle()
    assert set(result) == {"message_id", "thread_id"}


async def test_an_owned_key_whose_owners_scopes_were_narrowed_is_refused(
    conversations_env,
    ac,
    bound_app,
    door_routes_registered,
    monkeypatch,
):
    ac.add_route("/api/conversations/chat/messages", "conv-x")
    # The key holds the door's scope; its owner holds it too — until narrowed.
    _seed_key(ac, "owned", ["conv-x"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    ac.add_policy("owner1", scopes=["conv-x"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-owner1"})

    async with bind_execution_identity("owned", bound_fingerprint="fp-owned", door="schedule", owner=None):
        # Before the narrowing: the effective (owner-attenuated) scope still covers the door.
        _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
        conversations_env.seed_route("chat")
        _wire_tool(monkeypatch, echo)
        monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
        result = await doors.send_conversation_message("chat", "u-7", "hi")
        assert set(result) == {"message_id", "thread_id"}
        await _settle()

        # Narrow the OWNER off the door's scope; the very next dispatch re-derives the
        # attenuation live and is refused — exactly where the HTTP door refuses it.
        owner = ac.policy("owner1")
        owner["scopes"] = ["unrelated"]
        await policy_version.bump_policy_version()
        with pytest.raises(PermissionDeniedError):
            await doors.send_conversation_message("chat", "u-7", "hi again")


async def test_a_failing_jq_condition_refuses_the_run(ac, bound_app, door_routes_registered):
    ac.add_route("/api/conversations/chat/messages", "conv-x")
    # A condition the run cannot satisfy (its subject is not "nobody").
    _seed_key(ac, "runner", ["conv-x"], condition={"content": '.sub == "nobody"'})

    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        with pytest.raises(PermissionDeniedError):
            await doors.send_conversation_message("chat", "u-7", "hi")


async def test_no_bound_identity_is_refused_by_name(door_routes_registered):
    # No execution identity is bound and the gate is on: the tool refuses before the check,
    # since the check has no identity to gate on.
    with pytest.raises(UnauthenticatedApiCallerError):
        await doors.send_conversation_message("chat", "u-7", "hi")


# -- the event door tool ------------------------------------------------------


async def test_event_tool_addresses_an_existing_thread_by_id_as_the_run_identity(
    conversations_env,
    ac,
    bound_app,
    door_routes_registered,
    monkeypatch,
):
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    conversations_env.seed_route("tool-api")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    _wire_tool(monkeypatch, lambda kw: "seed")
    seed = await api_door_module.submit_api_message(
        "tool-api", "u-7", "hi", "alice", wait_seconds=0, client_connected=_connected
    )
    await _settle()

    ac.add_route("/api/conversations/tool-api/events", "conv-x")
    _seed_key(ac, "runner", ["conv-x"])
    _wire_tool(monkeypatch, lambda kw: "handled")
    event = ConversationEvent(event_id="evt-1", kind="provider.update")

    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        result = await doors.send_conversation_event("tool-api", event, thread_id=seed.thread_id)
    await _settle()

    assert set(result) == {"message_id", "thread_id"}
    assert result["thread_id"] == seed.thread_id
    # The event records the RUN's execution identity as its accountable authorizer.
    record = await _store().get_record(result["message_id"])
    assert record is not None
    assert record.submitted_by == "runner"


async def test_event_tool_is_refused_on_a_route_the_run_lacks_scope_for(ac, bound_app, door_routes_registered):
    ac.add_route("/api/conversations/tool-api/events", "conv-y")
    _seed_key(ac, "runner", ["conv-x"])
    event = ConversationEvent(event_id="evt-1", kind="provider.update")

    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        with pytest.raises(PermissionDeniedError):
            await doors.send_conversation_event("tool-api", event, thread_id="bridge:tool-api:x")


# -- a door tool run as a deferred call of a pending save ----------------------


def _allow_one_turn_an_hour_and_spend_the_runners(monkeypatch: pytest.MonkeyPatch) -> None:
    """One turn an hour for a caller and one for a conversation's deferred calls; the caller ``runner``'s is spent."""
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    monkeypatch.setenv("CONVERSATIONS_DEFERRED_TURNS_PER_HOUR", "1")
    reset_all_settings()
    caps_module._CAPS_CACHE.clear()
    caps = caps_module.get_turn_caps()
    assert caps.admit_address(_api_bucket_key("tool-api", "runner")) is caps_module.AddressAdmission.ADMIT


async def test_the_event_tool_in_a_deferred_call_is_counted_on_the_conversation_not_the_caller(
    conversations_env,
    ac,
    bound_app,
    door_routes_registered,
    monkeypatch,
):
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    conversations_env.seed_route("tool-api")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    tools = _wire_tool(monkeypatch, lambda kw: "handled")
    first, second = [
        await api_door_module.submit_api_message(
            "tool-api", user, "hi", "alice", wait_seconds=0, client_connected=_connected
        )
        for user in ("u-7", "u-8")
    ]
    await _settle()
    ac.add_route("/api/conversations/tool-api/events", "conv-x")
    _seed_key(ac, "runner", ["conv-x"])
    _allow_one_turn_an_hour_and_spend_the_runners(monkeypatch)
    seeded = len(tools.calls)

    def _event(event_id: str) -> ConversationEvent:
        return ConversationEvent(event_id=event_id, kind="provider.update")

    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        with outbox_apply_scope(9, frozenset(), "me"):
            sent = await doors.send_conversation_event("tool-api", _event("evt-1"), thread_id=first.thread_id)
            await doors.send_conversation_event("tool-api", _event("evt-2"), thread_id=second.thread_id)
            with pytest.raises(caps_module.AddressRateLimitedError, match=first.thread_id):
                await doors.send_conversation_event("tool-api", _event("evt-3"), thread_id=first.thread_id)
        with pytest.raises(caps_module.AddressRateLimitedError, match="caller 'runner'"):
            await doors.send_conversation_event("tool-api", _event("evt-4"), thread_id=second.thread_id)
    await _settle()

    assert len(tools.calls) == seeded + 2
    record = await _store().get_record(sent["message_id"])
    assert record is not None
    assert record.submitted_by == "runner"
    with pytest.raises(caps_module.AddressRateLimitedError, match="caller 'runner'"):
        await event_door_module.submit_event(
            "tool-api",
            ConversationEventSubmission(event=_event("evt-5"), thread_id=second.thread_id),
            "runner",
            client_connected=_connected,
        )


async def test_the_message_tool_in_a_deferred_call_is_counted_on_the_conversation_not_the_caller(
    conversations_env,
    ac,
    bound_app,
    door_routes_registered,
    monkeypatch,
):
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    conversations_env.seed_route("tool-api")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    tools = _wire_tool(monkeypatch, lambda kw: "handled")
    ac.add_route("/api/conversations/tool-api/messages", "conv-x")
    _seed_key(ac, "runner", ["conv-x"])
    _allow_one_turn_an_hour_and_spend_the_runners(monkeypatch)

    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        with outbox_apply_scope(9, frozenset(), "me"):
            sent = await doors.send_conversation_message("tool-api", "u-7", "one")
            await doors.send_conversation_message("tool-api", "u-8", "two")
            with pytest.raises(caps_module.AddressRateLimitedError, match=sent["thread_id"]):
                await doors.send_conversation_message("tool-api", "u-7", "three")
        with pytest.raises(caps_module.AddressRateLimitedError, match="caller 'runner'"):
            await doors.send_conversation_message("tool-api", "u-8", "four")
    await _settle()

    assert len(tools.calls) == 2
    record = await _store().get_record(sent["message_id"])
    assert record is not None
    assert record.caller_principal == "runner"
    with pytest.raises(caps_module.AddressRateLimitedError, match="caller 'runner'"):
        await api_door_module.submit_api_message(
            "tool-api", "u-9", "five", "runner", wait_seconds=0, client_connected=_connected
        )


# -- HTTP door and tool: one identity, one verdict ----------------------------


class _Recorder:
    """Stands in for the message engine so the DECISION is what both surfaces are tested on."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self.reply_to_message_ids: list[str | None] = []

    async def __call__(
        self,
        route_name,
        external_user_id,
        text,
        caller_principal,
        wait_seconds,
        params=None,
        form=None,
        attachments=None,
        location=None,
        locale=None,
        form_tag=None,
        reply_to_message_id=None,
        *,
        client_connected,
    ):
        from tai42_skeleton.conversations.turn.api_wait import ApiSubmitResult

        self.calls.append((route_name, external_user_id, caller_principal))
        self.reply_to_message_ids.append(reply_to_message_id)
        return ApiSubmitResult(message_id="m-1", thread_id=f"bridge:{route_name}:{external_user_id}", answer=None)


async def test_the_message_tool_hands_the_engine_the_quoted_message_id_as_it_is(
    ac, bound_app, door_routes_registered, monkeypatch
):
    ac.add_route("/api/conversations/chat/messages", "conv-x")
    _seed_key(ac, "runner", ["conv-x"])
    recorder = _Recorder()
    monkeypatch.setattr(conversations_package, "submit_api_message", recorder)
    quoted = "session-s-1-4"

    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        await doors.send_conversation_message("chat", "u-7", "hi", reply_to_message_id=quoted)
        await doors.send_conversation_message("chat", "u-7", "hi")

    assert recorder.reply_to_message_ids == [quoted, None]


async def test_the_http_door_and_the_tool_reach_the_same_verdict(ac, bound_app, door_routes_registered, monkeypatch):
    # One access-control world seeds both surfaces: the same key/principal, one route it may
    # write and one it may not.
    ac_settings = AccessControlSettings()
    redis = ACFakeRedis(
        hashes={
            redis_identity_settings().record_key(hash_api_key("run-key")): {
                "user_id": "runner",
                "description": "d",
                "owner_user_id": "owner1",
            }
        }
    )
    install_access_control_redis(monkeypatch, redis)
    ac.add_route("/api/conversations/chat/messages", "conv-x")
    ac.add_route("/api/conversations/locked/messages", "conv-y")
    _seed_key(ac, "runner", ["conv-x"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    ac.add_policy("owner1", scopes=["*"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-owner1"})

    recorder = _Recorder()
    monkeypatch.setattr(conversations_package, "submit_api_message", recorder)

    door_handler = _message_door_handler()
    routes = [Route("/api/conversations/{route_name}/messages", door_handler, methods=["POST"])]
    client = TestClient(Starlette(routes=routes, middleware=AuthAdapter(ac_settings).get_middleware()))

    def _http(route_name: str):
        return client.post(
            f"/api/conversations/{route_name}/messages",
            json={"external_user_id": "u-7", "text": "hi"},
            headers={"X-API-Key": "run-key"},
        )

    # The AUTHORIZED route: both surfaces admit and reach the (stubbed) engine as the SAME principal,
    # the key's owner, so both key the one thread.
    assert _http("chat").status_code == 202
    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        await doors.send_conversation_message("chat", "u-7", "hi")
    assert recorder.calls == [("chat", "u-7", "owner1"), ("chat", "u-7", "owner1")]
    admitted = len(recorder.calls)

    # The FORBIDDEN route: the HTTP door answers 403 and the tool raises — neither reaches the engine.
    assert _http("locked").status_code == 403
    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        with pytest.raises(PermissionDeniedError):
            await doors.send_conversation_message("locked", "u-7", "hi")
    assert len(recorder.calls) == admitted


async def test_a_minted_key_s_event_tool_reaches_the_thread_its_http_message_opened(
    ac, bound_app, door_routes_registered, monkeypatch
):
    # One minted key acts as its owner on both surfaces: the HTTP message door opens the api
    # thread its caller principal keys, and the event tool under the same key addresses it.
    redis = ACFakeRedis(
        hashes={
            redis_identity_settings().record_key(hash_api_key("run-key")): {
                "user_id": "runner",
                "description": "d",
                "owner_user_id": "owner1",
            }
        }
    )
    install_access_control_redis(monkeypatch, redis)
    ac.add_route("/api/conversations/chat/messages", "conv-x")
    ac.add_route("/api/conversations/chat/events", "conv-x")
    _seed_key(ac, "runner", ["conv-x"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    ac.add_policy("owner1", scopes=["*"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-owner1"})

    messages = _Recorder()
    monkeypatch.setattr(conversations_package, "submit_api_message", messages)
    event_principals: list[str | None] = []

    async def _record_event(route_name, submission, caller_principal, *, client_connected):
        from tai42_skeleton.conversations.turn.api_wait import ApiSubmitResult

        event_principals.append(caller_principal)
        return ApiSubmitResult(message_id="e-1", thread_id="t-1", answer=None)

    monkeypatch.setattr(conversations_package, "submit_event", _record_event)

    door_handler = _message_door_handler()
    routes = [Route("/api/conversations/{route_name}/messages", door_handler, methods=["POST"])]
    client = TestClient(Starlette(routes=routes, middleware=AuthAdapter(AccessControlSettings()).get_middleware()))
    response = client.post(
        "/api/conversations/chat/messages",
        json={"external_user_id": "u-7", "text": "hi"},
        headers={"X-API-Key": "run-key"},
    )
    assert response.status_code == 202
    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        await doors.send_conversation_event(
            "chat", ConversationEvent(event_id="evt-1", kind="provider.update"), address="u-7"
        )

    assert messages.calls == [("chat", "u-7", "owner1")]
    assert event_principals == ["owner1"]


def _message_door_handler():
    """The message door handler itself, imported with the real app bound as a boot does."""
    from tai42_skeleton.app.instance import app as skeleton_app

    with tai42_app.bound(skeleton_app):
        from tai42_skeleton.routers import conversations as router

    return router.send_conversation_message


async def test_a_door_tool_run_while_reloading_fails_unavailable(
    conversations_env,
    ac,
    bound_app,
    door_routes_registered,
    monkeypatch,
):
    # A door tool reached off the HTTP gate (a hook, a schedule, a detached run) meets the turn
    # admission inside the door: the run fails loudly with the retriable kind, nothing written.
    from types import SimpleNamespace

    from tai42_contract.errors import ErrorKind, ServerReloadingError, error_kind

    from tai42_skeleton.conversations.turn import admission

    _wire(monkeypatch, FakeManager(_api_route(target_kind="tool")))
    conversations_env.seed_route("chat")
    ac.add_route("/api/conversations/chat/messages", "conv-x")
    _seed_key(ac, "runner", ["conv-x"])
    monkeypatch.setattr(admission, "reload_gate", SimpleNamespace(reloading=True))

    async with bind_execution_identity("runner", bound_fingerprint="fp-runner", door="schedule", owner=None):
        with pytest.raises(ServerReloadingError) as excinfo:
            await doors.send_conversation_message("chat", "u-7", "hello")
    assert error_kind(excinfo.value) is ErrorKind.UNAVAILABLE
    assert await _all_record_ids(_store()) == []


@pytest.mark.usefixtures("route_registry_restored")
def test_a_door_is_pinned_to_the_route_the_committed_generation_serves() -> None:
    # A reload moved the door's route: the map keeps both records, the served generation the new one.
    from tai42_skeleton.app.route_registry.registry import route_registry
    from tai42_skeleton.tools.builtin import doors

    async def probe_door() -> None:
        """A door handler stand-in."""

    commit_generation(
        route_registry, ProbeRoute("/probe-door/old", methods=("POST",), action="write", name="probe_door")
    )
    commit_generation(
        route_registry, ProbeRoute("/probe-door/new", methods=("POST",), action="write", name="probe_door")
    )

    assert {meta.path for meta in route_registry.routes() if meta.name == "probe_door"} == {
        "/probe-door/old",
        "/probe-door/new",
    }
    assert doors._door_operation_metadata(probe_door).route_template == "/probe-door/new"
