"""A route's model-call target: a tool target whose tool declares the run kind ``model-call``.

The route is a poll-only api route of its owner's, run as the owner's key, to :func:`e2e_model_call`, which records
what it was handed under its ``key`` and marks the turn's hand-over receipt at its write, or to a saved call over it.
The thread's missed lines are the operator's sends on the address's thread.

Cases: with no program the call is handed ``{input: {text, attachments, unseen}}`` and the address's thread, a missed
line handed once; a failure before its write, and a stop by a newer message before it on a route delivering every
message, each with three missed lines, taking the stamp back and the next turn handed the lines and the message, and a
stop after its write leaving the stamp; a saved call
baking ``thread`` keeping it, two addresses sharing it; and a route that gathers a text and then a photo into one call
with both, in order.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.session_driving import SESSION_DEADLINE, api_route, route_message, uploaded_media
from tai42_e2e.session_route_targets import api_thread_id, operator_sends, route_owner, served_attachment
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs(
    "probe-tools",
    "setting:conversations:redis",
    "store:redis",
)

_MODEL_CALL = "e2e_model_call"
# The probe's own key, where no program or saved call names another.
_DEFAULT_KEY = "e2e-model-call"
_MISSED = ("o1", "o2", "o3")


def _route_name(uniq: Callable[[str], str]) -> str:
    return uniq("model-call-route").replace("_", "-")


async def _handed(stack: TaiStack, key: str, text: str) -> dict[str, Any]:
    """What the call recorded under ``key`` for the turn on the message ``text``, once it recorded it."""

    async def recorded() -> dict[str, Any] | None:
        mine = [record for record in decoded_records(stack, key) if record["input"].get("text") == text]
        return mine[-1] if mine else None

    return await wait_for_async(recorded, deadline=SESSION_DEADLINE, message=f"the model call never ran on {text!r}")


def _lines(handed: dict[str, Any]) -> list[tuple[str, str]]:
    return [(line["role"], line["content"]) for line in handed["input"]["unseen"]]


async def _answered(api: ApiClient, route: str, message_id: str) -> dict[str, Any]:
    """The route's record of ``message_id`` once its turn has an outcome."""

    async def outcome() -> dict[str, Any] | None:
        record = await api.get(f"/api/conversations/{route}/messages/{message_id}")
        return record if record["answer_status"] is not None else None

    return await wait_for_async(outcome, deadline=SESSION_DEADLINE, message=f"{message_id} never had an outcome")


async def test_with_no_program_the_call_takes_the_default_input_and_the_address_s_thread(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    route = _route_name(uniq)
    await api_route(api, route, "tool", _MODEL_CALL, runs_as)
    user = uniq("mc-user")
    first, second, third = uniq("mc-a"), uniq("mc-b"), uniq("mc-c")

    await route_message(api, route, user, first, wait_seconds=20)
    await operator_sends(api, route, api_thread_id(route, runs_as, user), "o1")
    await route_message(api, route, user, second, wait_seconds=20)
    await route_message(api, route, user, third, wait_seconds=20)

    handed = [await _handed(ownership_stack, _DEFAULT_KEY, text) for text in (first, second, third)]
    assert handed[0]["input"] == {"text": first, "attachments": [], "unseen": []}
    assert handed[1]["input"]["unseen"] == [{"role": "assistant", "content": "o1", "attachments": []}]
    assert _lines(handed[2]) == []
    assert {call["thread"] for call in handed} == {api_thread_id(route, runs_as, user)}


def _scripted_start(key: str, ending: str, hold: str) -> str:
    """The start program: the message and its lines as the input, the message ``first`` ending as ``ending`` after
    ``hold``, every other one answered."""
    first = 'if .message == "first" then'
    return (
        f'{{input: {{text: .message, unseen: .turn.lines}}, key: "{key}", '
        f'ending: ({first} "{ending}" else "answer" end), hold: ({first} "{hold}" else "none" end), hold_seconds: 20}}'
    )


@pytest.mark.parametrize(
    ("ending", "hold", "overlap", "second_text", "stamp_stands"),
    [
        pytest.param("fail-before-write", "none", {}, "second", False, id="failed before its write"),
        pytest.param(
            "answer",
            "before-write",
            {"running": "cancel", "deliver": "all"},
            "first\n\nsecond",
            False,
            id="stopped before its write",
        ),
        pytest.param("answer", "after-write", {"running": "cancel"}, "second", True, id="stopped after its write"),
        pytest.param(
            "answer",
            "after-write",
            {"running": "cancel", "deliver": "all"},
            "second",
            True,
            id="stopped after its write, gathering",
        ),
    ],
)
async def test_the_stamp_is_taken_back_unless_the_call_s_write_was_made(
    ownership_stack: TaiStack,
    uniq: Callable[[str], str],
    ending: str,
    hold: str,
    overlap: dict[str, str],
    second_text: str,
    stamp_stands: bool,
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    key = uniq("model-call")
    route = _route_name(uniq)
    stops = hold != "none"
    await api_route(
        api,
        route,
        "tool",
        _MODEL_CALL,
        runs_as,
        start_expr={"content": _scripted_start(key, ending, hold)},
        overlap=overlap,
    )
    user = uniq("mc-user")
    await route_message(api, route, user, "zero", wait_seconds=20)
    await operator_sends(api, route, api_thread_id(route, runs_as, user), *_MISSED)

    sent = await route_message(api, route, user, "first", wait_seconds=0)
    handed_first = await _handed(ownership_stack, key, "first")
    if stops:
        await route_message(api, route, user, "second", wait_seconds=0)
    first = await _answered(api, route, sent["message_id"])
    if not stops:
        await route_message(api, route, user, "second", wait_seconds=0)
    handed_second = await _handed(ownership_stack, key, second_text)
    stamped = (await ownership_stack.api().get(f"/api/conversations/{route}/messages/{sent['message_id']}"))[
        "memory_appended"
    ]

    missed = [("assistant", text) for text in _MISSED]
    assert _lines(handed_first) == missed
    assert (stamped is not None) is stamp_stands
    if stamp_stands:
        assert _lines(handed_second) == []
    elif stops:
        assert _lines(handed_second) == missed
        assert handed_second["input"]["text"] == "first\n\nsecond"
    else:
        assert first["answer_status"] == "error"
        assert _lines(handed_second) == [*missed, ("user", "first"), ("assistant", first["answer"])]


async def test_a_saved_call_baking_thread_keeps_it_for_every_address(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    key, baked = uniq("model-call"), uniq("baked-thread")
    saved = uniq("saved_model_call")
    await api.post(
        "/api/presets",
        json={
            "name": saved,
            "base_tool": _MODEL_CALL,
            "description": "a saved model call with its own thread",
            "fixed_kwargs": {"thread": baked, "key": key},
        },
    )
    route = _route_name(uniq)
    await api_route(api, route, "tool", saved, runs_as)
    texts = {uniq("mc-user"): uniq("mc-a"), uniq("mc-user"): uniq("mc-b")}

    for user, text in texts.items():
        await route_message(api, route, user, text, wait_seconds=20)

    handed = [await _handed(ownership_stack, key, text) for text in texts.values()]
    assert [call["thread"] for call in handed] == [baked, baked]
    assert [call["input"]["text"] for call in handed] == list(texts.values())


async def test_a_route_that_gathers_hands_the_call_every_message_s_text_and_file_in_order(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    runs_as, api = route_owner(ownership_stack, uniq)
    route = _route_name(uniq)
    await api_route(api, route, "tool", _MODEL_CALL, runs_as, overlap={"deliver": "all", "settle_seconds": 2})
    user = uniq("mc-user")
    first = uniq("mc-one")
    photo = await uploaded_media(api, "photo.png", "image/png", TINY_PNG)

    await route_message(api, route, user, first, wait_seconds=0)
    await route_message(api, route, user, "[photo]", wait_seconds=0, attachments=[served_attachment("image", photo)])

    joined = f"{first}\n\n[photo]"
    handed = await _handed(ownership_stack, _DEFAULT_KEY, joined)
    assert handed["input"] == {"text": joined, "attachments": [photo], "unseen": []}
    assert not [call for call in decoded_records(ownership_stack, _DEFAULT_KEY) if call["input"].get("text") == first]
