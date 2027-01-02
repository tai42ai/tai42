"""A shared thing over a connector its maker keeps private: what it names is used with its owner's right, link by link.

A sharee of a preset, a saved model call or an agent template reaches the connector's tools through it alone, at the
call, in a session's turn, in a job, after a reply and after a pause, and through a chain of things of several owners;
a name they type, or one a run renders, stays their own. The connection a call runs with is the sharee's: the connector
is theirs to connect for as long as a thing they may use holds one of its tools.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any

import pytest

from tai42_e2e import Infra, StackResources
from tai42_e2e.connections import connections_of, connector_directory
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.managed_mcp import ManagedHttpMcpServer
from tai42_e2e.manifests import build_model_call_stack
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.pending_asks import pending_items
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import turn_tool_call
from tai42_e2e.session_setup import INPUT_CALLS, close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach
from tai42_e2e.topology import StackConfig
from tai42_e2e.variants import Variants
from tai42_e2e_kinds.names import FAKE_KIND
from tai42_e2e_waiting import wait_for_async

from ._connector_reach_support import (
    PONG,
    Connector,
    answered,
    as_key,
    booted_reach_stack,
    connect,
    connected_connector,
    listed_tools,
    make_preset,
    refused,
    replicas,
    share,
    tools_settled,
    unknown,
    unshare,
)

pytestmark = pytest.mark.needs(
    "helper:llm",
    "kind:connectors",
    "kind:identity",
    "kind:versioning",
    "mutable",
    "probe-tools",
    "process",
    "setting:agent-kind:e2e-fake-kind",
    "setting:checkpoint:redis",
    "setting:managed-mcp-server",
    "topology:replicas",
)

_ASK = "e2e_model_call_async_ask"
_DEFER = "e2e_defer_after_reply"
_JOB = "run_tool_sync_task"
_MODEL_CALL = "model_call"
_MODEL_CALL_TIMEOUT = 60.0


# -- fixtures --------------------------------------------------------------------------------------


def _recorded_model_call(res: StackResources, variants: Variants) -> StackConfig:
    """The model-call stack with a recording monitoring backend: the deferring probe runs under a live span alone."""
    base = build_model_call_stack(res, variants)
    manifest = {**base.manifest, "monitoring_module": "tai42_e2e_fixtures.monitor_backend"}
    return replace(base, name="shared-thing-uses", manifest=manifest)


@pytest.fixture(scope="module")
def stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub, oauth_idp: OAuthIdp
) -> Iterator[TaiStack]:
    yield from booted_reach_stack(
        infra,
        tmp_path_factory.mktemp("shared-thing-uses"),
        _recorded_model_call,
        oauth_idp,
        llm_base_url=llm_stub.base_url,
    )


# -- helpers ---------------------------------------------------------------------------------------


def _asks_to_connect(connector: Connector) -> str:
    return f"you have no connection for Server {connector.name}: connect it"


async def _shared_preset(
    stack: TaiStack, maker: SeededKey, sharee: SeededKey, name: str, base_tool: str, fixed: dict[str, Any]
) -> str:
    """The preset ``name`` of ``maker`` shared with ``sharee``, listed to them on both replicas."""
    api = as_key(stack, maker)
    await make_preset(api, name, base_tool, fixed)
    await share(api, f"/api/presets/{name}", sharee)
    await tools_settled(stack, sharee, present={name})
    return name


async def _shared_agent(
    stack: TaiStack, maker: SeededKey, sharee: SeededKey, uniq: Callable[[str], str], tools: list[str]
) -> str:
    """A template of ``maker`` naming ``tools``, shared with ``sharee``, whose turns call the tool each input names."""
    api = as_key(stack, maker)
    agent = await template(api, uniq, tools=tools, kind_settings=INPUT_CALLS)
    await share(api, f"/api/agents/{agent}", sharee)
    return agent


async def _model_call(api: ApiClient, tool: str, thread: str) -> dict[str, Any]:
    """The answer of a model call whose one tool is ``tool``, on ``thread``."""
    body = {"input": {"text": "go"}, "tools": [tool], "thread": thread}
    return await api.post("/api/model-call", json=body, timeout=_MODEL_CALL_TIMEOUT)


def _calls(tool: str, **arguments: Any) -> dict[str, Any]:
    """The scripted turn that calls ``tool``."""
    return {"tool_call": {"name": tool, "arguments": arguments}}


def _last_tool_result(llm_stub: LlmStub, request: int) -> str:
    """The last tool result the scripted model was sent with its ``request``-th request."""
    messages = [message for message in llm_stub.requests[request]["messages"] if message["role"] == "tool"]
    return json.dumps(messages[-1]["content"])


async def _requests_reached(llm_stub: LlmStub, count: int) -> None:
    async def reached() -> bool:
        return len(llm_stub.requests) >= count

    await wait_for_async(reached, deadline=SESSION_DEADLINE, message=f"the model never had {count} requests")


async def _answer_question(stack: TaiStack, key: SeededKey, question: str) -> None:
    """Answer ``question``, pending for ``key``, on the replica that did not start its run."""

    async def pending() -> str | None:
        items = [item for item in await pending_items(as_key(stack, key)) if question in json.dumps(item)]
        return items[0]["interaction_id"] if items else None

    interaction_id = await wait_for_async(pending, deadline=SESSION_DEADLINE, message=f"{question!r} never pending")
    path = f"/api/interactions/{interaction_id}/answer"
    answer = await as_key(stack, key, stack.port_b).post(path, json={"answer": "go on"})
    assert answer["status"] == "answered", answer


# -- a preset's base, and the connector it makes connectable ---------------------------------------


async def test_a_sharee_uses_a_presets_base_with_a_connection_of_their_own(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    theirs = as_key(stack, sharee)
    assert connector.id not in await connector_directory(theirs)
    preset = await _shared_preset(stack, maker, sharee, uniq("saved"), connector.ping, {})

    for port in replicas(stack):
        api = as_key(stack, sharee, port)
        # What they read of the connector is what connecting it takes.
        for view in ((await connector_directory(api))[connector.id], await api.get(connector.path)):
            assert view["connectable"] is True
            assert set(view["source"]) == {"kind", "owner_display_name"}
            assert [way["id"] for way in view["ways"]] == ["connect"]
            assert "tools" not in view
            assert all("launch" not in each for each in view["sub_services"])
        assert connector.ping not in await listed_tools(stack, sharee, port)
        assert _asks_to_connect(connector) in await refused(stack, sharee, preset, port=port)

    connection = await connect(theirs, connector)

    for port in replicas(stack):
        assert await answered(stack, sharee, preset, port=port) == PONG
        # Typed by them, the base's name is asked in their own reach.
        assert unknown(connector.ping) in await refused(stack, sharee, connector.ping, port=port)
    assert [row["connection_id"] for row in await connections_of(theirs, connector.id)] == [connection]

    await unshare(as_key(stack, maker), f"/api/presets/{preset}")
    for port in replicas(stack):
        assert connector.id not in await connector_directory(as_key(stack, sharee, port))
        assert unknown(preset) in await refused(stack, sharee, preset, port=port)


async def test_a_connector_no_shared_thing_holds_is_not_connectable(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    # A name baked for a tool that dispatches by name is an argument, held by no record.
    rendered = await _shared_preset(
        stack, maker, sharee, uniq("rendered"), "run_tool", {"tool_name": connector.ping, "arguments": {}}
    )

    assert await answered(stack, maker, rendered) == PONG
    for port in replicas(stack):
        assert unknown(connector.ping) in await refused(stack, sharee, rendered, port=port)
        api = as_key(stack, sharee, port)
        assert connector.id not in await connector_directory(api)
        body = {"connector_id": connector.id, "way": "connect", "fields": {}}
        started_as = await refusal_of(api, "POST", "/api/connections/start", json=body)
        assert started_as == (404, out_of_reach("connector", connector.id))


@pytest.mark.needs("kind:backend")
async def test_a_sharees_own_thing_may_not_name_what_a_shared_one_holds(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    await _shared_preset(stack, maker, sharee, uniq("saved"), connector.ping, {})
    api, tool, name = as_key(stack, sharee), connector.ping, uniq("mine").replace("_", "-")

    preset = {"name": uniq("mine"), "base_tool": tool, "description": "a saved call", "fixed_kwargs": {}}
    hook = {"name": name, "topic": name, "target_kind": "tool", "target_name": tool, "runs_as": sharee.key_id}
    schedule = {
        "target_kind": "tool",
        "target_name": tool,
        "tool_kwargs": {},
        "cadence": {"kind": "interval", "every": 3600},
        "schedule_name": name,
        "runs_as": sharee.key_id,
    }
    agent = {"name": name, "kind": FAKE_KIND, "instructions": "Answer in one line.", "tools": [tool]}
    for path, body, refusal in (
        ("/api/presets", preset, f"base tool {tool!r} is not a registered tool"),
        ("/api/hooks", hook, f"hook tool {tool!r} is not a registered tool"),
        ("/api/schedules", schedule, f"scheduled tool {tool!r} is not a registered tool"),
        ("/api/agents", agent, f"unknown tool {tool}"),
        ("/api/sub-mcp", {"slug": name, "tools": [tool]}, f"served tool {tool!r} is not a registered tool"),
    ):
        assert await refusal_of(api, "POST", path, json=body) == (400, refusal), path


# -- a turn, a chain and a job ---------------------------------------------------------------------


async def test_a_turn_uses_its_templates_named_tool_and_a_chain_is_read_link_by_link(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    source, maker, sharee = person_key(stack, uniq), person_key(stack, uniq), person_key(stack, uniq)
    connector = await connected_connector(stack, source, uniq("own"), served)
    # The connector is its source's, the preset over it shared with the maker alone, the template with the sharee.
    preset = await _shared_preset(stack, source, maker, uniq("link"), connector.ping, {})
    agent = await _shared_agent(stack, maker, sharee, uniq, [preset])
    api = as_key(stack, sharee)
    assert unknown(preset) in await refused(stack, sharee, preset)
    assert (await connector_directory(api))[connector.id]["connectable"] is True
    await connect(api, connector)
    session_id = await opened(api, agent)

    called = await turn_tool_call(api, session_id, preset)
    assert (called["ok"], called["error"]) == (True, None), called
    assert "pong" in json.dumps(called["result"])
    # The template holds the preset alone: what the preset holds is no name of the turn's.
    beyond = await turn_tool_call(api, session_id, connector.ping)
    assert (beyond["ok"], beyond["error"]) == (False, f"tool {connector.ping} is not in the session's reach")

    await unshare(as_key(stack, source), f"/api/presets/{preset}")
    broken = await turn_tool_call(api, session_id, preset)
    assert (broken["ok"], broken["error"]) == (False, f"tool {preset} is not in the session's reach")
    assert connector.id not in await connector_directory(api)
    await close(api, session_id)


@pytest.mark.needs("kind:backend", "setting:extension:sync_task")
async def test_a_job_a_turn_queues_runs_under_the_turns_template(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    agent = await _shared_agent(stack, maker, sharee, uniq, [_JOB, connector.ping])
    api = as_key(stack, sharee)
    await connect(api, connector)
    session_id = await opened(api, agent)

    called = await turn_tool_call(api, session_id, _JOB, tool_name=connector.ping, arguments={})

    assert (called["ok"], called["error"]) == (True, None), called
    assert "pong" in json.dumps(called["result"])
    # The same job queued under no record is the sharee's own.
    job = {"tool_name": connector.ping, "arguments": {}}
    assert unknown(connector.ping) in await refused(stack, sharee, _JOB, job)
    await close(api, session_id)


# -- after the reply, and after a pause ------------------------------------------------------------


@pytest.mark.needs("kind:states")
async def test_a_call_deferred_past_the_reply_runs_under_the_saved_call_that_made_it(
    stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    key = uniq("deferred")
    recording = await make_preset(as_key(stack, maker), uniq("records"), "e2e_record", {"key": key, "value": "ran"})
    saved = await _shared_preset(stack, maker, sharee, uniq("saved_call"), _MODEL_CALL, {"tools": [_DEFER, recording]})
    assert unknown(recording) in await refused(stack, sharee, recording)
    llm_stub.reset()
    llm_stub.script(
        [
            _calls(saved, input={"text": "defer it"}),
            _calls(_DEFER, target=recording),
            {"content": "deferred"},
            {"content": "done"},
        ]
    )

    assert (await _model_call(as_key(stack, sharee), saved, uniq("thread")))["answer"] == "done"

    (record,) = await wait_decoded_records(stack, key, deadline=SESSION_DEADLINE, message="the deferred call never ran")
    assert record["value"] == "ran"


async def test_a_run_resumed_after_a_pause_uses_what_its_saved_call_holds(
    stack: TaiStack, served: ManagedHttpMcpServer, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    saved = await _shared_preset(
        stack, maker, sharee, uniq("saved_call"), _MODEL_CALL, {"tools": [_ASK, connector.ping]}
    )
    api, question = as_key(stack, sharee), uniq("question")
    await connect(api, connector)
    llm_stub.reset()
    llm_stub.script(
        [
            _calls(saved, input={"text": "ask first"}),
            _calls(_ASK, question=question, expiry_seconds=3600, on_expiry="kill"),
            _calls(connector.ping),
            {"content": "saved call's end"},
            {"content": "outer end"},
        ]
    )

    paused = await _model_call(api, saved, uniq("thread"))
    assert "pause" in paused, paused
    await _answer_question(stack, sharee, question)

    await _requests_reached(llm_stub, 5)
    assert "pong" in _last_tool_result(llm_stub, 3)
    assert "saved call's end" in _last_tool_result(llm_stub, 4)


async def test_a_run_resumed_after_a_pause_reads_its_saved_call_as_it_stands_then(
    stack: TaiStack, served: ManagedHttpMcpServer, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    saved = await _shared_preset(
        stack, maker, sharee, uniq("saved_call"), _MODEL_CALL, {"tools": [_ASK, connector.ping]}
    )
    api, question = as_key(stack, sharee), uniq("question")
    await connect(api, connector)
    llm_stub.reset()
    llm_stub.script(
        [
            _calls(saved, input={"text": "ask first"}),
            _calls(_ASK, question=question, expiry_seconds=3600, on_expiry="kill"),
            {"content": "outer went on"},
        ]
    )

    paused = await _model_call(api, saved, uniq("thread"))
    assert "pause" in paused, paused
    # The body the maker leaves holds the connector's tool no more.
    versions = f"/api/presets/{saved}/versions"
    await as_key(stack, maker).post(versions, json={"fixed_kwargs": {"tools": [_ASK]}})
    await _answer_question(stack, sharee, question)

    await _requests_reached(llm_stub, 3)
    assert unknown(connector.ping) in _last_tool_result(llm_stub, 2)
