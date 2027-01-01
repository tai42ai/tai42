"""The ``conversations_inbound_manual`` event reaches the hooks whose owner reads the route, and no other hook.

Messages on a route in manual mode, over the real hooks manager, route registration and ownership check.
"""

from __future__ import annotations

import logging

import pytest
from tai42_contract.conversations import ConversationRoute

from tai42_skeleton.app import instance
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.conversations.manual_inbound import MANUAL_INBOUND_EVENT_TOPIC
from tai42_skeleton.conversations.turn.intake import accept
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.hooks.runs.loud import HOOK_RUN_FAILED_EVENT_TOPIC as FAILED_TOPIC
from tai42_skeleton.hooks.runs.sweep import sweep_tick
from tai42_skeleton.operations.conversations.routes import route_registration

from .._fakes.caller_identity import gate_on_with_built_keys
from .._fakes.conversation_operations import serve_operations_manager
from .._fakes.ownership_check import every_role_reads_every_feature
from ..hooks.runs.conftest import FakeApp, all_runs, bind_fake_app, hook, record_notices
from .conftest import FakeChannel, FakeManager, _channel_route, _settle, _wire

_ADDRESS = "+15550002222"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> FakeApp:
    """The app the fired hooks run their tools on, the conversation route kind registered on the process app."""
    app = bind_fake_app(monkeypatch)
    process_app = TaiMCP(name="routes")
    process_app.ownership.register(route_registration())
    monkeypatch.setattr(instance, "_app", process_app)
    return app


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The deployment-wide notices written, with a configured feed."""
    return record_notices(monkeypatch)


async def _message(provider_message_id: str) -> str:
    message_id = await accept(
        "twilio",
        "+15550001111",
        _ADDRESS,
        _ADDRESS,
        "help",
        provider_message_id,
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    return message_id


def _serve_route(monkeypatch: pytest.MonkeyPatch, route: ConversationRoute) -> FakeManager:
    """Serve ``route`` with access control on, each key ``k-<name>`` its principal's and every role reading it."""
    gate_on_with_built_keys(monkeypatch, lambda key: key.removeprefix("k-"))
    every_role_reads_every_feature(monkeypatch)
    routes = FakeManager(route)
    _wire(monkeypatch, routes, FakeChannel())
    serve_operations_manager(monkeypatch, lambda: routes)
    return routes


async def test_a_message_in_manual_mode_fires_the_hooks_of_the_routes_readers_alone(
    conversations_env, world, hook_runs, notices, monkeypatch, caplog
):
    route = _channel_route(initial_mode="manual", target_kind="tool").model_copy(
        update={"owner": "alice", "visibility": "shared", "shared_with": ["bob"]}
    )
    routes = _serve_route(monkeypatch, route)
    manager = hook_runs.use_in_memory_manager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: manager)
    for name in ("alice", "bob", "carol"):
        await manager.register(hook(name, MANUAL_INBOUND_EVENT_TOPIC, f"{name}_tool", runs_as=f"k-{name}", owner=name))
    await manager.register(hook("failures", FAILED_TOPIC, "failed_tool", runs_as="k-alice", owner="alice"))
    caplog.set_level(logging.WARNING)

    await _message("PID1")
    await hook_runs.drain()

    assert sorted(call.name for call in world.tools.calls) == ["alice_tool", "bob_tool"]

    # The message is announced while the route is enabled; its runs' attempts come after it is disabled.
    world.tools.calls.clear()
    hook_runs.off_serving_loop()
    await _message("PID2")
    assert len(await all_runs(manager)) == 3
    await routes.rewrite_route(route.model_copy(update={"enabled": False}))
    hook_runs.back_on_serving_loop()
    await sweep_tick()
    await hook_runs.drain()

    assert [call.name for call in world.tools.calls] == ["alice_tool"]
    assert await all_runs(manager) == []
    assert notices == []
    # The fixed route rows hold no thread indexes, which the record's write warns of.
    assert {record.name for record in caplog.records} == {"tai42_skeleton.conversations.record_write"}


@pytest.mark.parametrize(("owner", "held"), [("bob", 0), ("alice", 1)])
async def test_a_hook_whose_key_is_revoked_hears_nothing_of_a_route_its_owner_does_not_read(
    owner, held, conversations_env, world, hook_runs, notices, monkeypatch
):
    route = _channel_route(initial_mode="manual", target_kind="tool").model_copy(update={"owner": "alice"})
    _serve_route(monkeypatch, route)
    manager = hook_runs.use_in_memory_manager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: manager)
    await manager.register(hook(owner, MANUAL_INBOUND_EVENT_TOPIC, runs_as="k-revoked", owner=owner))

    await _message("PID1")
    await hook_runs.drain()

    assert [run.status for run in await all_runs(manager)] == ["failed"] * held
    assert len(notices) == held
    assert world.tools.calls == []
