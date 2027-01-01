"""A route's start program on a session's turn, between the thread's read and the state binding.

Driven through :class:`RouteTurns` as the session's holder drives it, over the real record store on the faked Redis and
a neutral states facet, on an agent- and on a session-targeted route alike. The start program reads the document a tool
target's turn is dispatched from, its ``params`` read from the route's record of the message, and builds the whole
input ``{text, attachments, unseen}``: the lines it leaves out are handed neither then nor later, the media it adds are
admitted to the input, and the binding then reads and writes what it built. Its null builds no input; its failure, and
every input of another shape, is the program's failure. Its payload tells no file's conversion: none is made at the
opening, and a result that stands is not shown. A program is one jq evaluation, and the reply window and the parked
questions are read only where one is set.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.channels import ReplyWindow
from tai42_contract.conversations import ConversationRoute, ConversationTargetKind, OverlapPolicy
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, MediaItem, MediaKind
from tai42_contract.media_formats import ConversionLine
from tai42_contract.states import StateInjection
from tai42_contract.template import TemplatedText
from tai42_kit.interactions import door_contract
from tai42_kit.interactions.start_program import StartProgramError

from tai42_skeleton.conversations import route_turn as route_turn_module
from tai42_skeleton.conversations.media_meta import ConversionOutcome, InboundMediaMetaStore, OutcomeWrite
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.route_turn import RouteTurns
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine

from .._fakes.jq_owner_views import serve_broken_library, serve_owner_views
from .conftest import FakeChannel, media_meta_on_fakeredis, opened_route_turn, put_media_meta
from .session_route_wiring import (
    SESSION,
    MediaAdmission,
    admitting,
    alice_s_upload,
    client_message,
    delivered_message,
    operator_line,
    operator_send,
    recorded_settles,
    said,
    serve_media,
    session_reply,
    session_route,
    started_message,
    state_binding,
    stored_record,
    turn_opening,
    wire_session_route,
)
from .thread_records import THREAD, THREAD_BASE_EPOCH, seed


@pytest.fixture(params=["agent", "session"])
def target_kind(request) -> str:
    """The route's target kind: every case holds on an agent- and on a session-targeted route."""
    return request.param


# Stored media ids, each the 43 characters the platform mints.
X1, X2, X3, OWN = (f"{name}{'a' * (43 - len(name))}" for name in ("x1", "x2", "x3", "own-1"))


def _program_route(target_kind: ConversationTargetKind, start: str) -> ConversationRoute:
    return session_route(target_kind).model_copy(update={"start_expr": TemplatedText(content=start)})


async def test_the_start_program_builds_the_whole_input_the_turn_is_handed(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    start = (
        '{text: "built: \\(.message) after \\(.turn.unseen.entries | length)", '
        f'attachments: ["{MEDIA_ROUTE_PREFIX}{X1}", "{X2}", "{OWN}"], '
        f'unseen: [{{role: "user", content: "kept", attachments: ["{MEDIA_ROUTE_PREFIX}{X3}"]}}]}}'
    )
    wire_session_route(monkeypatch, _program_route(target_kind, start))
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        operator_send("o1", THREAD_BASE_EPOCH + 1),
        delivered_message("m1", THREAD_BASE_EPOCH + 2),
    )
    admitted = MediaAdmission(monkeypatch)

    opening = admitting(turn_opening("m1", "hi"), admitted)
    opening = replace(opening, body=opening.body.model_copy(update={"attachments": [X2]}))
    opened = await opened_route_turn(opening)

    assert opened.input == ShapedInput(
        text="built: hi after 1",
        attachments=[X1, X2, OWN],
        unseen=[ShapedLine(role="user", content="kept", attachments=[X3])],
    )
    assert opened.shaped == opened.input
    assert opened.binding is None
    assert admitted.calls == [[X1, OWN, X3]]


async def test_a_line_the_start_program_left_out_is_handed_neither_then_nor_later(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, _program_route(target_kind, "{text: .message, unseen: []}"))
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        operator_send("o1", THREAD_BASE_EPOCH + 1),
        delivered_message("m1", THREAD_BASE_EPOCH + 2),
    )

    opened = await opened_route_turn(turn_opening("m1", "hi"))
    await opened.hand()
    await seed(delivered_message("m2", THREAD_BASE_EPOCH + 3))
    later = await opened_route_turn(turn_opening("m2", "next"))

    assert opened.input == ShapedInput(text="hi")
    record = await stored_record("m1")
    assert record.memory_appended is not None
    assert record.memory_appended.lines == {"o1": ["assistant"]}
    assert said(later.input.unseen) == []


async def test_the_start_program_reads_the_message_s_params_from_the_route_s_record(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, _program_route(target_kind, '{text: "\\(.message) for \\(.params.ref)"}'))
    await seed(delivered_message("m1", THREAD_BASE_EPOCH, inbound_params={"ref": "R-7"}))

    opened = await opened_route_turn(turn_opening("m1", "hi"))

    assert opened.input == ShapedInput(text="hi for R-7")


async def test_the_binding_reads_and_writes_the_input_the_start_program_built(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    injection = '"\\(.note): \\($input.text)"'
    states = wire_session_route(
        monkeypatch,
        _program_route(target_kind, '{text: "built \\(.message)"}'),
        binding=state_binding(input_injections=[StateInjection(jq=TemplatedText(content=injection), into="text")]),
    )
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))

    opened = await opened_route_turn(turn_opening("m1", "hi"))

    assert opened.input == ShapedInput(text="n1: built hi")
    assert opened.shaped == opened.input
    ((_, subject),) = states.read_calls
    assert (subject.kind, subject.key) == ("thread", THREAD)


class _Reads:
    """The reply window and parked questions reads a turn's opening makes, and its programs' jq evaluations."""

    def __init__(self, monkeypatch) -> None:
        self.windows = 0
        self.parked = 0
        self.evaluations = 0
        window = route_turn_module.read_turn_reply_window
        parked = route_turn_module.list_parked_for
        evaluate = route_turn_module.evaluate_start_program

        async def counted_evaluate(*args: Any) -> Any:
            self.evaluations += 1
            return await evaluate(*args)

        async def counted_window(*args: Any) -> Any:
            self.windows += 1
            return await window(*args)

        async def counted_parked(*args: Any) -> Any:
            self.parked += 1
            return await parked(*args)

        monkeypatch.setattr(route_turn_module, "read_turn_reply_window", counted_window)
        monkeypatch.setattr(route_turn_module, "list_parked_for", counted_parked)
        monkeypatch.setattr(route_turn_module, "evaluate_start_program", counted_evaluate)


class _WindowOfOneAccount(FakeChannel):
    """A channel whose reply window is open for the account ``+15550001111`` alone."""

    async def reply_window(self, *, recipient: str, sender_identity: str | None = None) -> ReplyWindow:
        if sender_identity == "+15550001111":
            return ReplyWindow(state="open", closes_at=datetime(2030, 1, 1, tzinfo=UTC))
        return ReplyWindow(state="closed", closes_at=None)


async def test_the_reply_window_is_the_one_of_the_account_the_route_answers_for_when_the_turn_opens(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    route = _program_route(target_kind, "{text: .turn.reply_window.state}")
    # The message was accepted on the account the route has since moved from.
    moved = route.model_copy(update={"our_identity": "+15550009999"})
    wire_session_route(monkeypatch, moved, channel=_WindowOfOneAccount())
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))

    opened = await opened_route_turn(turn_opening("m1", "hi"))

    assert opened.input.text == "closed"


@pytest.mark.parametrize(("start", "reads"), [(None, 0), ('{text: "\\($parked | length)"}', 1)])
async def test_a_program_is_one_jq_evaluation_and_the_reply_window_and_parked_questions_read_only_where_one_is_set(
    conversations_env, monkeypatch, target_kind, start, reads
):
    conversations_env.seed_route("line")
    route = session_route(target_kind) if start is None else _program_route(target_kind, start)
    wire_session_route(monkeypatch, route)
    counted = _Reads(monkeypatch)
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))

    opened = await opened_route_turn(turn_opening("m1", "hi"))

    assert (counted.windows, counted.parked, counted.evaluations) == (reads, reads, reads)
    assert opened.input.text == ("hi" if start is None else "0")
    assert opened.shaped == (None if start is None else opened.input)


async def test_a_start_program_s_null_builds_no_input_and_hands_nothing(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, _program_route(target_kind, "null"))
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        operator_send("o1", THREAD_BASE_EPOCH + 1),
        delivered_message("m1", THREAD_BASE_EPOCH + 2),
    )

    assert await RouteTurns().open(turn_opening("m1", "hi")) is None
    record = await stored_record("m1")
    assert (record.target_action, record.memory_appended) == ("none", None)


@pytest.mark.parametrize(
    ("start", "match"),
    [
        pytest.param(".message | error", "start_expr error", id="a failure"),
        pytest.param('"a text"', "start_expr error", id="no object"),
        pytest.param("{text: 7}", "of another shape", id="text not a string"),
        pytest.param('{text: "x", context: 1}', "of another shape", id="another member"),
        pytest.param('{text: "x", unseen: [{role: "user"}]}', "of another shape", id="a line of another shape"),
        pytest.param("{attachments: [7]}", "of another shape", id="an attachment no media id"),
        pytest.param("{}", "empty input", id="neither a text nor an attachment"),
        pytest.param("{text: null, attachments: []}", "empty input", id="a null text and no attachment"),
    ],
)
async def test_a_start_program_s_failure_and_every_input_of_another_shape_fail_the_opening(
    conversations_env, monkeypatch, target_kind, start, match
):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, _program_route(target_kind, start))
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))

    with pytest.raises(StartProgramError, match=match):
        await RouteTurns().open(turn_opening("m1", "hi"))
    assert (await stored_record("m1")).target_action == "none"


async def test_the_start_program_composes_in_the_route_owner_s_view(conversations_env, monkeypatch, target_kind):
    serve_owner_views(svc='def marked: "marked " + .;')
    conversations_env.seed_route("line")
    route = _program_route(target_kind, "{text: (.message | marked)}")
    wire_session_route(monkeypatch, route)
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))

    assert (await opened_route_turn(turn_opening("m1", "hi"))).input == ShapedInput(text="marked hi")

    wire_session_route(monkeypatch, route.model_copy(update={"owner": "bob"}))
    with pytest.raises(StartProgramError, match="marked/0 is not defined"):
        await RouteTurns().open(turn_opening("m1", "hi"))


async def test_a_library_that_does_not_build_is_the_start_program_s_failure(
    conversations_env, monkeypatch, target_kind
):
    serve_broken_library()
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, _program_route(target_kind, "{text: .message}"))
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))

    with pytest.raises(StartProgramError, match=r"^start_expr error: jq library defs call each other in a cycle"):
        await RouteTurns().open(turn_opening("m1", "hi"))


async def test_a_store_failure_while_the_start_program_renders_fails_the_opening_as_itself(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, _program_route(target_kind, "{text: .message}"))
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))
    outage = ConnectionError("the store is unreachable")

    async def unreachable(text: TemplatedText, locale: str | None = None) -> str:
        raise outage

    monkeypatch.setattr(door_contract, "render_templated_text", unreachable)

    with pytest.raises(ConnectionError) as raised:
        await RouteTurns().open(turn_opening("m1", "hi"))
    assert raised.value is outage
    assert (await stored_record("m1")).target_action == "none"


async def test_a_media_the_input_act_refuses_fails_the_opening(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, _program_route(target_kind, f'{{text: "see", attachments: ["{X1}"]}}'))
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))
    admitted = MediaAdmission(monkeypatch, held=False)

    with pytest.raises(StartProgramError, match="is unknown, expired or not yours"):
        await RouteTurns().open(admitting(turn_opening("m1", "hi"), admitted))
    assert admitted.calls == [[X1]]


@pytest.mark.parametrize(
    ("start", "params"),
    [
        pytest.param(f'{{text: .message, attachments: ["{OWN}"]}}', {}, id="in its attachments"),
        pytest.param("{text: .message, attachments: [.params.file]}", {"file": OWN}, id="from the message's params"),
        pytest.param(
            f'{{text: .message, unseen: [{{role: "user", content: "c", attachments: ["{OWN}"]}}]}}',
            {},
            id="in a line of unseen",
        ),
    ],
)
async def test_the_principal_s_pending_upload_the_start_program_adds_fails_the_opening_and_is_left_as_it_was(
    conversations_env, monkeypatch, target_kind, start, params
):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, _program_route(target_kind, start))
    await seed(delivered_message("m1", THREAD_BASE_EPOCH, inbound_params=params))

    async with media_meta_on_fakeredis(monkeypatch):
        store = InboundMediaMetaStore(ConversationsSettings())
        horizon = await alice_s_upload(store, OWN)
        serve_media(monkeypatch, store)
        with pytest.raises(StartProgramError, match=f"does not take: media {OWN} is a pending upload no record holds"):
            await RouteTurns().open(turn_opening("m1", "hi"))
        meta = await store.get(OWN)
        assert meta is not None
        assert (meta.pending, meta.claims, await store.score(OWN)) == (True, (), horizon)


async def test_the_message_s_own_media_named_by_its_served_reference_need_no_admission(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    wire_session_route(
        monkeypatch, _program_route(target_kind, "{text: .message, attachments: (.attachments | map(.url))}")
    )
    photo = MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{X1}")
    await seed(delivered_message("m1", THREAD_BASE_EPOCH, inbound_attachments=[photo]))
    opening = turn_opening("m1", "hi")

    opened = await opened_route_turn(replace(opening, body=opening.body.model_copy(update={"attachments": [X1]})))

    assert opened.input == ShapedInput(text="hi", attachments=[X1])


async def test_a_text_then_a_photo_gathered_into_one_turn_are_both_in_the_program_s_payload_in_order(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    start = (
        '{text: "\\(.message): \\(.messages | map(.id) | join(","))", '
        "attachments: (.attachments | map(.url)), unseen: .turn.lines}"
    )
    route = _program_route(target_kind, start).model_copy(update={"overlap": OverlapPolicy(deliver="all")})
    wire_session_route(monkeypatch, route)
    photo = MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{X1}")
    merged = client_message("m2", THREAD_BASE_EPOCH + 1, target=None).model_copy(
        update={
            "inbound_text": "[photo]",
            "inbound_attachments": [photo],
            "delivery_status": DeliveryStatus.MERGED,
            "successor_id": "m1",
        }
    )
    await seed(delivered_message("m1", THREAD_BASE_EPOCH), merged)
    opening = turn_opening("m1", "one")

    opened = await opened_route_turn(replace(opening, body=opening.body.model_copy(update={"attachments": [X1]})))

    assert opened.input == ShapedInput(text="one: m1,m2", attachments=[X1])


async def test_a_missed_line_s_files_reach_the_program_in_turn_lines_and_the_default_input_by_media_id(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    photo = MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{X1}")
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        client_message("m1", THREAD_BASE_EPOCH + 1, status="error", target=None, inbound_attachments=[photo]),
    )
    await seed(delivered_message("m2", THREAD_BASE_EPOCH + 2))
    line = ShapedLine(role="user", content="text m1", attachments=[X1])

    async with media_meta_on_fakeredis(monkeypatch):
        store = InboundMediaMetaStore(ConversationsSettings())
        await put_media_meta(store, X1, pending=False, bound_record_id="m1", expiry_at=time.time() + 1000)
        wire_session_route(monkeypatch, session_route(target_kind))
        default = await opened_route_turn(turn_opening("m2", "hi"))
        wire_session_route(
            monkeypatch,
            _program_route(target_kind, '{text: .message, unseen: (.turn.lines | map(select(.role == "user")))}'),
        )
        built = await opened_route_turn(turn_opening("m2", "hi"))

    assert default.input.unseen[0] == line
    assert built.input == ShapedInput(text="hi", unseen=[line])


async def test_the_opening_converts_no_file_and_its_payload_shows_no_result_that_stands(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    own, missed = (MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{media_id}") for media_id in (X1, X2))
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        client_message("m1", THREAD_BASE_EPOCH + 1, status="error", target=None, inbound_attachments=[missed]),
        delivered_message("m2", THREAD_BASE_EPOCH + 2, inbound_attachments=[own]),
    )
    lines = [ConversionLine(from_format="image/png", to_format="text/plain")]
    route = _program_route(target_kind, "{text: tojson}").model_copy(update={"conversions": lines})
    wire_session_route(monkeypatch, route)
    result = ConversionOutcome(tool="reader", at=datetime(2026, 1, 1, tzinfo=UTC), media_id=X3)

    async with media_meta_on_fakeredis(monkeypatch):
        store = InboundMediaMetaStore(ConversationsSettings())
        for media_id, record_id in ((X1, "m2"), (X2, "m1")):
            await put_media_meta(
                store, media_id, pending=False, bound_record_id=record_id, expiry_at=time.time() + 1000
            )
        assert await store.write_outcome(X1, to_format="text/plain", outcome=result) is OutcomeWrite.WRITTEN

        opened = await opened_route_turn(turn_opening("m2", "hi"))

        metas = [await store.get(media_id) for media_id in (X1, X2)]

    assert opened.input.text is not None
    payload = json.loads(opened.input.text)
    (own_file,) = payload["attachments"]
    (missed_file,) = payload["turn"]["unseen"]["entries"][0]["inbound"]["attachments"]
    assert (own_file["url"], missed_file["url"]) == (own.url, missed.url)
    assert "converted" not in own_file
    assert "converted" not in missed_file
    assert [meta.converted for meta in metas if meta is not None] == [{"text/plain": result}, {}]


async def test_a_reply_its_program_made_silence_is_no_reply_the_settle_reads(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, session_route(target_kind))
    await seed(
        delivered_message("m1", THREAD_BASE_EPOCH),
        session_reply("r1", THREAD_BASE_EPOCH + 1, turn="m1"),
        operator_line("r2", THREAD_BASE_EPOCH + 2, session=SESSION),
    )
    settled = recorded_settles(monkeypatch)

    await RouteTurns().settle("m1", ["r1", "r2"])

    assert settled == [("m1", ["r1"])]
