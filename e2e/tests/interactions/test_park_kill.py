"""Killing a parked caller ask, on the subject door and through the conversation route doors.

A parked ask is torn down several ways, and every way kills the whole run — leaving no
driver state and delivering the run's single terminal to its door: a deliberate takedown (a
cancel, an erase of the run's thread, route or person) is ``withdrawn`` and says nothing to the
person; a lapsed deadline is ``failed`` and delivers the door's notice exactly once.

On the tool-runs SUBJECT door (``caller_stack``, expiry reaper pinned to 1s, deadline forced past
through the ``e2e_expire_park`` probe):

* ``test_expiry_kills_the_whole_chain`` — an unanswered ``on_expiry="kill"`` ask reaped past its
  deadline leaves nothing on the subject;
* ``test_on_expiry_resume_fires_the_continuation_instead_of_killing`` — ``on_expiry="resume"``
  fires the stored continuation with the expiry marker rather than killing;
* ``test_cancel_tears_down_the_chain`` — an explicit ``cancel_parked`` kills the chain the same way.

Through the conversation route DOORS (the bridge builders — a route parks a caller ask through the
fixture caller driver ``held_route_park``, whose state is the platform interaction store, then a
management door kills it):

* ``test_thread_delete_tears_down_a_route_parked_caller_ask`` /
  ``test_route_delete_tears_down_a_route_parked_caller_ask`` /
  ``test_person_erase_tears_down_a_route_parked_caller_ask`` — deleting the thread, the route, or
  the person the fixture-driver caller ask parked under leaves no ask on the subject and delivers
  no notice to the person;
* ``test_a_route_started_user_ask_killed_by_expiry_delivers_one_door_failed`` — a route-started
  ``to="user"`` ask reaped past its deadline delivers the run's single FAILED to the door ONCE;
* ``test_a_route_started_user_ask_lapsed_past_its_horizon_is_surfaced_once`` — the same ask under
  either ``on_expiry`` policy, its keys aged out past the retention horizon (the
  ``e2e_lapse_park`` probe) before the reaper resolved it: ``interactions_ask_expiry_abandoned``
  fires exactly once across several reaper passes, no notice reaches the person, and the stored
  continuation never fires.

Every leg's kill is in-process (the reaper and the delivery machine are plain asyncio tasks, no
backend worker), so the module is ``backendless``."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import pytest

from tai42_e2e import wait_absent_async, wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.pending_asks import pending_items
from tai42_e2e.probe_records import first_record, record_values, single_record
from tai42_e2e.route_reply_texts import ERROR_ANSWER_TEXT
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import await_result, await_status, submit
from tai42_e2e.webchat import WebChatClient

from ._caller_support import caller_ask_id, person_subject

pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("probe-tools", "topology:replicas"),
]

# How long a withdrawal leg reads the transcript after the kill returned, proving no notice arrives.
_QUIET_WINDOW_SECONDS = 5.0

# Far enough out that a route-parked ask stays pending until the kill under test resolves it — the
# expiry legs force the deadline past explicitly rather than waiting on this window.
_ROUTE_PARK_EXPIRY_SECONDS = 3600


async def _expire(stack: TaiStack, interaction_id: str) -> None:
    """Force a live park's deadline into the past so the 1s reaper resolves it next pass."""
    async with stack.mcp(port=stack.port_a) as mcp:
        await mcp.call_tool("e2e_expire_park", {"interaction_id": interaction_id})


async def _await_subject_cleared(stack: TaiStack, subj: dict[str, str], *, deadline: float = 15.0) -> None:
    """Poll until the subject holds no caller ask — the whole-run teardown is asynchronous."""

    async def _cleared() -> bool | None:
        run_id = await submit(stack.api(port=stack.port_b), "caller_list", {}, subj)
        entries = await await_result(stack.api(port=stack.port_a), run_id)
        return True if entries == [] else None

    await wait_for_async(_cleared, deadline=deadline, message="the killed caller ask never left the subject")


@pytest.mark.needs("kind:tool_runs", "kind:interactions", "setting:INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS=1")
async def test_expiry_kills_the_whole_chain(caller_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api_a = caller_stack.api(port=caller_stack.port_a)
    subj = person_subject(uniq("subject"))

    run_id = await submit(api_a, "held_run", {"marker": uniq("q")}, subj)
    await await_status(api_a, run_id, "parked")
    interaction_id = await caller_ask_id(api_a, subj)

    # Force the deadline past: under the default kill policy the reaper takes the whole run
    # down, so nothing survives on the subject.
    await _expire(caller_stack, interaction_id)
    await _await_subject_cleared(caller_stack, subj)


@pytest.mark.needs(
    "kind:tool_runs", "kind:interactions", "store:redis", "setting:INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS=1"
)
async def test_on_expiry_resume_fires_the_continuation_instead_of_killing(
    caller_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = caller_stack.api(port=caller_stack.port_a)
    subj = person_subject(uniq("subject"))

    run_id = await submit(api_a, "held_run", {"marker": uniq("q"), "on_expiry": "resume"}, subj)
    await await_status(api_a, run_id, "parked")
    interaction_id = await caller_ask_id(api_a, subj)

    # The reaper fires the stored continuation with the expiry marker rather than killing:
    # held_run_resume runs and records the drive on the probe channel.
    await _expire(caller_stack, interaction_id)

    record = await wait_for_async(
        lambda: single_record(
            caller_stack, f"held_run:{interaction_id}", more_than_one="the continuation fired more than once"
        ),
        deadline=15.0,
        message="the expired caller ask never fired its resume continuation",
    )
    # The drive ran the restored chain (held_run) — the continuation tool's own name absent.
    assert record["chain"] == ["held_run"]


@pytest.mark.needs("kind:tool_runs", "kind:interactions")
async def test_cancel_tears_down_the_chain(caller_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api_a = caller_stack.api(port=caller_stack.port_a)
    api_b = caller_stack.api(port=caller_stack.port_b)
    subj = person_subject(uniq("subject"))

    run_id = await submit(api_a, "held_run", {"marker": uniq("q")}, subj)
    await await_status(api_a, run_id, "parked")

    # A later run on the subject cancels the caller ask through the generic cancel tool: the
    # visit names the one id it tore down, and nothing survives on the subject.
    cancel_run_id = await submit(api_b, "caller_cancel", {}, subj)
    cancel_outcome = await await_result(api_a, cancel_run_id)
    assert len(cancel_outcome["cancelled"]) == 1
    await _await_subject_cleared(caller_stack, subj)


# ---- route-door kills: a caller ask parked from a conversation route, torn down by a door -------


async def _parked_interaction(stack: TaiStack, marker: str) -> str:
    """The interaction id the ``tool_target_park`` probe recorded for ``marker``, once the ask parked."""
    park = await first_record(
        stack, f"tool_target_park:{marker}", deadline=25.0, message="the route-started user ask never parked"
    )
    return park["interaction_id"]


async def _pending_by_question(api: ApiClient) -> dict[str, str]:
    """Every pending interaction ``api``'s caller lists, ``{question: interaction id}``."""
    return {item["question"]: item["interaction_id"] for item in await pending_items(api)}


async def _both_parked(api: ApiClient, own_question: str, nested_question: str) -> dict[str, str]:
    """The pending interactions by question, once the run parked on both its own and its nested ask."""

    async def parked() -> dict[str, str] | None:
        pending = await _pending_by_question(api)
        return pending if own_question in pending and nested_question in pending else None

    return await wait_for_async(parked, deadline=60.0, message="the run never parked on both asks")


def _api(stack: TaiStack, token: str) -> ApiClient:
    """The seeded-root admin client for the route-management doors."""
    return stack.api(port=stack.port_b).with_token(token)


async def _mint_key(api: ApiClient, user_id: str) -> None:
    await api.post(
        "/api/auth/api-keys", json={"user_id": user_id, "description": "e2e kill key", "scopes": ["e2e-all"]}
    )


async def _list_caller_asks_on(stack: TaiStack, token: str, subj: dict[str, str]) -> list[dict[str, Any]]:
    """Submit ``caller_list`` on ``subj`` through the tool-runs subject door and return its entries —
    the caller asks the platform interaction store still holds under the route turn's subject."""
    api = _api(stack, token)
    run_id = await submit(api, "caller_list", {}, subj)
    return await await_result(api, run_id)


async def _await_route_subject_cleared(
    stack: TaiStack, token: str, subj: dict[str, str], *, deadline: float = 20.0
) -> None:
    """Poll until the subject holds no caller ask — the whole-run teardown is asynchronous."""

    async def _cleared() -> bool | None:
        return True if await _list_caller_asks_on(stack, token, subj) == [] else None

    await wait_for_async(_cleared, deadline=deadline, message="the killed caller ask never left the subject")


def _thread_subject(park_subject: dict[str, Any]) -> dict[str, str]:
    """The tool-runs subject that addresses the route turn's THREAD candidate — the scope a later
    subject-door run reads the route-parked caller ask back on."""
    return {
        "target_kind": park_subject["target_kind"],
        "target_name": park_subject["target_name"],
        "kind": "thread",
        "key": park_subject["by_kind"]["thread"],
    }


async def _open_held_route_and_park(
    stack: TaiStack, token: str, uniq: Callable[[str], str], *, tag: str, multichannel: bool = False
) -> tuple[WebChatClient, str, dict[str, Any]]:
    """Create a web tool route onto ``held_route_park``, open its chat page, and drive one turn that
    parks a ``to="caller"`` ask silently, and wait for that turn to land. Returns the web client, the
    route name, and the park record (which carries the interaction id and the turn's subject)."""
    api = _api(stack, token)
    identity = uniq(f"{tag}-site").replace("_", "-")
    route_name = uniq(f"{tag}-route").replace("_", "-")
    runs_as = uniq(f"{tag}-exec")
    await _mint_key(api, runs_as)
    if multichannel:
        # Multichannel resolves a PERSON for the turn, so its subject carries a person candidate the
        # person-erase door addresses.
        await api.put(
            "/api/conversation-configs/tool/held_route_park",
            json={"multichannel": True, "greeting_template": None},
            expect=200,
        )
    await api.post(
        f"/api/conversations/{route_name}",
        json={
            "door": "channel:web",
            "target_kind": "tool",
            "target_name": "held_route_park",
            "runs_as": runs_as,
            "our_identity": identity,
            "start_expr": {"content": "{marker: .message}"},
            "reply_expr": {"content": ".answer"},
        },
        expect=200,
    )
    base_url = stack.origin(stack.port_b)
    web, page = await WebChatClient.open_page(base_url, identity, store_url=stack.resources.redis_url)
    assert page.status_code == 200, page.text

    marker = uniq(f"{tag}-msg")
    sent = await web.send(marker)
    assert sent.status_code == 200, sent.text

    park = await first_record(
        stack, f"held_route_park:{marker}", deadline=25.0, message="the route turn never parked a caller ask"
    )
    await _await_turn_landed(api, route_name, park["subject"]["by_kind"]["thread"])
    return web, route_name, park


async def _await_turn_landed(api: ApiClient, route_name: str, thread_id: str) -> None:
    """Wait until no record of the thread is still ``accepted``: the parked turn has landed.

    The tool records its park mid-turn, before the turn lands; a thread or person teardown refuses a
    thread whose turn is still in flight, so a teardown waits for this.
    """

    async def _landed() -> bool | None:
        transcript = await api.get(
            f"/api/conversations/{route_name}/transcript?{urlencode({'thread_id': thread_id, 'page_size': 200})}"
        )
        items = transcript["items"]
        return True if items and all(item["delivery_status"] != "accepted" for item in items) else None

    await wait_for_async(_landed, deadline=25.0, message=f"the parked turn on thread {thread_id!r} never landed")


async def _assert_door_failed_once(web: WebChatClient, *, deadline: float = 40.0) -> None:
    """Wait until the killed run's client-safe FAILED notice is delivered into the transcript, and
    assert it is delivered EXACTLY ONCE — the run's single door FAILED, never one per interaction."""
    delivered = await web.frames(
        until=lambda event, data: (
            event == "chat.message" and data["direction"] == "out" and ERROR_ANSWER_TEXT in data["text"]
        ),
        deadline=deadline,
    )
    notices = [
        data["text"]
        for event, data in delivered
        if event == "chat.message" and data["direction"] == "out" and ERROR_ANSWER_TEXT in data["text"]
    ]
    assert len(notices) == 1, f"the door FAILED must be delivered exactly once, saw {notices!r}"


async def _assert_no_door_notice(web: WebChatClient) -> None:
    """Watch the transcript for a bounded window after a withdrawal and assert no outbound message
    ever carries the client-safe error notice — a deliberate takedown says nothing to the person."""

    async def _notices() -> list[str]:
        return [
            data["text"]
            for event, data in await web.frames()
            if event == "chat.message" and data["direction"] == "out" and ERROR_ANSWER_TEXT in data["text"]
        ]

    await wait_absent_async(
        _notices, window=_QUIET_WINDOW_SECONDS, interval=0.5, message="a withdrawn run delivered a notice"
    )


@pytest.mark.needs(
    "kind:tool_runs",
    "kind:interactions",
    "kind:identity",
    "kind:channels:web",
    "store:redis",
    "setting:seeded-access-control",
    "setting:TAI_PUBLIC_BASE_URL",
    "setting:CHANNEL_WEB_SESSION_COOKIE_SECURE=false",
)
async def test_thread_delete_tears_down_a_route_parked_caller_ask(
    agent_route_park_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, token = agent_route_park_stack
    web, route_name, park = await _open_held_route_and_park(stack, token, uniq, tag="ktd")
    subj = park["subject"]
    thread_id = subj["by_kind"]["thread"]

    # Forget the thread the ask parked under: the door kills the whole run of every ask on it.
    await _api(stack, token).delete(f"/api/conversations/{route_name}/thread?{urlencode({'thread_id': thread_id})}")

    await _await_route_subject_cleared(stack, token, _thread_subject(subj))
    await _assert_no_door_notice(web)


@pytest.mark.needs(
    "kind:tool_runs",
    "kind:interactions",
    "kind:identity",
    "kind:channels:web",
    "store:redis",
    "setting:seeded-access-control",
    "setting:TAI_PUBLIC_BASE_URL",
    "setting:CHANNEL_WEB_SESSION_COOKIE_SECURE=false",
)
async def test_route_delete_tears_down_a_route_parked_caller_ask(
    agent_route_park_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, token = agent_route_park_stack
    web, route_name, park = await _open_held_route_and_park(stack, token, uniq, tag="krd")
    subj = park["subject"]

    # Delete the whole route: the door kills the whole run of every ask on each of its threads.
    await _api(stack, token).delete(f"/api/conversations/{route_name}")

    await _await_route_subject_cleared(stack, token, _thread_subject(subj))
    await _assert_no_door_notice(web)


@pytest.mark.needs(
    "kind:tool_runs",
    "kind:interactions",
    "kind:identity",
    "kind:channels:web",
    "mutable",
    "store:redis",
    "setting:seeded-access-control",
    "setting:TAI_PUBLIC_BASE_URL",
    "setting:CHANNEL_WEB_SESSION_COOKIE_SECURE=false",
)
async def test_person_erase_tears_down_a_route_parked_caller_ask(
    agent_route_park_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, token = agent_route_park_stack
    web, _route_name, park = await _open_held_route_and_park(stack, token, uniq, tag="kpe", multichannel=True)
    subj = park["subject"]
    person_id = subj["by_kind"]["person"]

    # Erase the person the ask parked under: the door kills whole runs across the aggregated thread
    # AND the person subject.
    await _api(stack, token).delete(f"/api/conversations/persons/{person_id}")

    await _await_route_subject_cleared(stack, token, _thread_subject(subj))
    await _assert_no_door_notice(web)


@pytest.mark.needs(
    "kind:tool_runs",
    "kind:interactions",
    "kind:identity",
    "kind:channels:web",
    "store:redis",
    "setting:seeded-access-control",
    "setting:TAI_PUBLIC_BASE_URL",
    "setting:CHANNEL_WEB_SESSION_COOKIE_SECURE=false",
    "setting:INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS=1",
)
async def test_a_route_started_user_ask_killed_by_expiry_delivers_one_door_failed(
    agent_route_park_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, token = agent_route_park_stack
    api = _api(stack, token)
    identity = uniq("ua-site").replace("_", "-")
    route_name = uniq("ua-route").replace("_", "-")
    runs_as = uniq("ua-exec")
    await _mint_key(api, runs_as)
    # A tool route onto the to="user" park target: the turn parks a user ask out of band under the
    # door's completion binding, then ends silently. No answer arrives — the expiry reaper (pinned
    # to 1s) kills it once its deadline is forced past, and the door's FAILED is what reaches back.
    await api.post(
        f"/api/conversations/{route_name}",
        json={
            "door": "channel:web",
            "target_kind": "tool",
            "target_name": "e2e_tool_target_park",
            "runs_as": runs_as,
            "our_identity": identity,
            "start_expr": {"content": "{marker: .message}"},
            "reply_expr": {"content": ".result.answer"},
        },
        expect=200,
    )
    base_url = stack.origin(stack.port_b)
    web, page = await WebChatClient.open_page(base_url, identity, store_url=stack.resources.redis_url)
    assert page.status_code == 200, page.text

    marker = uniq("ua-msg")
    assert (await web.send(marker)).status_code == 200

    interaction_id = await _parked_interaction(stack, marker)
    await _expire_on(stack, token, interaction_id)

    # The expiry kill delivers the run's single FAILED to the door once.
    await _assert_door_failed_once(web)


@pytest.mark.parametrize("on_expiry", ["kill", "resume"])
@pytest.mark.needs(
    "kind:tool_runs",
    "kind:interactions",
    "kind:identity",
    "kind:channels:web",
    "store:redis",
    "setting:seeded-access-control",
    "setting:TAI_PUBLIC_BASE_URL",
    "setting:CHANNEL_WEB_SESSION_COOKIE_SECURE=false",
    "setting:INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS=1",
)
async def test_a_route_started_user_ask_lapsed_past_its_horizon_is_surfaced_once(
    agent_route_park_stack: tuple[TaiStack, str], uniq: Callable[[str], str], on_expiry: str
) -> None:
    stack, token = agent_route_park_stack
    api = _api(stack, token)
    identity = uniq("lp-site").replace("_", "-")
    route_name = uniq("lp-route").replace("_", "-")
    runs_as = uniq("lp-exec")
    await _mint_key(api, runs_as)
    # A hook on the reaper's abandoned-expiry event records each event's interaction id and deadline.
    probe = uniq("lp-abandoned")
    await api.post(
        "/api/hooks",
        json={
            "name": uniq("lp-hook").replace("_", "-"),
            "topic": "interactions_ask_expiry_abandoned",
            "target_kind": "tool",
            "target_name": "e2e_record",
            "start_expr": {"content": f'{{key: "{probe}", value: (.interaction_id + "|" + .expiry_at)}}'},
            "runs_as": runs_as,
        },
    )
    await api.post(
        f"/api/conversations/{route_name}",
        json={
            "door": "channel:web",
            "target_kind": "tool",
            "target_name": "e2e_tool_target_park",
            "runs_as": runs_as,
            "our_identity": identity,
            "start_expr": {"content": f'{{marker: .message, on_expiry: "{on_expiry}"}}'},
            "reply_expr": {"content": ".result.answer"},
        },
        expect=200,
    )
    base_url = stack.origin(stack.port_b)
    web, page = await WebChatClient.open_page(base_url, identity, store_url=stack.resources.redis_url)
    assert page.status_code == 200, page.text

    marker = uniq("lp-msg")
    assert (await web.send(marker)).status_code == 200

    interaction_id = await _parked_interaction(stack, marker)
    # The park's keys age out before the reaper resolves it: no on_expiry action can run any more.
    await _lapse_on(stack, token, interaction_id)

    def _events() -> list[str]:
        return [value for value in record_values(stack, probe) if value.split("|", 1)[0] == interaction_id]

    async def _surfaced() -> list[str] | None:
        return _events() or None

    first = await wait_for_async(_surfaced, deadline=15.0, message="the lapsed park was never surfaced")
    # Several more 1s reaper passes run inside the quiet window: none surfaces the park again, no
    # door notice reaches the person, and the stored continuation never fires.
    await _assert_no_door_notice(web)
    events = _events()
    assert len(events) == 1, f"the lapse must be surfaced exactly once, saw {events!r}"
    assert events == first
    assert datetime.fromisoformat(events[0].split("|", 1)[1]) <= datetime.now(UTC)
    assert stack.records(f"tool_target_deliver:{interaction_id}") == []


async def _lapse_on(stack: TaiStack, token: str, interaction_id: str) -> None:
    """Age a live async park out past its retention horizon through the ``e2e_lapse_park`` MCP probe.

    The stack has access control ON, so the MCP edge is authenticated with the seeded root token."""
    async with stack.mcp(port=stack.port_b, auth=token) as mcp:
        await mcp.call_tool("e2e_lapse_park", {"interaction_id": interaction_id})


async def _expire_on(stack: TaiStack, token: str, interaction_id: str) -> None:
    """Force a live async park's deadline into the past through the ``e2e_expire_park`` MCP probe.

    The stack has access control ON, so the MCP edge is authenticated with the seeded root token."""
    async with stack.mcp(port=stack.port_b, auth=token) as mcp:
        await mcp.call_tool("e2e_expire_park", {"interaction_id": interaction_id})
