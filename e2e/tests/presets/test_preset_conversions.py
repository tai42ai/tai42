"""A preset converts the files its caller names before its input map runs.

Over ``model_call_memory_stack``: a preset over the model call puts a PDF's text, or the reason it could not be read,
into what the model reads, called by its caller and as a route's target; a preset over a tool that marks no argument
does the same; a schedule and a hook hand a preset a file's id, converted at the first fire and found at the next; the
lines are set by the route and by the command, each a new version; and the owner's own tool converts on a preset
shared with a colleague only where the colleague may run it.
"""

from __future__ import annotations

import contextlib
import json
import secrets
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX

from tai42_e2e.api_routes import api_route, route_message, route_outcome
from tai42_e2e.content_samples import locked_pdf, locked_pdf_message, pdf_with_text
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import signed_in_member
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.probe_records import record_values, wait_decoded_records
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_route_targets import served_attachment
from tai42_e2e.session_setup import person, person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_text, run_tai, table_rows
from tai42_e2e.tool_runs import run_detached

from ..media_formats._media_formats_support import (  # noqa: TID252 the media formats' own helpers
    OWN,
    PDF,
    TEXT,
    create_converting_preset,
    declare,
)
from ..model_call._model_call_support import (  # noqa: TID252 the model call's own helpers
    MODEL_CALL_TOOL,
    message_text,
    sent_messages,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "probe-tools",
    "setting:conversations:redis",
    "setting:router:media_formats",
    "setting:seeded-access-control",
    "setting:tool:document_link_to_text",
    "store:redis",
)

_PDF_TO_TEXT = {"from_format": PDF, "to_format": TEXT}
_CSV_TO_TEXT = {"from_format": "text/csv", "to_format": TEXT}

#: The input of a preset that takes one file.
_TAKES_A_DOCUMENT = {
    "type": "object",
    "required": ["document"],
    "properties": {
        "document": {
            "type": "string",
            "description": "The PDF to summarise, as a media id or its served reference.",
            "x-tai42-attachment": True,
        }
    },
    "additionalProperties": False,
}

_INSTRUCTIONS = "You summarise documents in five lines."

#: The input map that gives the model the file's text or, in its place, why it could not be read.
_SUMMARISE = r"""{input: {text: ("Summarise this document:\n\n"
  + ($converted[.document] | .text // "It could not be read: \(.error)"))}}
"""

#: The program that starts a preset on a message's first file, and starts nothing on a message with none.
_FIRST_ATTACHMENT = "if .attachments then {document: .attachments[0].url} else null end"

#: The value a recording preset records of its file: the text or, in its place, why it could not be read.
_RECORD = r'{value: ($converted[.document] | .text // "It could not be read: \(.error)")}'

# A whole-second schedule interval: a scheduler re-arms on integer seconds.
_INTERVAL_SECONDS = 3

_WAIT_SECONDS = 20


def _refused(media_id: str) -> str:
    """Why a file that is gone could not be read."""
    return f"It could not be read: media {media_id} is unknown, expired or not yours"


def _unknown_id() -> str:
    """A media id the platform holds no file under."""
    return secrets.token_urlsafe(32)


async def _preset(api: ApiClient, name: str, base_tool: str, **fields: Any) -> str:
    """The caller's preset ``name`` over ``base_tool``, which takes one file and converts a PDF to text; its name."""
    body = {
        "name": name,
        "base_tool": base_tool,
        "description": "takes one PDF document",
        "input_schema": _TAKES_A_DOCUMENT,
        "conversions": [_PDF_TO_TEXT],
        **fields,
    }
    await api.post("/api/presets", json=body)
    return name


async def _summarising_preset(api: ApiClient, uniq: Callable[[str], str]) -> str:
    """The caller's preset that has the model summarise one PDF."""
    fixed = {"instructions": {"content": _INSTRUCTIONS}}
    return await _preset(
        api, uniq("summarise_document"), MODEL_CALL_TOOL, fixed_kwargs=fixed, input_map={"content": _SUMMARISE}
    )


async def _recording_preset(api: ApiClient, uniq: Callable[[str], str], **fields: Any) -> tuple[str, str]:
    """The caller's preset that records what its map reads of one PDF, and the key it records under."""
    probe = uniq("recorded")
    fixed = {"key": probe}
    name = await _preset(
        api, uniq("record_document"), "e2e_record", fixed_kwargs=fixed, input_map={"content": _RECORD}, **fields
    )
    return name, probe


async def _served(api: ApiClient, media_id: str) -> int:
    """The status the file is served with: 404 until a record or a run holds it."""
    return (await api.request_raw("GET", f"{MEDIA_ROUTE_PREFIX}{media_id}")).status_code


async def _uploaded_pdf(api: ApiClient, content: bytes) -> str:
    """The media id of a PDF the caller has uploaded and sent nowhere."""
    media_id = await uploaded_media(api, "report.pdf", PDF, content)
    assert await _served(api, media_id) == 404
    return media_id


async def _held_pdf(api: ApiClient, key: SeededKey, uniq: Callable[[str], str], content: bytes) -> str:
    """The media id of a PDF that a message of the caller's holds."""
    media_id = await _uploaded_pdf(api, content)
    route = slug(uniq, "holding-route")
    await api_route(api, route, "tool", "e2e_echo", key.key_id, start_expr={"content": "null"})
    attachments = [served_attachment("document", media_id)]
    sent = await route_message(api, route, uniq("sender"), "keep this", wait_seconds=0, attachments=attachments)
    await route_outcome(api, route, sent["message_id"])
    assert await _served(api, media_id) == 200
    return media_id


def _asked(llm_stub: LlmStub) -> tuple[str, str]:
    """The instructions and the input's text of the one request the model was sent."""
    assert len(llm_stub.requests) == 1
    (system,), (user,) = (
        [message_text(message) for message in sent_messages(llm_stub) if message["role"] == role]
        for role in ("system", "user")
    )
    return system, user


def _assert_the_model_read(llm_stub: LlmStub, text: str) -> None:
    system, user = _asked(llm_stub)
    assert system == _INSTRUCTIONS
    assert user.startswith("Summarise this document:\n\n")
    assert text in user


# -- a preset over the model call ----------------------------------------------


@pytest.mark.needs("helper:llm", "kind:tool_runs")
@pytest.mark.parametrize("given", ["media id", "served link", "fresh upload"])
async def test_the_model_reads_the_text_of_a_pdf_the_caller_names(
    model_call_memory_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str], given: str
) -> None:
    key = person_key(model_call_memory_stack, uniq)
    api = key.api(model_call_memory_stack.base_url())
    preset, words, summary = await _summarising_preset(api, uniq), uniq("quarterly"), uniq("summary")
    content = pdf_with_text(words)
    media_id = (
        await _uploaded_pdf(api, content) if given == "fresh upload" else await _held_pdf(api, key, uniq, content)
    )
    document = f"{MEDIA_ROUTE_PREFIX}{media_id}" if given == "served link" else media_id
    llm_stub.reset()
    llm_stub.script([{"content": summary}])

    assert await run_detached(api, preset, {"document": document}) == summary

    _assert_the_model_read(llm_stub, words)
    assert await _served(api, media_id) == 200


@pytest.mark.needs("helper:llm")
async def test_a_route_to_the_preset_gives_the_model_the_text_of_the_message_s_pdf(
    model_call_memory_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    key = person_key(model_call_memory_stack, uniq)
    api = key.api(model_call_memory_stack.base_url())
    preset, words, summary = await _summarising_preset(api, uniq), uniq("quarterly"), uniq("summary")
    route = slug(uniq, "summarising-route")
    await api_route(api, route, "tool", preset, key.key_id, start_expr={"content": _FIRST_ATTACHMENT})
    media_id = await _uploaded_pdf(api, pdf_with_text(words))
    llm_stub.reset()
    llm_stub.script([{"content": summary}])

    answered = await route_message(
        api,
        route,
        uniq("sender"),
        "please summarise",
        wait_seconds=_WAIT_SECONDS,
        attachments=[served_attachment("document", media_id)],
    )

    assert answered["answer"]["answer"] == summary
    _assert_the_model_read(llm_stub, words)


@pytest.mark.needs("helper:llm", "kind:tool_runs")
async def test_the_model_reads_why_a_locked_pdf_was_not_converted(
    model_call_memory_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_memory_stack, uniq)
    preset, media_id = await _summarising_preset(api, uniq), await _uploaded_pdf(api, locked_pdf())
    llm_stub.reset()
    llm_stub.script([{"content": "it is locked"}])

    assert await run_detached(api, preset, {"document": media_id}) == "it is locked"

    _assert_the_model_read(llm_stub, "It could not be read: ")
    # The reader names the file by the address it was given, so the words after the name are compared.
    _assert_the_model_read(llm_stub, locked_pdf_message("").removeprefix("''"))


@pytest.mark.needs("helper:llm", "kind:tool_runs")
async def test_the_model_reads_that_a_file_is_gone(
    model_call_memory_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_memory_stack, uniq)
    preset, gone = await _summarising_preset(api, uniq), _unknown_id()
    llm_stub.reset()
    llm_stub.script([{"content": "it is gone"}])

    assert await run_detached(api, preset, {"document": gone}) == "it is gone"

    _assert_the_model_read(llm_stub, _refused(gone))


# -- a preset over a tool that marks no argument ---------------------------------


@pytest.mark.needs("kind:tool_runs")
async def test_a_tool_that_marks_no_argument_gets_the_text_through_its_preset(
    model_call_memory_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_memory_stack, uniq)
    words = uniq("quarterly")
    preset = await _preset(
        api, uniq("send_document"), "e2e_echo", input_map={"content": "{payload: $converted[.document].text}"}
    )

    sent = await run_detached(api, preset, {"document": await _uploaded_pdf(api, pdf_with_text(words))})

    assert words in sent


# -- a schedule and a hook -------------------------------------------------------


@contextlib.asynccontextmanager
async def _scheduled(api: ApiClient, key: SeededKey, name: str, preset: str, document: str) -> AsyncIterator[None]:
    """A schedule that runs ``preset`` on ``document`` as ``key``, gone on exit."""
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "tool",
            "target_name": preset,
            "tool_kwargs": {"document": document},
            "cadence": {"kind": "interval", "every": _INTERVAL_SECONDS},
            "schedule_name": name,
            "runs_as": key.key_id,
        },
    )
    try:
        yield
    finally:
        await api.delete(f"/api/schedules/{name}")


async def _assert_converted_once(stack: TaiStack, probe: str, media_id: str) -> None:
    """Two fires or more recorded the file's text under ``probe``, and the counted tool ran on the file once."""
    first, *later = [record["value"] for record in await wait_decoded_records(stack, probe, count=2)]
    assert first.startswith("counted text of ")
    assert set(later) == {first}
    source = first.removeprefix("counted text of ")
    assert source.endswith(f"{MEDIA_ROUTE_PREFIX}{media_id}")
    assert record_values(stack, source) == [source]


_on_a_schedule = pytest.mark.needs(
    "kind:backend", "setting:backend-scheduler-process", "setting:extension:schedule_task"
)


@_on_a_schedule
@pytest.mark.parametrize("held", [True, False], ids=["held by a record", "only uploaded"])
async def test_a_schedule_s_file_is_converted_at_the_first_fire_and_found_at_the_next(
    model_call_memory_stack: TaiStack, uniq: Callable[[str], str], held: bool
) -> None:
    stack = model_call_memory_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    await declare(api, OWN, "e2e_convert_counted", PDF)
    preset, probe = await _recording_preset(api, uniq, extensions=[["schedule_task"]])
    content = pdf_with_text("Quarterly notes")
    media_id = await _held_pdf(api, key, uniq, content) if held else await _uploaded_pdf(api, content)

    async with _scheduled(api, key, slug(uniq, "converting"), preset, media_id):
        await _assert_converted_once(stack, probe, media_id)

    assert await _served(api, media_id) == 200


@_on_a_schedule
async def test_a_schedule_whose_file_is_gone_fires_and_its_map_reads_why(
    model_call_memory_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = model_call_memory_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    preset, probe = await _recording_preset(api, uniq, extensions=[["schedule_task"]])
    gone = _unknown_id()

    async with _scheduled(api, key, slug(uniq, "gone"), preset, gone):
        records = await wait_decoded_records(stack, probe, count=2)

    assert {record["value"] for record in records} == {_refused(gone)}


async def test_a_hook_s_file_is_converted_at_the_first_fire_and_found_at_the_next(
    model_call_memory_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = model_call_memory_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    await declare(api, OWN, "e2e_convert_counted", PDF)
    preset, probe = await _recording_preset(api, uniq)
    media_id = await _held_pdf(api, key, uniq, pdf_with_text("Quarterly notes"))
    topic = slug(uniq, "converting-topic")
    await api.post(
        "/api/hooks",
        json={
            "name": f"{topic}-hook",
            "topic": topic,
            "target_kind": "tool",
            "target_name": preset,
            "tool_kwargs": {"document": media_id},
            "runs_as": key.key_id,
        },
    )

    for fires in (1, 2):
        fired = await ApiClient(stack.origin()).request_raw("POST", f"/universal_webhook/{topic}", json={})
        assert fired.status_code == 200, fired.text
        await wait_decoded_records(stack, probe, count=fires)

    await _assert_converted_once(stack, probe, media_id)


# -- the lines and whose tool they start -------------------------------------------


@pytest.mark.needs("cli")
async def test_the_lines_set_by_the_route_and_by_the_command_are_each_a_new_version(
    model_call_memory_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = model_call_memory_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    preset, _ = await _recording_preset(api, uniq, conversions=[])
    path = f"/api/presets/{preset}"
    created = await api.get(path)
    assert created["conversions"] == []

    def with_lines(lines: list[dict[str, str]], *, saves: int) -> dict[str, Any]:
        """The preset as created, but for its lines and the versions saved since."""
        return {**created, "conversions": lines, "active_version": created["active_version"] + saves}

    await api.put(f"/api/media-formats/places/presets/{preset}", json={"conversions": [_PDF_TO_TEXT]})
    assert await api.get(path) == with_lines([_PDF_TO_TEXT], saves=1)

    set_lines = ("media-formats", "places", "set", "presets", preset)
    convert = ("--convert", f"{PDF}:{TEXT}", "--convert", f"text/csv:{TEXT}")
    printed = cli_text(run_tai(stack.base_url(), key.token, tmp_path, *set_lines, *convert, json_flag=False))
    (row,) = table_rows(printed)
    assert (row["KIND"], row["NAME"], row["CONVERTS"]) == ("presets", preset, f"{PDF}:{TEXT}, text/csv:{TEXT}")
    assert await api.get(path) == with_lines([_PDF_TO_TEXT, _CSV_TO_TEXT], saves=2)

    cli_text(run_tai(stack.base_url(), key.token, tmp_path, *set_lines, json_flag=False))
    assert await api.get(path) == with_lines([], saves=3)


@pytest.mark.needs("kind:accounts", "kind:tool_runs")
async def test_a_shared_preset_converts_a_colleague_s_file_once_its_owner_s_tool_is_shared_with_them(
    model_call_memory_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = model_call_memory_stack.api()
    _, owner = await signed_in_member(model_call_memory_stack, root, uniq)
    colleague_id, colleague = await signed_in_member(model_call_memory_stack, root, uniq)
    converter = uniq("converter")
    await create_converting_preset(owner, converter)
    await declare(owner, OWN, converter, PDF)
    preset = await _preset(
        owner,
        uniq("read_document"),
        "e2e_echo",
        input_map={"content": "{payload: ($converted[.document] | {tool, text, error} | tojson)}"},
    )
    await owner.post(f"/api/presets/{preset}/share", json={"with": [colleague_id]})
    media_id = await _uploaded_pdf(colleague, pdf_with_text("Quarterly notes"))

    async def read() -> dict[str, Any]:
        return json.loads(await run_detached(colleague, preset, {"document": media_id}))

    assert await read() == {"tool": converter, "text": None, "error": f"unknown tool: {converter}"}

    await owner.post(f"/api/presets/{converter}/share", json={"with": [colleague_id]})
    converted = await read()
    assert (converted["tool"], converted["error"]) == (converter, None)
    assert converted["text"].startswith("text of ")
    assert converted["text"].endswith(f"{MEDIA_ROUTE_PREFIX}{media_id}")
