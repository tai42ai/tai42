"""The turn runs AS the route's runs_as key: the shared tool seam enforces the tool the
turn dispatches, and revocation follows the key's live grants.

Driven over the LIVE authz stack (real bind and ``tools/binding.py`` seam) with only the
routing-row manager, answer store and outbound channel faked. What is pinned is the
bridge's wiring: the identity is set for the turn, a denied tool never runs and becomes a
delivered error outcome, and the contextvar is released at turn end.
"""

from __future__ import annotations

import json
import time

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, acting_identity
from tai42_contract.conversations import ChannelConversationRoute, ConversationRoute
from tai42_contract.template import TemplatedText
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import poll_until

from tai42_skeleton.access_control import policy as policy_module
from tai42_skeleton.access_control import role_grants as role_grants_module
from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import ledger as ledger_module
from tai42_skeleton.conversations import mode as mode_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import reply_window as reply_window_module
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.utils import redis_lease as redis_lease_module

from .._fakes.access_control_gate import set_access_control
from ..access_control.conftest import (
    FakeAccessControlPg,
    FakeRedis,
    install_access_control_stores,
)
from .conftest import (
    FakeChannel,
    FakeManager,
    _FakeApp,
)
from .fake_record_redis import FakeRecordRedis

pytestmark = pytest.mark.usefixtures("unbound_with_registries_restored")

_PROBE_ROUTER = "tests.authz._fixtures.execution_probe"
_FENCED_PATH = "/api/exec-probe/deploy/fenced"
_READ_PATH = "/api/exec-probe/read"
_PROBE_SCOPE = "probe"
_KEPT_SCOPE = "misc"


def _manifest() -> Manifest:
    return Manifest.model_validate(
        {
            "api_tools": {"enabled": True},
            "tools": [{"title": "fxt", "module": "tests.app._fixtures.extended_tools", "include": ["shout"]}],
            "routers_modules": [_PROBE_ROUTER],
            "default_routers": "none",
        }
    )


def _route(runs_as: str, tool: str, arguments: dict) -> ConversationRoute:
    """A route whose ``tool`` target the turn dispatches with ``arguments``."""
    return ChannelConversationRoute(
        owner=runs_as,
        route_name="line",
        door="channel:twilio",
        target_kind="tool",
        target_name=tool,
        start_expr=TemplatedText(content=json.dumps(arguments)),
        runs_as=runs_as,
        our_identity="+15550001111",
        runs_as_fingerprint=f"fp-{runs_as}",
    )


@pytest.fixture
def ac(monkeypatch) -> FakeAccessControlPg:
    """A faked policy store carrying the turn's keys, under access control on: a dispatch is decided only then."""
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    redis = FakeRedis()
    pg.add_route(_FENCED_PATH, _PROBE_SCOPE)
    pg.add_route(_READ_PATH, _PROBE_SCOPE)
    # An admin key — clears the run door and the fenced fence.
    pg.add_policy("k-admin", scopes=["*"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-admin"})
    # A non-admin key holding the probe scope: clears the grantable read op's scope, but is
    # fenced out of the fenced op.
    pg.add_policy("k-run", scopes=[_PROBE_SCOPE, _KEPT_SCOPE], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-run"})
    # A non-admin key NOT holding the probe scope: denied the grantable read op for want of scope.
    pg.add_policy("k-runonly", scopes=[_KEPT_SCOPE], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-runonly"})
    install_access_control_stores(monkeypatch, pg, redis)
    reset_route_index()
    role_grants_module.reset_role_grants_cache()
    return pg


@pytest.fixture
def store(monkeypatch) -> ConversationRecordStore:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    caps_module._CAPS_CACHE.clear()
    fake = FakeRecordRedis()
    monkeypatch.setattr(records_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(ledger_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(target_config_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(mode_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(redis_lease_module, "client_ctx", client_ctx_yielding(fake))
    return ConversationRecordStore(ConversationsSettings())


def _wire_turn(monkeypatch, runs_as: str, tool: str, arguments: dict) -> tuple[FakeChannel, ConversationRoute]:
    route = _route(runs_as, tool, arguments)
    manager = FakeManager(route)
    channel = FakeChannel()
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(delivery_module, "get_conversations_manager", lambda: manager)
    # The reply's send and the turn's reply-window read resolve the SAME registered channel.
    monkeypatch.setattr(delivery_module, "tai42_app", _FakeApp(channel))
    monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(channel))
    return channel, route


async def _run_turn_answer(store: ConversationRecordStore) -> tuple[str, str, str | None]:
    """Accept one channel message, wait for its turn to write an outcome, and return the
    record's ``(answer_status, answer, error)``. The record exists from the moment the
    message is accepted, so the wait is for the outcome, not for the record."""
    # The channel's door, as the channel plugin declares it at registration.
    app.channels.declare_door("twilio", "tests.conversations.channel")
    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        f"PID-{time.time()}",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )

    async def _outcome_written() -> bool:
        record = await store.get_record(message_id)
        return record is not None and record.answer_status is not None

    await poll_until(_outcome_written)
    record = await store.get_record(message_id)
    assert record is not None
    assert record.answer_status is not None
    assert record.answer is not None
    return (record.answer_status, record.answer, record.error)


# -- the seam fires under the turn's bound identity ----------------------------


async def test_a_capability_tool_runs_within_a_turn(ac, store, monkeypatch):
    _wire_turn(monkeypatch, "k-run", "shout", {"text": "hi there"})
    async with app.app_context(_manifest()):
        answer_status, answer, _error = await _run_turn_answer(store)
    # A capability tool has no per-call scope model; it runs and its result is the answer,
    # so the turn plainly ran AS the key with the seam active.
    assert answer_status == "answered"
    assert answer == "hi there"


async def test_the_identity_is_bound_for_the_turn_and_released_when_it_ends(ac, store, monkeypatch):
    # The binding lives in the TURN TASK's context (a copy of the accept-time one), so
    # both halves are read from inside that task: during the run, and at the record
    # write that follows the bound block.
    released: list[str | None] = []
    complete_turn = ConversationRecordStore.complete_turn

    async def _observe_then_complete(self, record):
        identity = get_execution_identity()
        released.append(None if identity is None else identity.user_id)
        return await complete_turn(self, record)

    _wire_turn(monkeypatch, "k-run", "exec_probe_read", {"mark": "m"})
    monkeypatch.setattr(ConversationRecordStore, "complete_turn", _observe_then_complete)

    async with app.app_context(_manifest()):
        answer_status, answer, _error = await _run_turn_answer(store)

    # The tool ran under the route's key, the one that holds its scope...
    assert (answer_status, answer) == ("answered", "read:m")
    # ...and the moment the bound block exited, the turn's own context carried nothing —
    # the binding does not leak past the turn that opened it.
    assert released == [None]


async def test_turns_of_two_routes_have_the_acting_value_of_their_own_key(ac, store, monkeypatch):
    seen: list[tuple[str | None, str | None]] = []
    released: list[str | None] = []
    run_tool = type(app.tools).run_tool
    complete_turn = ConversationRecordStore.complete_turn

    async def _observe_then_run(self, *args, **kwargs):
        identity = get_execution_identity()
        seen.append((None if identity is None else identity.user_id, acting_identity()))
        return await run_tool(self, *args, **kwargs)

    async def _observe_then_complete(self, record):
        released.append(acting_identity())
        return await complete_turn(self, record)

    monkeypatch.setattr(type(app.tools), "run_tool", _observe_then_run)
    monkeypatch.setattr(ConversationRecordStore, "complete_turn", _observe_then_complete)
    async with app.app_context(_manifest()):
        for key in ("k-run", "k-runonly", "k-run"):
            _wire_turn(monkeypatch, key, "shout", {"text": "hi there"})
            assert (await _run_turn_answer(store))[0] == "answered"

    assert [key for key, _value in seen] == ["k-run", "k-runonly", "k-run"]
    first, second, again = (value for _key, value in seen)
    assert None not in (first, second)
    assert first == again != second
    assert released == [None, None, None]


def _probe_calls() -> list:
    # The probe router is re-imported on every boot, rebinding ``calls``, so the module
    # must be fetched from ``sys.modules`` AFTER the boot or the list reads empty.
    import sys

    return sys.modules[_PROBE_ROUTER].calls


async def test_an_operation_tool_the_key_lacks_is_denied_and_never_runs(ac, store, monkeypatch):
    _wire_turn(monkeypatch, "k-runonly", "exec_probe_read", {"mark": "m"})
    async with app.app_context(_manifest()):
        _probe_calls().clear()
        answer_status, answer, error = await _run_turn_answer(store)
        # The key lacks the read op's scope: the seam denies the tool, so the turn is a
        # delivered error outcome and the op body never ran.
        assert answer_status == "error"
        assert "something went wrong" in answer.lower()
        assert error is not None
        assert "denied" in error
        assert _probe_calls() == []


async def test_a_grantable_operation_the_key_holds_runs_within_a_turn(ac, store, monkeypatch):
    _wire_turn(monkeypatch, "k-run", "exec_probe_read", {"mark": "m"})
    async with app.app_context(_manifest()):
        _probe_calls().clear()
        answer_status, answer, _error = await _run_turn_answer(store)
        # k-run holds the probe scope, so the same op the lacking key was denied runs here
        # — the deny above is the seam's, not the tool being unreachable.
        assert answer_status == "answered"
        assert answer == "read:m"
        assert _probe_calls() == [("read", "m")]


async def test_a_fenced_operation_is_denied_under_a_non_admin_key(ac, store, monkeypatch):
    _wire_turn(monkeypatch, "k-run", "exec_probe_fenced", {"target": "deploy", "mark": "m"})
    async with app.app_context(_manifest()):
        _probe_calls().clear()
        answer_status, _answer, error = await _run_turn_answer(store)
        # k-run HOLDS the probe scope (scope/jq pass allows); the deny is purely the per-tag
        # fence — a fenced op is admin-only even under a scope-holding key.
        assert answer_status == "error"
        assert error is not None
        assert "denied" in error
        assert _probe_calls() == []


async def test_a_fenced_operation_runs_under_an_admin_key(ac, store, monkeypatch):
    _wire_turn(monkeypatch, "k-admin", "exec_probe_fenced", {"target": "deploy", "mark": "m"})
    async with app.app_context(_manifest()):
        _probe_calls().clear()
        answer_status, answer, _error = await _run_turn_answer(store)
        # ALLOW parity, so the deny above is the fence and not an unreachable route.
        assert answer_status == "answered"
        assert answer == "fenced:deploy:m"
        assert _probe_calls() == [("fenced", "m")]


# -- revocation is automatic: no cascade, just the key's live grants -----------


async def test_a_deleted_runs_as_key_denies_the_turn(ac, store, monkeypatch):
    # A key with no policy: the identity build itself refuses, so deleting the key
    # revokes the route with no cascade.
    _wire_turn(monkeypatch, "ghost", "shout", {"text": "hi"})
    async with app.app_context(_manifest()):
        answer_status, _answer, error = await _run_turn_answer(store)
    assert answer_status == "error"
    assert error is not None
    assert "denied" in error


async def test_descoping_the_key_denies_the_next_turn(ac, store, monkeypatch):
    from tai42_skeleton.access_control.settings import access_control_settings

    # First turn: k-run holds the probe scope, so the read op answers.
    _wire_turn(monkeypatch, "k-run", "exec_probe_read", {"mark": "m"})
    async with app.app_context(_manifest()):
        answer_status, answer, _error = await _run_turn_answer(store)
        assert answer_status == "answered"
        assert answer == "read:m"

        # De-scope the LIVE key; the version bump makes the next read a cache miss.
        policy = ac.policy("k-run")
        policy["scopes"] = [_KEPT_SCOPE]
        version_key = access_control_settings().policy_version_key
        store_module_redis = policy_module.client_ctx
        # Every version read goes through the policy enforcer's redis; bump the version counter.
        async with store_module_redis(None) as r:  # type: ignore[misc]
            await r.set(version_key, "2")

        answer_status2, _answer2, error2 = await _run_turn_answer(store)
    # The next turn under the SAME key is denied: every turn reads the key's live grants.
    assert answer_status2 == "error"
    assert error2 is not None
    assert "denied" in error2


# -- the turn waits for its subject's pending saves once, at its visit -----------


async def test_a_tool_turn_drains_its_subjects_once(ac, store, monkeypatch):
    from .._drain_spy import spy_on_drains

    spy = spy_on_drains(monkeypatch)
    _wire_turn(monkeypatch, "k-run", "shout", {"text": "hi there"})
    async with app.app_context(_manifest()):
        answer_status, answer, _error = await _run_turn_answer(store)
    assert (answer_status, answer) == ("answered", "hi there")
    # One drain at the turn's visit, over the turn's candidate subjects.
    assert len(spy.queries) == 1
    (keys,) = spy.keys
    assert keys
    assert all(key.startswith('["tool","shout",') for key in keys)
