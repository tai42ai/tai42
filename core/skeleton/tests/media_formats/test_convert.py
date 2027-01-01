"""The one function that converts a place's files: which files, by which tool, and what each outcome is kept as."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import Image
from mcp.types import CallToolResult, ImageContent, TextContent
from tai42_contract.access_control import acting_principal
from tai42_contract.interactions import ConvertedMedia, MediaItem, MediaKind, MediaNotFoundError
from tai42_contract.media_formats import ConversionLine
from tai42_contract.states import StateContext
from tai42_kit.interactions import media_ingest_settings
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.connectors.runtime.resolver import SeveralConnectionsHeldError
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.interactions.served_media import load_served_media
from tai42_skeleton.media_formats import convert
from tai42_skeleton.media_formats.convert import convert_files, converted_media, with_converted
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.settings.public_base_url import public_base_url_settings
from tai42_skeleton.settings.turn import TurnSettings
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools import turn_budget
from tai42_skeleton.tools.binding.errors import UnreachedToolError

from .._fakes.caller_identity import caller_identity, executing_as
from .._fakes.scripted_chat import answer as model_answer
from ..operations.model_call._rig import RigStores, bind_rig_stores
from ._converting import (
    MISSING,
    PLACE,
    PNG,
    TAKES_SOURCE,
    TEXT,
    TO_PNG,
    TO_TEXT,
    Rig,
    convert_in,
    failed_words,
    run_error,
    warnings_of,
)

_BASE_URL = "https://platform.example.com"


# -- Which files are converted ----------------------------------------------


async def test_a_place_with_no_line_or_no_file_reads_nothing(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(*_arguments: Any) -> Any:
        raise AssertionError("a file was read")

    media_id = await rig.upload()
    monkeypatch.setattr(convert, "held_media_ids", read)
    monkeypatch.setattr(InboundMediaMetaStore, "get", read)
    assert await convert_files(PLACE, [], "alice", [media_id]) == frozenset()
    assert await convert_files(PLACE, [TO_TEXT], "alice", []) == frozenset()
    assert rig.reads == []


@pytest.mark.parametrize("line", [TO_TEXT, ConversionLine(from_format="text/csv", to_format=TEXT)], ids=str)
async def test_a_file_that_is_gone_is_given_back_with_one_warning_and_its_attachment_says_so(
    rig: Rig, caplog: pytest.LogCaptureFixture, line: ConversionLine
) -> None:
    rig.serve(lambda: "text")
    pending = await rig.upload("p", pending_of="bob")

    gone = await rig.convert(MISSING, pending, MISSING, line=line)

    assert gone == {MISSING, pending}
    refused = {media_id: f"media {media_id} is unknown, expired or not yours" for media_id in (MISSING, pending)}
    assert warnings_of(caplog) == [
        f"media conversion: the preset summarise has a file that is gone: {text}" for text in refused.values()
    ]
    assert (rig.runs.starts, rig.sources) == ([], [])
    assert await rig.outcome(pending) is None
    assert await converted_media(MISSING, [line], gone) == ConvertedMedia(error=refused[MISSING])


async def test_a_picture_a_tool_made_is_not_gone_and_is_left_as_it_is(
    rig: Rig, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def held(media_ids: Sequence[str]) -> frozenset[str]:
        return frozenset(media_ids)

    monkeypatch.setattr("tai42_skeleton.interactions.served_media.outbound_media_ids", held)
    item = MediaItem(kind=MediaKind.IMAGE, url=f"/api/interactions/media/{MISSING}")
    gone = await rig.convert(MISSING)
    assert gone == frozenset()
    assert await with_converted([item], [TO_TEXT], gone) == [item]
    assert (warnings_of(caplog), rig.runs.starts, rig.reads) == ([], [], [])


async def test_a_file_no_line_names_the_format_of_is_left_as_it_is(rig: Rig) -> None:
    rig.serve(lambda: "text")
    media_id = await rig.upload(mime="text/csv")
    assert await rig.convert(media_id) == frozenset()
    assert (rig.runs.starts, rig.reads, await rig.outcome(media_id)) == ([], [], None)
    assert await converted_media(media_id, [TO_TEXT], frozenset()) is None


# -- Which tool converts, and how it is called ------------------------------


@pytest.mark.parametrize(("own", "ran"), [(True, "own"), (False, "everyones")])
async def test_the_owner_s_own_default_runs_before_the_one_for_everyone_whoever_calls(
    rig: Rig, own: bool, ran: str
) -> None:
    for name in ("own", "everyones", "callers"):
        rig.serve(lambda name=name: name, name=name)
    rig.declare("everyones")
    rig.declare("callers", owner="bob")
    if own:
        rig.declare("own", owner="alice")
    first, second = await rig.upload("a"), await rig.upload("b")
    with executing_as(caller_identity("bob")):
        await rig.convert(first, second)
    assert [await rig.content(media_id) for media_id in (first, second)] == [ran.encode()] * 2
    assert rig.reads == [["alice"]]


async def test_the_owner_s_private_tool_is_unknown_under_a_colleague_until_it_is_shared(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared: set[str] = set()

    async def usable(name: str) -> None:
        if acting_principal() not in {"alice", *shared}:
            raise UnreachedToolError(name)

    monkeypatch.setattr("tai42_skeleton.operations.presets.ownership.assert_dispatch_usable", usable)
    rig.serve(lambda: "the text", name="private")
    owners, colleagues = await rig.upload("a"), await rig.upload("b")
    await rig.convert(owners)
    assert await rig.content(owners) == b"the text"
    with executing_as(caller_identity("bob")):
        await rig.convert(colleagues)
        assert await rig.error(colleagues) == "unknown tool: private"
        shared.add("bob")
        await rig.convert(colleagues)
    assert await rig.content(colleagues) == b"the text"


@pytest.mark.parametrize("base", [_BASE_URL, None])
async def test_the_tool_gets_the_file_s_served_reference_under_the_caller_s_identity(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, base: str | None
) -> None:
    if base is not None:
        monkeypatch.setenv("TAI_PUBLIC_BASE_URL", base)
        public_base_url_settings.cache_clear()
    rig.serve(acting_principal)
    media_id = await rig.upload()
    with executing_as(caller_identity("bob")):
        await rig.convert(media_id)
    assert rig.sources == [f"{base or ''}/api/interactions/media/{media_id}"]
    assert await rig.content(media_id) == b"bob"


async def test_a_conversion_is_a_run_of_its_own_under_its_door(rig: Rig) -> None:
    rig.serve(lambda: "text")
    await rig.convert(await rig.upload())
    [start], [end] = rig.runs.starts, rig.runs.terminals
    assert (start["door"], start["tool_name"], start["principal"]) == ("media-conversion", "reader", "alice")
    assert (end["run_id"], end["outcome"], end["error"]) == (start["run_id"], "success", None)
    assert start["started_at"] <= end["ended_at"]


async def test_a_preset_over_a_model_call_converts(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    stores = RigStores()
    bind_rig_stores(monkeypatch, stores)
    stores.script(model_answer("a page about tea"))
    await rig.app.preset_manager.register(
        "describe",
        "model_call",
        {},
        [],
        "d",
        input_schema=TAKES_SOURCE,
        input_map="{input: {text: .source}}",
    )
    rig.declare("describe")
    media_id = await rig.upload()
    await rig.convert(media_id)
    assert await rig.content(media_id) == b"a page about tea"
    [start] = rig.runs.starts
    assert (start["door"], start["preset_name"]) == ("media-conversion", "describe")


# -- What an outcome is kept as ---------------------------------------------


async def test_a_result_that_stands_runs_nothing_and_a_failure_runs_again(rig: Rig) -> None:
    locked = True

    def reads() -> str:
        if locked:
            raise ToolError("the file is locked")
        return "text"

    media_id = await rig.upload()
    rig.serve(reads)
    await rig.convert(media_id)
    assert await rig.error(media_id) == "the file is locked"
    locked = False
    await rig.convert(media_id)
    standing = await rig.outcome(media_id)
    assert await rig.content(media_id) == b"text"
    locked = True
    await rig.convert(media_id)
    assert await rig.outcome(media_id) == standing
    assert len(rig.runs.starts) == 2


@pytest.mark.parametrize(
    ("returned", "kept"),
    [("text", b"text"), ("", b""), ("%PDF-1.7 as a text", b"%PDF-1.7 as a text"), (["one", "two"], b"one\ntwo")],
)
async def test_a_text_is_kept_as_it_is_whatever_the_deployment_accepts(
    rig: Rig, returned: Any, kept: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEDIA_INGEST_DOCUMENT_MIME_ALLOWLIST", '["application/pdf"]')
    monkeypatch.setenv("MEDIA_INGEST_DOCUMENT_NONE_SNIFF_MIME_ALLOWLIST", "[]")
    media_ingest_settings.cache_clear()
    rig.serve(lambda: returned)
    media_id = await rig.upload()
    await rig.convert(media_id)
    assert await rig.content(media_id) == kept
    outcome = await rig.outcome(media_id)
    assert outcome is not None
    assert outcome.media_id is not None
    assert await converted_media(media_id, [TO_TEXT], frozenset()) == ConvertedMedia(
        format=TEXT, tool="reader", url=f"/api/interactions/media/{outcome.media_id}", text=kept.decode()
    )


async def test_a_tool_that_names_a_text_return_has_the_string_itself_kept(rig: Rig) -> None:
    @rig.app.tools.tool(force=True)
    async def typed(source: str) -> str:
        """Read the source."""
        return "4711"

    rig.declare("typed")
    media_id = await rig.upload()
    await rig.convert(media_id)
    assert await rig.content(media_id) == b"4711"


async def test_two_to_formats_of_one_file_never_replace_each_other(rig: Rig) -> None:
    rig.serve(lambda: "text")
    rig.serve(lambda: Image(data=b"a picture", format="png"), name="painter", to_format=PNG)
    media_id = await rig.upload()
    await rig.convert(media_id)
    await rig.convert(media_id, line=TO_PNG)
    assert await rig.content(media_id) == b"text"
    assert await rig.content(media_id, TO_PNG) == b"a picture"
    shown = await converted_media(media_id, [TO_PNG], frozenset())
    assert shown is not None
    assert (shown.format, shown.tool, shown.text) == (PNG, "painter", None)


async def test_two_places_at_once_hand_on_the_first_result_written(rig: Rig) -> None:
    both, held = asyncio.Event(), {"first": asyncio.Event(), "second": asyncio.Event()}

    @rig.app.tools.tool(force=True)
    async def reader(source: str) -> str:
        """Answer in the place's words once the place is let on."""
        rig.sources.append(source)
        if len(rig.sources) == 2:
            both.set()
        name = acting_principal()
        assert name is not None
        await park_until(held[name])
        return name

    async def place(name: str) -> None:
        with executing_as(caller_identity(name)):
            await rig.convert(media_id)
        held["second"].set()

    rig.declare("reader")
    media_id = await rig.upload()
    stored: list[str] = []
    drop = convert.drop_media_claim

    async def dropped(result_id: str, **claim: Any) -> None:
        stored.append(result_id)
        await drop(result_id, **claim)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(convert, "drop_media_claim", dropped)
        running = [asyncio.create_task(place(name)) for name in held]
        await wait_reached(both, "both places' runs of the tool")
        held["first"].set()
        await asyncio.gather(*running)
    assert await rig.content(media_id) == b"first"
    [lost] = stored
    with pytest.raises(MediaNotFoundError):
        await load_served_media(lost, max_bytes=None)


async def test_no_outcome_is_written_on_a_file_that_went_while_its_tool_ran(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    @rig.app.tools.tool(force=True)
    async def reader(source: str) -> str:
        """Answer once the file is gone."""
        await rig.files.delete(media_id)
        return "text"

    rig.declare("reader")
    media_id = await rig.upload()
    assert await rig.convert(media_id) == {media_id}
    assert await rig.files.get(media_id) is None
    [warning] = warnings_of(caplog)
    assert "has a file that is gone" in warning


async def test_an_attachment_shows_the_outcome_its_line_names(rig: Rig) -> None:
    rig.serve(lambda: "text")
    media_id = await rig.upload()
    await rig.convert(media_id)
    ours = MediaItem(kind=MediaKind.DOCUMENT, url=f"/api/interactions/media/{media_id}")
    others = MediaItem(kind=MediaKind.DOCUMENT, url=f"https://other.example.com/{media_id}")
    shown = await with_converted([ours, others], [TO_TEXT], frozenset())
    assert shown == [
        ours.model_copy(update={"converted": await converted_media(media_id, [TO_TEXT], frozenset())}),
        others,
    ]
    assert shown[0].converted is not None
    assert ours.converted is None
    assert await with_converted([ours], [TO_PNG], frozenset()) == [ours]
    assert await with_converted([ours], [], frozenset()) == [ours]


# -- A conversion that fails -------------------------------------------------


def _picture(data: str) -> ImageContent:
    return ImageContent(type="image", data=data, mimeType=PNG)


def _raises(exc: Exception) -> Callable[[], Any]:
    def fail() -> Any:
        raise exc

    return fail


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (_raises(ToolError("the file is locked")), "the file is locked"),
        (
            lambda: CallToolResult(content=[TextContent(type="text", text="upstream down")], isError=True),
            "upstream down",
        ),
        (
            _raises(SeveralConnectionsHeldError("alice has several connections: name one")),
            "alice has several connections: name one",
        ),
        (lambda: {"total": 12}, "the tool reader gave no text"),
        (lambda: "x" * 11, "the tool reader gave a result of 11 bytes, over the 10-byte cap"),
    ],
    ids=["raise", "error answer", "several connections", "no result", "too large"],
)
async def test_a_failure_is_its_file_s_alone_with_one_warning(
    rig: Rig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: Callable[[], Any],
    error: str,
) -> None:
    monkeypatch.setenv("MEDIA_INGEST_MAX_DOCUMENT_BYTES", "10")
    media_ingest_settings.cache_clear()
    failing, converted = await rig.upload("a"), await rig.upload("b")
    rig.serve(lambda: answer() if rig.sources[-1].endswith(failing) else "text")
    assert await rig.convert(failing, converted) == frozenset()
    assert await rig.error(failing) == error
    assert await rig.content(converted) == b"text"
    assert warnings_of(caplog) == [failed_words(failing, error)]
    assert await converted_media(failing, [TO_TEXT], frozenset()) == ConvertedMedia(
        format=TEXT, tool="reader", error=error
    )


@pytest.mark.parametrize(
    ("answer", "line", "error"),
    [
        (_raises(ToolError("the file is locked")), TO_TEXT, "the file is locked"),
        (
            lambda: CallToolResult(content=[TextContent(type="text", text="upstream down")], isError=True),
            TO_TEXT,
            "upstream down",
        ),
        (lambda: {"total": 12}, TO_TEXT, "the tool reader gave no text"),
        (lambda: "x" * 11, TO_TEXT, "the tool reader gave a result of 11 bytes, over the 10-byte cap"),
        (lambda: "a text", TO_PNG, "the tool reader gave no file of the format PNG image"),
        (
            lambda: [_picture("b25l"), _picture("dHdv")],
            TO_PNG,
            "the tool reader gave 2 files of the format PNG image, not one",
        ),
        (lambda: _picture("no base64!"), TO_PNG, "the tool reader gave a file that is not valid base64"),
    ],
    ids=["raise", "error answer", "no text", "too large", "no file", "two files", "no base64"],
)
@pytest.mark.parametrize("nested", [False, True], ids=["own run", "a preset's run"])
async def test_a_failed_conversion_is_a_failed_run_or_a_failed_entry_of_the_run_it_is_in(
    rig: Rig,
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[], Any],
    line: ConversionLine,
    error: str,
    nested: bool,
) -> None:
    monkeypatch.setenv("MEDIA_INGEST_MAX_DOCUMENT_BYTES", "10")
    media_ingest_settings.cache_clear()
    rig.serve(answer, to_format=line.to_format)
    media_id = await rig.upload()
    await convert_in(rig, media_id, nested=nested, line=line)
    assert await rig.error(media_id, line) == error
    assert run_error(rig, nested=nested) == error


async def test_a_tool_out_of_time_is_the_file_s_failure(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    @rig.app.tools.tool(force=True)
    async def reader(source: str) -> str:
        """Wait until cancelled."""
        await asyncio.Event().wait()
        return "never"

    monkeypatch.setattr(turn_budget, "turn_settings", lambda: TurnSettings(timeout_seconds=0.05))
    rig.declare("reader")
    media_id = await rig.upload()
    await rig.convert(media_id)
    error = await rig.error(media_id)
    assert error is not None
    assert "0.05" in error
    assert rig.runs.outcomes == ["error"]


@pytest.mark.parametrize("nested", [False, True], ids=["own run", "a preset's run"])
@pytest.mark.parametrize(
    ("asked", "refusal"),
    [
        ("tai42_skeleton.operations.presets.ownership.assert_dispatch_usable", UnreachedToolError("reader")),
        (
            "tai42_skeleton.authz.execution.authorize_bound_dispatch",
            PermissionDeniedError("alice may not run reader"),
        ),
    ],
    ids=["private tool", "authorization"],
)
async def test_a_refused_identity_is_the_file_s_failure_with_no_run_and_no_entry(
    rig: Rig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    asked: str,
    refusal: Exception,
    nested: bool,
) -> None:
    async def refuse(name: str, *_arguments: Any) -> None:
        if name == "reader":
            raise refusal

    monkeypatch.setattr(asked, refuse)
    rig.serve(lambda: "text")
    media_id = await rig.upload()
    await convert_in(rig, media_id, nested=nested)
    assert await rig.error(media_id) == str(refusal)
    assert warnings_of(caplog) == [failed_words(media_id, str(refusal))]
    assert rig.sources == []
    assert [(end["outcome"], end["calls"]) for end in rig.runs.terminals] == ([("success", [])] if nested else [])


async def test_a_pair_with_no_conversion_or_whose_tool_is_not_loaded_fails_with_no_run(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    media_id = await rig.upload()
    undeclared, unloaded = "no conversion is declared for PDF to Text", "the tool absent is not loaded"
    await rig.convert(media_id)
    assert await converted_media(media_id, [TO_TEXT], frozenset()) == ConvertedMedia(format=TEXT, error=undeclared)
    rig.declare("absent")
    await rig.convert(media_id)
    assert await converted_media(media_id, [TO_TEXT], frozenset()) == ConvertedMedia(
        format=TEXT, tool="absent", error=unloaded
    )
    assert warnings_of(caplog) == [failed_words(media_id, undeclared), failed_words(media_id, unloaded)]
    assert rig.runs.starts == []


async def test_a_default_that_is_on_the_call_chain_fails_with_no_run_of_its_own(rig: Rig) -> None:
    @rig.app.tools.tool(force=True)
    async def reader(source: str) -> str:
        """Convert the file it was called with."""
        await rig.convert(media_id)
        return "went on"

    rig.declare("reader")
    media_id = await rig.upload()
    with state_context(StateContext(door="api:tools", candidates=None, thread=None)):
        assert await rig.app.tools.run_tool("reader", {"source": "x"}) == "went on"
    assert await rig.error(media_id) == "reader cannot convert the file it was called with"
    [end] = rig.runs.terminals
    assert end["calls"] == []


async def test_a_cancel_ends_the_tool_and_writes_nothing(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    running = asyncio.Event()

    @rig.app.tools.tool(force=True)
    async def reader(source: str) -> str:
        """Wait until cancelled."""
        rig.sources.append(source)
        running.set()
        await asyncio.Event().wait()
        return "never"

    rig.declare("reader")
    media_ids = [await rig.upload("a"), await rig.upload("b")]
    converting = asyncio.create_task(rig.convert(*media_ids))
    await wait_reached(running, "the converting tool")
    converting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await converting
    assert rig.runs.outcomes == ["aborted"]
    assert len(rig.sources) == 1
    assert [await rig.outcome(media_id) for media_id in media_ids] == [None, None]
    assert warnings_of(caplog) == []
