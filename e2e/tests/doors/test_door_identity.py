"""Each door binds its declaration's acting principal, read by a tool from inside the run it started.

Over ``access_controlled_doors_stack`` (access control on) the probe ``e2e_door_context`` records
the run's acting principal and the identity it was bound as. An editor account's key acts on
every door, so the principal is the account and never the key:

- the request doors (``api:tools``, ``mcp``) bind the caller: the key that authenticated; a key
  that authenticates but from whose live policy no identity rebuilds is refused ``503`` with the
  bind's one text, and nothing runs;
- the synchronous run-tool route is the administrator's alone: the editor's key is refused ``403``
  there and nothing runs, while the administrator's un-narrowed root key is bound as that key;
- the record doors (``schedule``, ``hook``, ``trigger-link``) bind the record's ``runs_as`` key;
- the conversations family's two doors: ``api:conversations`` binds the caller, so the route it
  creates is the caller's, and ``api:conversations-messages`` binds the route's ``runs_as`` key,
  whoever sends the message; a channel's ``channel:<name>`` door binds its route's ``runs_as`` key
  too, whoever drives the inbound;
- a resume of a park deposits ``continuation`` and binds the identity the park captured, whoever
  answers; once that key is minted again the resume's bind is refused: the park ends failed, its
  continuation never runs, it leaves the inbox, and the park's subject holds a failed outcome
  carrying the bind's one text.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from psycopg.types.json import Json
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM

from tai42_e2e import wait_absent_async, wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.route_reply_texts import UNAVAILABLE_TEXT
from tai42_e2e.seeding import ROOT_KEY_ID, ROOT_OWNER_ID, SeededKey, remint_key, seed_editor_principal
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e.tool_runs import submit

from ._doors_support import SCHEDULE_INTERVAL_SECONDS, create_tool_route, record_key_expr, send_stub_inbound, slug

pytestmark = pytest.mark.needs(
    "kind:identity",
    "probe-tools",
    "setting:seeded-access-control",
    "setting:tool:e2e_door_context",
)

_PROBE = "e2e_door_context"
_PARK_PROBE = "e2e_door_context_park"

# The bind's cause once the key the park captured was minted again.
_REMINTED = "its key no longer matches the bound identity"


def _seed_acting_key(stack: TaiStack, uniq: Callable[[str], str]) -> SeededKey:
    return seed_editor_principal(
        stack.infra, stack.resources, owner_id=slug(uniq, "door-owner"), key_id=slug(uniq, "door-key")
    )


def _as(stack: TaiStack, key: SeededKey) -> ApiClient:
    return key.api(stack.base_url())


async def _observed(stack: TaiStack, key: str) -> dict[str, Any]:
    """The first context ``e2e_door_context`` recorded under ``key``."""
    return (await wait_decoded_records(stack, f"door_context:{key}"))[0]


def _assert_acted_as(observed: dict[str, Any], door: str, key: SeededKey) -> None:
    assert observed["door"] == door, observed
    assert (observed["principal"], observed["identity"]) == (key.owner_id, key.key_id), observed


async def test_the_run_tool_door_refuses_a_restricted_key_and_nothing_runs(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    record_key = uniq("api-tools-fenced")

    refused = await _as(stack, acting).request_raw(
        "POST", "/api/run-tool", json={"tool_name": _PROBE, "arguments": {"record_key": record_key}}
    )

    assert refused.status_code == 403, refused.text
    await wait_absent_async(
        lambda: _probe_records(stack, f"door_context:{record_key}"),
        window=3.0,
        message=f"the probe ran for a restricted key at the run-tool door ({record_key!r})",
    )


async def test_the_run_tool_door_binds_an_administrators_key(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    record_key = uniq("api-tools")

    answer = await stack.api().post(
        "/api/run-tool", json={"tool_name": _PROBE, "arguments": {"record_key": record_key}}
    )

    assert answer["kind"] == "result", answer
    observed = await _observed(stack, record_key)
    assert observed["door"] == "api:tools", observed
    assert (observed["principal"], observed["identity"]) == (ROOT_OWNER_ID, ROOT_KEY_ID), observed


def _store_unanchored_fingerprint(stack: TaiStack, key: SeededKey) -> None:
    """Store a non-string per-mint fingerprint on ``key``'s live policy: the key still
    authenticates, but no execution identity rebuilds from that policy."""
    res = stack.resources
    with (
        connect_stack_postgres(res) as conn,
        conn.cursor() as cur,
    ):
        cur.execute(
            "UPDATE access_control_policies SET policy_data = policy_data || %s::jsonb WHERE user_id = %s",
            (Json({KEY_FINGERPRINT_CLAIM: 0}), key.key_id),
        )
        conn.commit()


@pytest.mark.needs("store:postgres")
async def test_a_caller_whose_identity_cannot_be_rebuilt_is_refused_503_and_nothing_runs(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    _store_unanchored_fingerprint(stack, acting)
    record_key = uniq("api-tools-unbound")

    refused = await _as(stack, acting).request_raw(
        "POST", "/api/run-tool", json={"tool_name": _PROBE, "arguments": {"record_key": record_key}}
    )

    assert refused.status_code == 503, refused.text
    assert refused.json() == {
        "error": "the api:tools door's identity cannot be bound: its grants no longer carry authority"
    }, refused.text
    await wait_absent_async(
        lambda: _probe_records(stack, f"door_context:{record_key}"),
        window=3.0,
        message=f"the probe ran for a caller whose identity cannot be bound ({record_key!r})",
    )


async def test_the_mcp_door_binds_the_calling_key(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    record_key = uniq("mcp")

    async with stack.mcp(auth=acting.token) as mcp:
        result = await mcp.call_tool(_PROBE, {"record_key": record_key})

    assert not result.is_error, result
    _assert_acted_as(await _observed(stack, record_key), "mcp", acting)


@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process", "setting:extension:schedule_task")
async def test_a_schedule_fire_binds_its_runs_as_key(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    api = _as(stack, acting)
    record_key = uniq("schedule")
    schedule_name = slug(uniq, "door-schedule")
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "tool",
            "target_name": _PROBE,
            "tool_kwargs": {"record_key": record_key},
            "cadence": {"kind": "interval", "every": SCHEDULE_INTERVAL_SECONDS},
            "schedule_name": schedule_name,
            "runs_as": acting.key_id,
        },
    )
    try:
        observed = await _observed(stack, record_key)
    finally:
        await api.delete(f"/api/schedules/{schedule_name}")
    _assert_acted_as(observed, "schedule", acting)


async def _register_hook(api: ApiClient, topic: str, tool: str, record_key: str, runs_as: str) -> None:
    await api.post(
        "/api/hooks",
        json={
            "name": f"{topic}-hook",
            "topic": topic,
            "target_kind": "tool",
            "target_name": tool,
            "tool_kwargs": {"record_key": record_key},
            "runs_as": runs_as,
        },
    )


@pytest.mark.needs("store:redis")
async def test_a_hook_fire_binds_its_runs_as_key(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    topic = slug(uniq, "door-topic")
    record_key = uniq("hook")
    await _register_hook(_as(stack, acting), topic, _PROBE, record_key, acting.key_id)

    fired = await ApiClient(stack.origin()).request_raw("POST", f"/universal_webhook/{topic}", json={})

    assert fired.status_code == 200, fired.text
    _assert_acted_as(await _observed(stack, record_key), "hook", acting)


@pytest.mark.needs("store:redis")
async def test_a_trigger_link_fire_binds_its_hooks_runs_as_key(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    api = _as(stack, acting)
    topic = slug(uniq, "door-link-topic")
    record_key = uniq("trigger-link")
    await _register_hook(api, topic, _PROBE, record_key, acting.key_id)
    link = await api.post(
        "/api/hooks/trigger-links", json={"topic": topic, "ttl_seconds": None, "runs_as": acting.key_id}
    )

    fired = await ApiClient(stack.origin()).request_raw("GET", f"/trigger/{link['token']}")

    assert fired.status_code == 200, fired.text
    _assert_acted_as(await _observed(stack, record_key), "trigger-link", acting)


@pytest.mark.needs("store:redis", "setting:conversations:redis")
async def test_the_conversations_doors_bind_the_caller_and_the_routes_key(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    route_name = slug(uniq, "door-api-route")
    record_key = uniq("api-conversation")
    await create_tool_route(
        _as(stack, acting),
        route_name,
        door="api:conversations-messages",
        tool=_PROBE,
        start_expr=record_key_expr(record_key),
        reply_expr="null",
        our_identity=None,
        runs_as=acting.key_id,
    )
    route = await _as(stack, acting).get(f"/api/conversations/{route_name}")
    assert route["owner"] == acting.owner_id, route

    # The stack's root key sends the message; the turn runs as the route's key.
    await stack.api().post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("door-user"), "text": uniq("door-text")},
        expect=202,
    )

    _assert_acted_as(await _observed(stack, record_key), "api:conversations-messages", acting)


@pytest.mark.needs("store:redis", "setting:conversations:redis", "setting:tai42_e2e_fixtures.stub_channel")
async def test_a_channel_turn_binds_its_routes_key(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    route_name = slug(uniq, "door-stub-route")
    our_identity = slug(uniq, "door-stub-id")
    record_key = uniq("channel")
    await create_tool_route(
        _as(stack, acting),
        route_name,
        door="channel:stub",
        tool=_PROBE,
        start_expr=record_key_expr(record_key),
        reply_expr="null",
        our_identity=our_identity,
        runs_as=acting.key_id,
    )

    # The stack's root key drives the inbound; the turn runs as the route's key.
    await send_stub_inbound(stack, uniq, our_identity)

    _assert_acted_as(await _observed(stack, record_key), "channel:stub", acting)


async def _park(stack: TaiStack, acting: SeededKey, uniq: Callable[[str], str]) -> dict[str, Any]:
    """Park a hook's fire run as ``acting``'s key; answer the park's record."""
    topic = slug(uniq, "door-park-topic")
    record_key = uniq("park")
    await _register_hook(_as(stack, acting), topic, _PARK_PROBE, record_key, acting.key_id)
    fired = await ApiClient(stack.origin()).request_raw("POST", f"/universal_webhook/{topic}", json={})
    assert fired.status_code == 200, fired.text
    (park,) = await wait_decoded_records(stack, f"door_context_park:{record_key}")
    _assert_acted_as(park, "hook", acting)
    return park


@pytest.mark.needs("kind:interactions", "store:redis", "setting:tool:e2e_door_context_park")
async def test_a_resume_deposits_continuation_bound_as_the_park(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    park = await _park(stack, acting, uniq)

    # The park's ask is the acting key's to answer; the resume runs as the identity the park captured.
    answered = await _as(stack, acting).post(
        f"/api/interactions/{park['interaction_id']}/answer", json={"answer": uniq("door-answer")}
    )
    assert answered["status"] == "answered", answered

    (resumed,) = await wait_decoded_records(stack, f"door_context_resume:{park['interaction_id']}")
    _assert_acted_as(resumed, "continuation", acting)


def _subject(key: str) -> dict[str, str]:
    """A ``person``-kind subject a parking run and a later run on it both address."""
    return {"target_kind": "tool", "target_name": _PARK_PROBE, "kind": "person", "key": key}


async def _failed_outcome(stack: TaiStack, subject: dict[str, str]) -> dict[str, Any]:
    """The one failed waiting outcome a later run on ``subject`` lists, once it landed."""
    api = stack.api()

    async def landed() -> dict[str, Any] | None:
        run_id = await submit(api, "list_parked", {}, subject)

        async def listed() -> list[dict[str, Any]] | None:
            view = await api.get(f"/api/tool-runs/{run_id}")
            assert view["status"] != "failed", view
            return view["result"] if view["status"] == "succeeded" else None

        entries = await wait_for_async(listed, deadline=20.0, message=f"list_parked run {run_id!r} never succeeded")
        failed = [entry for entry in entries if entry["status"] == "failed"]
        assert len(failed) <= 1, entries
        return failed[0] if failed else None

    return await wait_for_async(landed, deadline=30.0, message=f"no failed outcome landed on subject {subject!r}")


@pytest.mark.needs(
    "kind:interactions",
    "kind:tool_runs",
    "store:redis",
    "setting:tool:e2e_door_context_park",
    "setting:tool:list_parked",
)
async def test_a_resume_whose_key_was_minted_again_ends_the_park_failed(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    subject = _subject(uniq("door-park-subject"))
    record_key = uniq("park-reminted")
    await submit(_as(stack, acting), _PARK_PROBE, {"record_key": record_key}, subject)
    (park,) = await wait_decoded_records(stack, f"door_context_park:{record_key}")
    _assert_acted_as(park, "api:tools", acting)
    interaction_id = park["interaction_id"]
    reminted = _as(stack, remint_key(stack.infra, stack.resources, acting))

    # The ask is read by its key's id, which the mint again keeps.
    answered = await reminted.post(f"/api/interactions/{interaction_id}/answer", json={"answer": uniq("late")})
    assert answered["status"] == "answered", answered

    async def left_the_inbox() -> bool:
        pending = await reminted.get("/api/interactions/pending")
        return interaction_id not in {item["interaction_id"] for item in pending["items"]}

    await wait_for_async(left_the_inbox, deadline=30.0, message=f"park {interaction_id!r} never left the inbox")
    failed = await _failed_outcome(stack, subject)
    assert list(failed["result"].values()) == [f"the continuation door's identity cannot be bound: {_REMINTED}"], failed
    await wait_absent_async(
        lambda: _probe_records(stack, f"door_context_resume:{interaction_id}"),
        window=3.0,
        message=f"the continuation of {interaction_id!r} ran under a key that cannot be bound",
    )


async def _probe_records(stack: TaiStack, key: str) -> list[str]:
    return stack.records(key)


@pytest.mark.needs("store:redis", "setting:conversations:redis")
async def test_a_tool_route_whose_key_cannot_be_bound_answers_unavailable_with_its_failed_turn(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = access_controlled_doors_stack
    acting = _seed_acting_key(stack, uniq)
    route_name = slug(uniq, "door-unbound-route")
    record_key = uniq("unbound-conversation")
    await create_tool_route(
        _as(stack, acting),
        route_name,
        door="api:conversations-messages",
        tool=_PROBE,
        start_expr=record_key_expr(record_key),
        reply_expr="null",
        our_identity=None,
        runs_as=acting.key_id,
    )
    # Another key of the route's owner reads the whole record once the route's own key is gone.
    _reader_id, reader_token = await mint_key_for(stack.api(), uniq, acting.owner_id)
    owner = stack.api().with_token(reader_token)
    await stack.api().delete(f"/api/auth/api-keys/{acting.key_id}")

    sent = await stack.api().post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("door-user"), "text": uniq("door-text"), "wait_seconds": 20},
        expect=200,
    )

    record = await owner.get(f"/api/conversations/{route_name}/messages/{sent['message_id']}")
    assert (record["answer_status"], record["answer"]) == ("error", UNAVAILABLE_TEXT)
    assert record["error"].startswith("turn denied: the api:conversations-messages door's identity cannot be bound")
