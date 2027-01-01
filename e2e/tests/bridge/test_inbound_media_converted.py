"""A message's file converted by its route's lines, end to end.

A tool target is handed the file with its result beside it, as text or by its link; a session finds the result beside
the file in its inbox, by the route's lines and never the template's. A newer message during a conversion on a route
that cancels is answered, the first file converted in its turn. The conversion is a run of its own under the route's
identity. The last cases keep the turn's times and the payload's size and build time in the run's
report.
"""

from __future__ import annotations

import statistics
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import pytest
from tai42_contract.channels import ReplyWindow
from tai42_contract.conversations import ApiConversationRoute
from tai42_contract.conversations.routes import API_CONVERSATIONS_MESSAGES_DOOR_NAME
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, ConvertedMedia, MediaItem, MediaKind
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.turn.overlap import Batch
from tai42_skeleton.conversations.turn.payload import turn_payload
from tai42_skeleton.conversations.turn.unseen import ThreadUnseen

from tai42_e2e.api_routes import api_route, route_message, route_outcome
from tai42_e2e.content_samples import NOTES_PDF, pdf_with_text
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.session_files import session_file
from tai42_e2e.session_log import event, events_named, turn_reply
from tai42_e2e.session_route_targets import SESSION_TARGET_KINDS, route_session, routed_session_target
from tai42_e2e.session_setup import person_key
from tai42_e2e.tai_cli import cli_json, run_tai
from tai42_e2e.timing import timed
from tai42_e2e.tool_calls import wait_served
from tai42_e2e_fixtures.media_results import PNG_BYTES

from ..agent_templates._conversions_support import (  # noqa: TID252 the same conversions
    PDF_TO_TEXT,
    READER,
    ended_conversions,
    listed_conversions,
)
from ..media_formats._media_formats_support import (  # noqa: TID252 the media formats' own names
    OWN,
    PDF,
    PNG,
    TEXT,
    create_converting_preset,
    declare,
)
from ._bridge_support import BridgeHarness, get_served_media, open_visitor
from ._conversion_route_support import (
    PDF_TO_PNG,
    TIMED_ROUTE,
    TIMED_TURNS,
    Line,
    handed_files,
    median_turn_ms,
    recording_tool_route,
    send_files,
    served_link,
    session_route,
    session_target_of,
    slug,
    uploaded_pdf,
)
from ._overlap_support import reply_matching

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:storage",
    "probe-tools",
    "setting:agent-kind:e2e-fake-kind",
    "setting:conversations",
    "setting:router:media_formats",
    "setting:seeded-access-control",
    "setting:tool:document_link_to_text",
    "store:redis",
)

RecordProperty = Callable[[str, object], None]

_NOTES = "Quarterly notes"

#: How long the converting tool of the working-sign case holds its file.
_HOLD_SECONDS = 10.0

#: The builds a payload's build time is the median of.
_BUILDS = 50

#: The deployment's cap on a document, which the bridge profile leaves at its default.
_DOCUMENT_CAP = 25 * 1024 * 1024


async def test_a_pdf_reaches_a_tool_target_with_its_text(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    route, probe = await recording_tool_route(api, uniq, key.key_id, conversions=[PDF_TO_TEXT])
    media_id = await uploaded_pdf(api, NOTES_PDF)

    answered = await send_files(api, route, media_id)

    assert answered["answer"]["answer"] == "ok"
    (file,) = await handed_files(bridge.stack, probe)
    assert file["url"] == f"{MEDIA_ROUTE_PREFIX}{media_id}"
    converted = file["converted"]
    assert (converted["format"], converted["tool"], converted["text"], converted["error"]) == (
        TEXT,
        READER,
        _NOTES,
        None,
    )
    (run,) = await ended_conversions(api, 1)
    assert (run["tool"], run["outcome"], run["key"], run["principal"]) == (
        READER,
        "success",
        key.key_id,
        key.owner_id,
    )


@pytest.mark.parametrize("target_kind", SESSION_TARGET_KINDS)
@pytest.mark.parametrize(
    "template_lines",
    [
        pytest.param([PDF_TO_TEXT], id="the template has the same line"),
        pytest.param([PDF_TO_PNG], id="the template has another line"),
        pytest.param([], id="the template has no line"),
    ],
)
async def test_a_pdf_stands_in_a_session_s_inbox_with_its_text_beside_it_by_the_route_s_line(
    bridge: BridgeHarness, uniq: Callable[[str], str], target_kind: str, template_lines: list[Line]
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    await declare(api, OWN, "e2e_convert_to_picture", PDF, PNG)
    route, target = await session_route(
        api, uniq, key, target_kind, template_lines=template_lines, conversions=[PDF_TO_TEXT]
    )

    await send_files(api, route, await uploaded_pdf(api, NOTES_PDF), wait_seconds=0)

    session_id = await route_session(api, route, target_kind, target)
    assert (
        await turn_reply(api, session_id)
        == "echo: look [.inbox/1/report.pdf application/pdf converted: .inbox/1/report.txt text/plain]"
    )
    assert await session_file(api, session_id, ".inbox/1/report.pdf") == NOTES_PDF
    assert (await session_file(api, session_id, ".inbox/1/report.txt")).decode() == _NOTES
    (run,) = await ended_conversions(api, 1)
    assert (run["tool"], run["outcome"], run["key"], run["principal"]) == (
        READER,
        "success",
        key.key_id,
        key.owner_id,
    )


@pytest.mark.parametrize("target_kind", SESSION_TARGET_KINDS)
async def test_a_template_s_line_converts_what_the_person_writes_and_not_what_a_route_without_a_line_brings(
    bridge: BridgeHarness, uniq: Callable[[str], str], target_kind: str
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    route, target = await session_route(api, uniq, key, target_kind, template_lines=[PDF_TO_TEXT])

    await send_files(api, route, await uploaded_pdf(api, NOTES_PDF), wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    assert await turn_reply(api, session_id) == "echo: look [.inbox/1/report.pdf application/pdf]"
    assert await listed_conversions(api) == []

    written = await uploaded_pdf(api, NOTES_PDF)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "mine", "attachments": [written]})
    assert (
        await turn_reply(api, session_id, count=2)
        == "echo: mine [.inbox/2/report.pdf application/pdf converted: .inbox/2/report.txt text/plain]"
    )
    assert (await session_file(api, session_id, ".inbox/2/report.txt")).decode() == _NOTES


@pytest.mark.parametrize("target_kind", SESSION_TARGET_KINDS)
async def test_a_newer_message_during_the_conversion_is_answered_with_the_first_file_s_text_beside_it(
    bridge: BridgeHarness, uniq: Callable[[str], str], target_kind: str
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    # The tool records under the link it is given, then holds until that link is released.
    await declare(api, OWN, "e2e_hold_until_released", PDF)
    route, target = await routed_session_target(
        api,
        uniq,
        key.key_id,
        target_kind,
        kind_settings={"show_unseen": True},
        conversions=[PDF_TO_TEXT],
        overlap={"running": "cancel", "deliver": "one"},
    )
    media_id = await uploaded_pdf(api, NOTES_PDF)
    link = served_link(bridge.stack, media_id)
    await send_files(api, route, media_id, wait_seconds=0)
    session_id = await route_session(api, route, target_kind, target)
    await wait_decoded_records(bridge.stack, link)

    await route_message(api, route, "user-7", "newer", wait_seconds=0)

    ended = await event(api, session_id, "turn.ended")
    assert (ended["turn"], ended["data"]["stopped"]) == (1, True)
    await wait_decoded_records(bridge.stack, link, count=2)
    bridge.stack.infra.redis.release(link)
    assert (
        await turn_reply(api, session_id, count=2)
        == "echo: newer [user: look .inbox/2/report.pdf application/pdf converted: .inbox/2/report.txt text/plain]"
    )
    assert (await session_file(api, session_id, ".inbox/2/report.txt")).decode() == "released"
    assert [frame["turn"] for frame in await events_named(api, session_id, "message.final")] == [2]
    runs = await ended_conversions(api, 2)
    assert sorted(run["outcome"] for run in runs) == ["aborted", "success"]


def _shows_working(event: str, data: dict[str, Any]) -> bool:
    return event == "chat.working" and data["active"]


@pytest.mark.needs("kind:channels:web")
@pytest.mark.parametrize("target_kind", ["tool", *SESSION_TARGET_KINDS])
async def test_a_participant_sees_the_working_sign_while_their_file_is_converted(
    bridge: BridgeHarness, uniq: Callable[[str], str], target_kind: str
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    converter, converting, identity = uniq("holding-converter"), uniq("converting"), slug(uniq, "convert-site")
    await api.post(
        "/api/presets",
        json={
            "name": converter,
            "base_tool": "e2e_overlap_probe",
            "description": "holds the file, then answers its address",
            "fixed_kwargs": {"key": converting, "hold_seconds": _HOLD_SECONDS},
        },
    )
    await wait_served(bridge.stack, converter, token=key.token)
    await declare(api, OWN, converter, PDF, file_argument="message")
    route: dict[str, Any] = {
        "door": "channel:web",
        "runs_as": key.key_id,
        "our_identity": identity,
        "conversions": [PDF_TO_TEXT],
    }
    if target_kind == "tool":
        target = "e2e_record"
        route["start_expr"] = {"content": f'{{key: "{uniq("convert-probe")}", value: .message}}'}
        route["reply_expr"] = {"content": '"echo: look"'}
    else:
        target = await session_target_of(api, uniq, target_kind, [])
    await api.post(
        f"/api/conversations/{slug(uniq, 'convert-route')}",
        json={**route, "target_kind": target_kind, "target_name": target},
    )
    web = await open_visitor(bridge, identity)
    uploaded = await web.upload(NOTES_PDF, "report.pdf", PDF)
    assert uploaded.status_code == 200, uploaded.text

    sent = await web.send("look", attachment_ids=[uploaded.json()["data"]["media_id"]])
    assert sent.status_code == 200, sent.text
    await wait_decoded_records(bridge.stack, converting)
    shown = await web.frames(until=_shows_working)

    assert [run["outcome"] for run in await listed_conversions(api)] == ["running"]
    assert [data for event, data in shown if event == "chat.message" and data["direction"] == "out"] == []
    await web.frames(until=reply_matching("echo: look"), deadline=60.0)
    (run,) = await ended_conversions(api, 1)
    assert run["outcome"] == "success"


@pytest.mark.needs("cli")
async def test_lines_set_on_a_standing_route_hold_at_the_next_message(
    bridge: BridgeHarness, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    key = person_key(bridge.stack, uniq)
    origin = bridge.stack.base_url()
    api = key.api(origin)
    await declare(api, OWN, "e2e_convert_to_picture", PDF, PNG)
    route, probe = await recording_tool_route(api, uniq, key.key_id)

    async def handed_next(turn: int) -> str | None:
        """The format the ``turn``-th message's file reached the tool in beside its own, ``None`` for none."""
        await send_files(api, route, await uploaded_pdf(api, NOTES_PDF))
        (file,) = await handed_files(bridge.stack, probe, turn=turn)
        converted = file.get("converted")
        return None if converted is None else converted["format"]

    def set_by_command(*options: str) -> list[Line]:
        ran = run_tai(origin, key.token, tmp_path, "media-formats", "places", "set", "routes", route, *options)
        return [{end: each[end] for end in ("from_format", "to_format")} for each in cli_json(ran)["conversions"]]

    assert await handed_next(1) is None
    await api.put(f"/api/media-formats/places/routes/{route}", json={"conversions": [PDF_TO_TEXT]})
    assert await handed_next(2) == TEXT
    assert set_by_command("--convert", f"{PDF}:{PNG}") == [PDF_TO_PNG]
    assert await handed_next(3) == PNG
    assert set_by_command() == []
    assert await handed_next(4) is None


async def test_a_member_s_own_private_tool_converts_on_their_route_and_another_s_takes_the_one_for_everyone(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    own_tool = uniq("converter")
    handed: list[tuple[str, str]] = []
    links: list[str] = []
    for has_own in (True, False):
        key = person_key(bridge.stack, uniq)
        api = key.api(bridge.stack.base_url())
        if has_own:
            await create_converting_preset(api, own_tool)
            await declare(api, OWN, own_tool, PDF)
        route, probe = await recording_tool_route(api, uniq, key.key_id, conversions=[PDF_TO_TEXT])
        media_id = await uploaded_pdf(api, NOTES_PDF)
        await send_files(api, route, media_id)
        (file,) = await handed_files(bridge.stack, probe)
        handed.append((file["converted"]["tool"], file["converted"]["text"]))
        links.append(served_link(bridge.stack, media_id))

    assert handed == [(own_tool, f"text of {links[0]}"), (READER, _NOTES)]


async def test_a_result_that_is_a_file_is_handed_on_by_its_link(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    await declare(api, OWN, "e2e_convert_to_picture", PDF, PNG)
    route, probe = await recording_tool_route(api, uniq, key.key_id, conversions=[PDF_TO_PNG])

    await send_files(api, route, await uploaded_pdf(api, NOTES_PDF))

    (file,) = await handed_files(bridge.stack, probe)
    converted = file["converted"]
    assert (converted["format"], converted["tool"], converted["text"], converted["error"]) == (
        PNG,
        "e2e_convert_to_picture",
        None,
        None,
    )
    media_id = converted["url"].rpartition("/")[2]
    assert converted["url"] == served_link(bridge.stack, media_id)
    served = await get_served_media(bridge.stack, f"{MEDIA_ROUTE_PREFIX}{media_id}")
    assert (served.status_code, served.headers["content-type"], served.content) == (200, PNG, PNG_BYTES)


async def test_a_model_call_s_start_program_puts_the_text_into_what_the_model_reads(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    route, probe = slug(uniq, "convert-route"), uniq("convert-probe")
    read = '(.message + ": " + .attachments[0].converted.text)'
    await api_route(
        api,
        route,
        "tool",
        "e2e_model_call",
        key.key_id,
        start_expr={"content": f'{{input: {{text: {read}}}, key: "{probe}"}}'},
        conversions=[PDF_TO_TEXT],
    )

    answered = await send_files(api, route, await uploaded_pdf(api, NOTES_PDF))

    (call,) = await wait_decoded_records(bridge.stack, probe)
    assert call["input"]["text"] == f"look: {_NOTES}"
    assert answered["answer"]["answer"] == f"model call answered: look: {_NOTES}"


async def test_the_time_of_a_turn_with_a_line_beside_its_conversion_s_own(
    bridge: BridgeHarness, uniq: Callable[[str], str], record_property: RecordProperty
) -> None:
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    route, _probe = await recording_tool_route(api, uniq, key.key_id, conversions=[PDF_TO_TEXT], **TIMED_ROUTE)

    turn_ms = await median_turn_ms(api, route)

    runs = await ended_conversions(api, TIMED_TURNS)
    assert [run["outcome"] for run in runs] == ["success"] * TIMED_TURNS
    own = [
        (datetime.fromisoformat(run["endedAt"]) - datetime.fromisoformat(run["startedAt"])).total_seconds() * 1000
        for run in runs
    ]
    record_property("turn_with_a_line_ms", turn_ms)
    record_property("conversion_run_ms", round(statistics.median(own), 1))


def _payload_build_ms(media_id: str, text: str | None) -> float:
    """The median milliseconds the platform's builder takes over a tool target's payload for a message with the PDF
    ``media_id``, the outcome holding ``text`` on it where one is given."""
    file = MediaItem(kind=MediaKind.DOCUMENT, url=f"{MEDIA_ROUTE_PREFIX}{media_id}")
    outcome = ConvertedMedia(format=TEXT, tool=READER, url=file.url, text=text)
    route = ApiConversationRoute(
        route_name="measured",
        door=API_CONVERSATIONS_MESSAGES_DOOR_NAME,
        target_kind="tool",
        target_name="e2e_record",
        owner="measured",
    )
    now = time.time()
    record = ConversationRecord(
        message_id="message",
        route_name=route.route_name,
        door=route.door,
        thread_id="thread",
        client_address="user-7",
        origin="client",
        inbound_text="look",
        inbound_attachments=[file],
        delivery_status=DeliveryStatus.ACCEPTED,
        created_at=now,
        updated_at=now,
    )
    unseen = ThreadUnseen(records=[], truncated=False, target=("tool", route.target_name), projected=(), lines=())
    times: list[float] = []
    for _ in range(_BUILDS):
        started = time.perf_counter()
        payload = turn_payload(
            route,
            record.inbound_text,
            record.client_address,
            record.thread_id,
            record=record,
            batch=Batch(lead=record, members=[record]),
            person=None,
            locales=(),
            params=None,
            form=None,
            form_tag=None,
            attachments=[file],
            location=None,
            reply_window=ReplyWindow(state="none", closes_at=None),
            unseen=unseen,
            converted={} if text is None else {file.url: outcome},
        )
        times.append((time.perf_counter() - started) * 1000)
        (built,) = cast("list[dict[str, Any]]", payload["attachments"])
        assert (built.get("converted") or {}).get("text") == text
    return round(statistics.median(times), 4)


@pytest.mark.timeout(400)
async def test_the_payload_of_the_largest_pdf_with_and_without_its_text(
    bridge: BridgeHarness, uniq: Callable[[str], str], record_property: RecordProperty
) -> None:
    """The file's conversion stands after its first turn, so a timed turn runs none: what the turn with the text takes
    over the one without is the text's read and the building and mapping of the payload that holds it. The building
    alone is timed in this process, by the platform's own builder over the same file and text."""
    key = person_key(bridge.stack, uniq)
    api = key.api(bridge.stack.base_url())
    sentence = "The quarterly notes say the same thing on every page. "
    text = sentence * ((_DOCUMENT_CAP - 1024) // len(sentence))
    largest = pdf_with_text(text)
    assert _DOCUMENT_CAP - 1024 < len(largest) <= _DOCUMENT_CAP
    media_id = await uploaded_pdf(api, largest)

    sizes: dict[str, int] = {}
    for name, lines in (("without_text", []), ("with_text", [PDF_TO_TEXT])):
        measuring, probe = await recording_tool_route(
            api, uniq, key.key_id, value="(tojson | utf8bytelength | tostring)", conversions=lines
        )
        sent = await send_files(api, measuring, media_id, wait_seconds=0)
        (measured,) = await wait_decoded_records(bridge.stack, probe, deadline=120.0)
        assert (await route_outcome(api, measuring, sent["message_id"]))["answer_status"] == "answered"
        sizes[name] = int(measured["value"])
        record_property(f"largest_payload_{name}_bytes", sizes[name])

        timing, _probe = await recording_tool_route(
            api, uniq, key.key_id, value=".message", conversions=lines, **TIMED_ROUTE
        )
        times = [(await timed(send_files(api, timing, media_id)))[1] for _ in range(3)]
        record_property(f"largest_turn_{name}_ms", round(statistics.median(times), 1))
        build_ms = _payload_build_ms(media_id, text.strip() if lines else None)
        record_property(f"largest_payload_build_{name}_ms", build_ms)

    assert sizes["with_text"] - sizes["without_text"] >= len(text.strip())
    assert len(await ended_conversions(api, 1)) == 1
