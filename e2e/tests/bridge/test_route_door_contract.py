"""The conversation route door contract: the four parkable-door jqs (``start_expr`` /
``cancel_expr`` / ``resume_expr`` / ``extras_expr``) plus ``reply_expr``, driven end to end over a
live route.

Each jq reads the run's currently parked interactions as ``$parked``; ``start_expr`` builds the
started run's kwargs (null starts nothing), ``resume_expr`` resumes/takes a parked interaction,
``cancel_expr`` cancels one, and ``reply_expr`` maps the run's outcome to the participant reply
(``$asks`` the caller-ask entries when the run asked, ``$turn`` the turn ids, ``.`` the finished
result).

The legs run over ``bridge``. Three run on a tool route and cover a null start (nothing runs),
``start_expr`` + ``extras_expr`` reaching the run, and ``cancel_expr`` whole-run killing a parked
run (its ``withdrawn`` terminal delivered: the park leaves the inbox and nothing is said to the
person); one creates an agent route carrying a program only a tool target takes and sees it
refused at the create.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.pending_asks import pending_ids
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.webchat import WebChatClient

from ._bridge_support import BridgeHarness

pytestmark = [
    pytest.mark.needs(
        "kind:channels:web",
        "kind:identity",
        "probe-tools",
        "setting:conversations",
        "setting:seeded-access-control",
        "store:redis",
    ),
    pytest.mark.backendless,
]


# The inbound that cancels the pending caller ask rather than answering it.
_CANCEL_WORD = "cancel"


def _out_carrying(text: str) -> Callable[[str, dict], bool]:
    return lambda event, data: event == "chat.message" and data["direction"] == "out" and text in data["text"]


async def test_tool_route_null_start_starts_nothing(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    # A tool route whose start_expr always yields null starts no run. reply_expr (`.`) WOULD map a
    # started echo's result to a reply, so the turn's silence proves nothing ran — a discriminating
    # negative, not a bare absence.
    identity = uniq("dcnull-site").replace("_", "-")
    route_name = uniq("dcnull-route").replace("_", "-")
    runs_as = uniq("dcnull-exec")
    marker = uniq("dcnull-marker")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.api().post(
        f"/api/conversations/{route_name}",
        json={
            "door": "channel:web",
            "target_kind": "tool",
            "target_name": "e2e_echo",
            "runs_as": runs_as,
            "our_identity": identity,
            "start_expr": {"content": "null"},
            "reply_expr": {"content": "."},
        },
        expect=200,
    )
    base_url = bridge.stack.origin(bridge.stack.port_b)
    web, page = await WebChatClient.open_page(base_url, identity, store_url=bridge.stack.resources.redis_url)
    assert page.status_code == 200, page.text

    sent = await web.send(marker)
    assert sent.status_code == 200, sent.text

    # The transcript settles with only the inbound — a started echo would have posted a reply.
    replay = await web.frames()
    exchange = [(d["direction"], d["text"]) for e, d in replay if e == "chat.message"]
    assert [direction for direction, _t in exchange] == ["in"], f"a null-start turn posted a reply: {exchange!r}"


async def test_agent_route_carrying_a_tool_target_only_program_is_refused(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    route_name = uniq("dcagent-route").replace("_", "-")
    runs_as = uniq("dcagent-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])

    refused = await bridge.api().request_raw(
        "POST",
        f"/api/conversations/{route_name}",
        json={
            "door": "channel:web",
            "target_kind": "agent",
            "target_name": uniq("dcagent-target"),
            "runs_as": runs_as,
            "our_identity": uniq("dcagent-site").replace("_", "-"),
            "cancel_expr": {"content": "null"},
        },
    )
    assert refused.status_code == 400, refused.text
    assert (
        f"conversation route {route_name} targets an agent; cancel_expr can only shape a tool target's turn"
        in refused.json()["error"]
    )
    await bridge.api().get(f"/api/conversations/{route_name}", expect=404)


# The extras value the tool route's ``extras_expr`` builds and the probe echoes back.
_EXTRAS_TAG = "e2e-door-extra"


async def test_tool_route_start_and_extras_expr_reach_the_run(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    # A tool route whose ``start_expr`` maps the inbound to the probe's ``marker`` kwarg and whose
    # ``extras_expr`` builds the run extras. The probe echoes both, and ``reply_expr`` reads the
    # extras tag back — so the reply proves the extras_expr result reached the run.
    identity = uniq("dcextra-site").replace("_", "-")
    route_name = uniq("dcextra-route").replace("_", "-")
    runs_as = uniq("dcextra-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.api().post(
        f"/api/conversations/{route_name}",
        json={
            "door": "channel:web",
            "target_kind": "tool",
            "target_name": "e2e_extras_probe",
            "runs_as": runs_as,
            "our_identity": identity,
            "start_expr": {"content": "{marker: .message}"},
            "extras_expr": {"content": f'{{tag: "{_EXTRAS_TAG}"}}'},
            "reply_expr": {"content": ".extras.tag"},
        },
        expect=200,
    )
    base_url = bridge.stack.origin(bridge.stack.port_b)
    web, page = await WebChatClient.open_page(base_url, identity, store_url=bridge.stack.resources.redis_url)
    assert page.status_code == 200, page.text

    sent = await web.send(uniq("dcextra-msg"))
    assert sent.status_code == 200, sent.text
    delivered = await web.frames(until=_out_carrying(_EXTRAS_TAG), deadline=30.0)
    out_texts = [d["text"] for e, d in delivered if e == "chat.message" and d["direction"] == "out"]
    assert any(_EXTRAS_TAG in t for t in out_texts), f"the extras tag did not reach the run, saw {out_texts!r}"


async def test_tool_route_cancel_expr_withdraws_a_parked_run_quietly(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    # A tool route whose target parks (capturing the door's completion binding). The first inbound
    # parks it silently; the cancel inbound's cancel_expr names $parked[0].id, killing the whole run of
    # the run — the door is delivered the run's ``withdrawn`` terminal, so nothing is said.
    from tai42_e2e import wait_absent_async, wait_for_async
    from tai42_e2e.route_reply_texts import ERROR_ANSWER_TEXT

    identity = uniq("dccancel-site").replace("_", "-")
    route_name = uniq("dccancel-route").replace("_", "-")
    runs_as = uniq("dccancel-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.api().post(
        f"/api/conversations/{route_name}",
        json={
            "door": "channel:web",
            "target_kind": "tool",
            "target_name": "e2e_tool_target_park",
            "runs_as": runs_as,
            "our_identity": identity,
            # Park a run only when nothing is parked; the cancel inbound then targets $parked.
            "start_expr": {"content": "if ($parked | length) > 0 then null else {marker: .message} end"},
            "cancel_expr": {
                "content": (
                    f'if .message == "{_CANCEL_WORD}" and ($parked | length) > 0 then $parked[0].id else null end'
                )
            },
            "reply_expr": {"content": ".result.answer"},
        },
        expect=200,
    )
    base_url = bridge.stack.origin(bridge.stack.port_b)
    web, page = await WebChatClient.open_page(base_url, identity, store_url=bridge.stack.resources.redis_url)
    assert page.status_code == 200, page.text

    # Turn 1 parks silently; the probe records the parked interaction under its marker.
    marker = uniq("dccancel-marker")
    assert (await web.send(marker)).status_code == 200
    parked = await wait_decoded_records(bridge.stack, f"tool_target_park:{marker}", deadline=20.0)
    assert len(parked) == 1, parked

    interaction_id = parked[0]["interaction_id"]

    assert interaction_id in await pending_ids(bridge.api())

    # Turn 2: cancel_expr names the parked id; the whole-run kill withdraws the park and delivers
    # the run's ``withdrawn`` terminal — the park leaves the inbox and nothing is said.
    assert (await web.send(_CANCEL_WORD)).status_code == 200

    async def _withdrawn() -> bool | None:
        return True if interaction_id not in await pending_ids(bridge.api()) else None

    await wait_for_async(_withdrawn, deadline=20.0, message="the cancelled park never left the inbox")

    async def _notices() -> list[str]:
        return [
            d["text"]
            for e, d in await web.frames()
            if e == "chat.message" and d["direction"] == "out" and ERROR_ANSWER_TEXT in d["text"]
        ]

    await wait_absent_async(_notices, window=5.0, interval=0.5, message="a withdrawn run delivered a notice")
