"""A name a record holds, read at each use as what stands under it then: a deleted thing's name says so, a name whose
holder stands and binds nothing is unknown, and a name somebody types is unknown whatever became of it.

Each case holds one served name in a preset, an agent template, a hook and a schedule, then takes away what serves it:
the connector, the preset, the manifest's entry, or the server alone. The last ones hold a name in an argument of an
extension's branch, and share what holds it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any

import pytest

from tai42_e2e import Infra, StackResources
from tai42_e2e.hook_runs_index import failed_run
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.managed_mcp import ManagedHttpMcpServer
from tai42_e2e.manifests import PROBE_TOOLS_TITLE, build_ownership_stack
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.principals import remove_principal
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_log import event, event_names, turn_tool_call
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import INPUT_CALLS, close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import BIND_DEADLINE
from tai42_e2e.topology import StackConfig
from tai42_e2e.variants import Variants
from tai42_e2e.waiting import wait_for_async

from ._connector_reach_support import (
    PONG,
    SCHEDULABLE,
    answered,
    as_key,
    booted_reach_stack,
    connected_connector,
    gone,
    make_preset,
    refused,
    replicas,
    schedulable,
    share,
    tools_settled,
    unknown,
)

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "kind:identity",
    "kind:versioning",
    "mutable",
    "probe-tools",
    "process",
    "setting:agent-kind:e2e-fake-kind",
    "setting:managed-mcp-server",
    "topology:replicas",
)

_EXTENSION = "prometheus_metrics"
_FIRING_CADENCE = {"kind": "interval", "every": 2}
_FIRE_DEADLINE = 60.0
_MODULE = "tai42_toolbox.tools.generate_uuid"
_MODULE_TOOL = "generate_uuid"
_RELOAD_TIMEOUT = 60.0


# -- fixtures --------------------------------------------------------------------------------------


def _chained_echo(res: StackResources, variants: Variants) -> StackConfig:
    """The ownership stack whose ``e2e_echo`` has a ``chain`` branch beside its others."""
    base = build_ownership_stack(res, variants)
    tools = []
    for entry in base.manifest["tools"]:
        if entry.get("title") == PROBE_TOOLS_TITLE:
            extensions = entry["extensions"]
            entry = {**entry, "extensions": {**extensions, "e2e_echo": [*extensions["e2e_echo"], ["chain"]]}}
        tools.append(entry)
    modules = [*base.manifest["extensions_modules"], "tai42_toolbox.extensions.chain"]
    manifest = {**base.manifest, "extensions_modules": modules, "tools": tools}
    return replace(base, name="held-names", manifest=manifest)


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_idp: OAuthIdp) -> Iterator[TaiStack]:
    yield from booted_reach_stack(infra, tmp_path_factory.mktemp("held-names"), _chained_echo, oauth_idp)


# -- helpers ---------------------------------------------------------------------------------------


async def _hook(stack: TaiStack, holder: SeededKey, uniq: Callable[[str], str], target: str) -> str:
    """A hook of ``holder``'s whose target is ``target``; its topic."""
    topic = uniq("held-hook").replace("_", "-")
    body = {
        "name": topic,
        "topic": topic,
        "target_kind": "tool",
        "target_name": target,
        "tool_kwargs": {},
        "runs_as": holder.key_id,
    }
    await as_key(stack, holder).post("/api/hooks", json=body)
    return topic


async def _hook_failure(stack: TaiStack, api: ApiClient, topic: str) -> str:
    """The error the hook run a webhook on ``topic`` starts is held as failed with."""
    fired = await ApiClient(stack.origin()).request_raw("POST", f"/universal_webhook/{topic}", json={})
    assert fired.status_code == 200, fired.text
    return str((await failed_run(api, topic))["last_error"])


async def _schedule(stack: TaiStack, holder: SeededKey, uniq: Callable[[str], str], target: str) -> str:
    """A schedule of ``holder``'s that fires ``target`` within a case; its name."""
    name = uniq("held-schedule").replace("_", "-")
    body = {
        "target_kind": "tool",
        "target_name": target,
        "tool_kwargs": {},
        "cadence": _FIRING_CADENCE,
        "schedule_name": name,
        "runs_as": holder.key_id,
    }
    await as_key(stack, holder).post("/api/schedules", json=body)
    return name


async def _schedule_failed_with(api: ApiClient, name: str, words: str) -> None:
    """Wait until the row of the schedule ``name`` records an error saying ``words``."""

    async def recorded() -> bool:
        (row,) = [row for row in await api.get("/api/schedules") if row["name"] == name]
        return row["error"] is not None and words in row["error"]["message"]

    await wait_for_async(recorded, deadline=_FIRE_DEADLINE, message=f"schedule {name} never recorded {words!r}")


async def _turn_refused(api: ApiClient, session_id: str, words: str) -> None:
    """The next turn of the session, which has had none, is refused at its start with ``words``; the session stands."""
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "{}"})
    refusal = await event(api, session_id, "error")
    assert (refusal["turn"], refusal["data"]) == (0, {"code": "held_name_gone", "message": words})
    assert (await state(api, session_id, "idle"))["usage"]["turns"] == 0
    assert "turn.started" not in await event_names(api, session_id)


async def _conflicted_for(stack: TaiStack, owner: SeededKey, preset: str, reason: str | None) -> None:
    """Wait until each replica reads ``preset`` as conflicted for ``reason``, or as bound where it is ``None``."""
    for port in replicas(stack):
        api = as_key(stack, owner, port)

        async def settled(api: ApiClient = api) -> bool:
            view = await api.get(f"/api/presets/{preset}")
            return (view["conflicted"], view["conflicted_reason"]) == (reason is not None, reason)

        await wait_for_async(
            settled, deadline=BIND_DEADLINE, message=f"port {port} never read {preset} conflicted for {reason!r}"
        )


async def _typed_is_unknown(stack: TaiStack, key: SeededKey, tool: str) -> None:
    for port in replicas(stack):
        assert unknown(tool) in await refused(stack, key, tool, port=port)


async def _rebuilt(admin: ApiClient) -> None:
    """Every worker built anew from the manifest."""
    await admin.post("/api/fleet/reload-config", json={"targets": None}, timeout=_RELOAD_TIMEOUT)


def _module_entry(title: str) -> dict[str, Any]:
    return {"entries": [{"title": title, "module": _MODULE, "include": [_MODULE_TOOL]}]}


# -- under a deleted thing -------------------------------------------------------------------------


# Its uses wait for a fire of a schedule and for a session's turns.
@pytest.mark.timeout(300)
@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process", "setting:extension:schedule_task")
async def test_a_deleted_connectors_tool_reads_deleted_wherever_a_record_holds_it(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker = person_key(stack, uniq)
    api = as_key(stack, maker)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    tool = connector.ping
    await schedulable(stack, maker, connector)
    preset = await make_preset(api, uniq("saved"), tool, {})
    agent = await template(api, uniq, tools=[tool], kind_settings=INPUT_CALLS)
    before = await opened(api, agent)
    topic = await _hook(stack, maker, uniq, tool)
    schedule = await _schedule(stack, maker, uniq, tool)
    try:
        await api.delete(connector.path)
        await tools_settled(stack, maker, absent={tool, preset})

        await _conflicted_for(stack, maker, preset, gone(tool))
        assert gone(tool) in await _hook_failure(stack, api, topic)
        await _schedule_failed_with(api, schedule, gone(tool))
        # A session open since before the delete and one opened after it.
        for session_id in (before, await opened(api, agent)):
            await _turn_refused(api, session_id, gone(tool))
            await close(api, session_id)
        await _typed_is_unknown(stack, maker, tool)
        await _typed_is_unknown(stack, maker, preset)
    finally:
        await api.delete(f"/api/schedules/{schedule}")


# Its uses wait for a fire of a schedule and for a session's turn.
@pytest.mark.timeout(300)
@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process", "setting:extension:schedule_task")
async def test_a_preset_deleted_with_its_owners_account_reads_deleted_in_another_persons_records(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    leaving, holder = person_key(stack, uniq), person_key(stack, uniq)
    preset = await make_preset(
        as_key(stack, leaving), uniq("saved"), "e2e_echo", {"payload": "said"}, extensions=SCHEDULABLE
    )
    await share(as_key(stack, leaving), f"/api/presets/{preset}", holder)
    await tools_settled(stack, holder, present={preset})
    api = as_key(stack, holder)
    agent = await template(api, uniq, tools=[preset], kind_settings=INPUT_CALLS)
    session_id = await opened(api, agent)
    topic = await _hook(stack, holder, uniq, preset)
    schedule = await _schedule(stack, holder, uniq, preset)
    try:
        await remove_principal(stack.api(), leaving.owner_id, owned="delete")
        await tools_settled(stack, holder, absent={preset})

        assert gone(preset) in await _hook_failure(stack, api, topic)
        await _schedule_failed_with(api, schedule, gone(preset))
        await _turn_refused(api, session_id, gone(preset))
        await close(api, session_id)
        await _typed_is_unknown(stack, holder, preset)
    finally:
        await api.delete(f"/api/schedules/{schedule}")


# Three manifest writes, each taken up by both replicas.
@pytest.mark.timeout(300)
async def test_a_tool_that_left_the_manifest_reads_deleted_until_an_entry_brings_it_back(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    holder, admin, title = person_key(stack, uniq), stack.api(), uniq("module")
    api = as_key(stack, holder)
    await admin.post("/api/tools-config/entries", json=_module_entry(title))
    await tools_settled(stack, holder, present={_MODULE_TOOL})
    preset = await make_preset(api, uniq("saved"), _MODULE_TOOL, {})
    agent = await template(api, uniq, tools=[_MODULE_TOOL], kind_settings=INPUT_CALLS)
    topic = await _hook(stack, holder, uniq, _MODULE_TOOL)

    await admin.delete(f"/api/tools-config/entries/{title}")
    await tools_settled(stack, holder, absent={_MODULE_TOOL, preset})

    await _conflicted_for(stack, holder, preset, gone(_MODULE_TOOL))
    assert gone(_MODULE_TOOL) in await _hook_failure(stack, api, topic)
    session_id = await opened(api, agent)
    await _turn_refused(api, session_id, gone(_MODULE_TOOL))
    await close(api, session_id)
    await _typed_is_unknown(stack, holder, _MODULE_TOOL)

    await admin.post("/api/tools-config/entries", json=_module_entry(title))
    try:
        await tools_settled(stack, holder, present={_MODULE_TOOL, preset})
        await _conflicted_for(stack, holder, preset, None)
        session_id = await opened(api, agent)
        called = await turn_tool_call(api, session_id, _MODULE_TOOL)
        assert (called["ok"], called["error"]) == (True, None), called
        await close(api, session_id)
    finally:
        await admin.delete(f"/api/tools-config/entries/{title}")


# -- under a holder that stands --------------------------------------------------------------------


# Two rebuilds of both replicas, and a turn on each side of the second.
@pytest.mark.timeout(300)
async def test_a_name_whose_entrys_server_is_down_is_unknown_and_bound_again_when_it_answers(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    holder, admin, title = person_key(stack, uniq), stack.api(), uniq("entry")
    api, tool = as_key(stack, holder), f"{title}__ping"
    await served.wait_serving()
    entry = {"title": title, "config": {"url": served.url}}
    await admin.post("/api/mcp-config/entries", json={"entries": [entry]})
    try:
        await tools_settled(stack, holder, present={tool})
        preset = await make_preset(api, uniq("pre"), tool, {}, extensions=[[_EXTENSION]])
        branch = f"{preset}_{_EXTENSION}"
        names = {tool, preset, branch}
        await tools_settled(stack, holder, present=names)
        # The entry's tool, the preset over it and the preset's branch, each held by a hook and by one template.
        topics = {name: await _hook(stack, holder, uniq, name) for name in sorted(names)}
        agent = await template(api, uniq, tools=sorted(names), kind_settings=INPUT_CALLS)

        served.kill()
        await _rebuilt(admin)
        await tools_settled(stack, holder, absent=names)

        await _conflicted_for(stack, holder, preset, f"its base tool {tool!r} is not a registered tool")
        for name, topic in topics.items():
            assert unknown(name) in await _hook_failure(stack, api, topic), name
            await _typed_is_unknown(stack, holder, name)
        session_id = await opened(api, agent)
        for name in sorted(names):
            called = await turn_tool_call(api, session_id, name)
            assert (called["ok"], called["error"]) == (False, f"tool {name} is not in the session's reach")
        await close(api, session_id)

        served.start()
        await served.wait_serving()
        await _rebuilt(admin)
        await tools_settled(stack, holder, present=names)

        await _conflicted_for(stack, holder, preset, None)
        for port in replicas(stack):
            assert await answered(stack, holder, preset, port=port) == PONG
        session_id = await opened(api, agent)
        called = await turn_tool_call(api, session_id, tool)
        assert (called["ok"], called["error"]) == (True, None), called
        await close(api, session_id)
    finally:
        await admin.delete(f"/api/mcp-config/entries/{title}")


# A rebuild of both replicas, and calls to a server that answers nothing.
@pytest.mark.timeout(300)
async def test_a_connectors_tool_stays_bound_from_its_kept_listing_while_its_server_is_down(
    stack: TaiStack, served: ManagedHttpMcpServer, uniq: Callable[[str], str]
) -> None:
    maker = person_key(stack, uniq)
    api = as_key(stack, maker)
    connector = await connected_connector(stack, maker, uniq("own"), served)
    tool = connector.ping
    preset = await make_preset(api, uniq("saved"), tool, {})

    served.kill()
    await _rebuilt(stack.api())
    await tools_settled(stack, maker, present={tool, preset})

    await _conflicted_for(stack, maker, preset, None)
    for name in (tool, preset):
        text = await refused(stack, maker, name)
        # The call reached the server's own failure: the name is neither unknown nor deleted.
        assert unknown(tool) not in text, text
        assert gone(tool) not in text, text

    served.start()
    await served.wait_serving()
    for port in replicas(stack):
        assert await answered(stack, maker, preset, port=port) == PONG


# -- in an argument of a branch --------------------------------------------------------------------


@pytest.mark.needs("setting:extension:chain", "setting:extension:batch", "setting:extension:prometheus_metrics")
@pytest.mark.parametrize(
    ("layers", "arguments", "answer"),
    [
        pytest.param((), "{payload: .}", "said", id="the-preset"),
        # The batch calls the layer beneath it by name, once per item the expression makes.
        pytest.param(
            (_EXTENSION, "batch"), "{params: [{payload: .}, {payload: .}]}", ["said", "said"], id="its-batched-branch"
        ),
    ],
)
async def test_a_shared_chain_runs_its_owners_private_next_tool_for_a_sharee_who_may_not_type_it(
    stack: TaiStack, uniq: Callable[[str], str], layers: tuple[str, ...], arguments: str, answer: Any
) -> None:
    maker, sharee = person_key(stack, uniq), person_key(stack, uniq)
    api = as_key(stack, maker)
    private = await make_preset(api, uniq("mine"), "e2e_echo", {}, extensions=[list(layers)] if layers else [])
    # The preset, then each branch on the way to the one the chain names.
    held = ["_".join((private, *layers[:count])) for count in range(len(layers) + 1)]
    await tools_settled(stack, maker, present={private, held[-1]})
    fixed = {"jq_expression": {"content": arguments}, "next_tool_name": held[-1]}
    chained = await make_preset(api, uniq("chained"), "e2e_echo_chain", fixed)
    await share(api, f"/api/presets/{chained}", sharee)
    await tools_settled(stack, sharee, present={chained}, absent=set(held))

    for port in replicas(stack):
        for caller in (maker, sharee):
            assert await answered(stack, caller, chained, {"payload": "said"}, port=port) == answer
    for name in held:
        await _typed_is_unknown(stack, sharee, name)
