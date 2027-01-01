"""A preset converts its caller's files before its base runs, over neutral tools dispatched by the platform's own app.

What the input map reads is what the base tool ``echo`` answers. The files and their results are kept on an in-process
Redis and an in-memory storage, and each run is read off the row the runs index is given.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Annotated, Any

import pytest
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field
from tai42_contract.access_control import acting_principal
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX
from tai42_contract.presets import PresetInputSchemaSupport, PresetOwnership
from tai42_contract.states import StateContext

from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions.served_media import load_served_media
from tai42_skeleton.media_formats import convert
from tai42_skeleton.presets.store import PresetStoreView
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.binding import in_process_run
from tai42_skeleton.tools.binding.in_process_run import in_process_body

from ...media_formats._converting import MISSING, PDF, TEXT, TO_TEXT, Rig, converting, warnings_of

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "preset_manager_restored")

_KEY = "reports/a.pdf"
_OUTSIDE = "https://elsewhere.example.com/a.pdf"

_FILE = {"type": "string", "x-tai42-attachment": True}
_ONE = {"type": "object", "properties": {"document": _FILE}, "required": ["document"]}
_LIST = {"type": "object", "properties": {"documents": {"type": "array", "items": _FILE}}}
_MEMBER = {
    "type": "object",
    "properties": {"report": {"type": "object", "properties": {"document": _FILE, "note": {"type": "string"}}}},
}

#: An input map that hands the base what it reads of the files.
_READ = "{payload: $converted}"

_MarkedText = Annotated[str, Field(json_schema_extra={"x-tai42-attachment": True})]


class _Report(BaseModel):
    """An object with a marked member."""

    document: _MarkedText
    note: str


def _refused(media_id: str) -> str:
    return f"media {media_id} is unknown, expired or not yours"


@dataclass
class _PresetRig(Rig):
    """The converting platform called by ``alice``, whose presets are ``olga``'s, and what the presets' runs did."""

    owner_reads: list[str] = field(default_factory=list)
    given: list[dict[str, Any]] = field(default_factory=list)

    async def stored(self, media_id: str) -> InboundMediaMeta:
        """The file's record."""
        meta = await self.files.get(media_id)
        assert meta is not None
        return meta

    async def result_url(self, media_id: str) -> str:
        """The served reference of the file's text."""
        return f"{MEDIA_ROUTE_PREFIX}{(await self.stored(media_id)).converted[TEXT].media_id}"

    async def preset(self, base_tool: str = "echo", fixed: dict[str, Any] | None = None, **fields: Any) -> None:
        """Register the preset ``p`` over ``base_tool`` with the one line."""
        await self.app.preset_manager.register("p", base_tool, fixed or {}, [], "d", conversions=[TO_TEXT], **fields)

    async def call(self, name: str = "p", **arguments: Any) -> Any:
        """Call the tool ``name`` through a door."""
        with state_context(StateContext(door="api:tools", candidates=None, thread=None)):
            return await self.app.tools.run_tool(name, arguments)


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_PresetRig]:
    async with converting(monkeypatch) as base:
        served = _PresetRig(base.app, base.runs, base.files, base.declared, base.reads, base.sources)
        app = served.app

        async def owned(_store: PresetStoreView, name: str) -> PresetOwnership:
            served.owner_reads.append(name)
            return PresetOwnership(owner="olga")

        monkeypatch.setattr(PresetStoreView, "preset_ownership", owned)

        @app.tools.tool(force=True)
        async def broken(source: str) -> str:
            """Fail on the source."""
            raise ToolError("the file is locked")

        @app.tools.tool(force=True)
        async def whose(source: str) -> str:
            """Name who runs it."""
            return str(acting_principal())

        @app.tools.tool(force=True)
        async def echo(payload: Any = None) -> Any:
            """Answer the payload."""
            return payload

        @app.tools.tool(force=True)
        async def send(document: _MarkedText, others: list[_MarkedText] | None = None) -> str:
            """Take files."""
            served.given.append({"document": document, "others": others})
            return "sent"

        @app.tools.tool(force=True)
        async def send_report(report: _Report) -> str:
            """Take a file inside an object."""
            served.given.append({"report": report.model_dump()})
            return "sent"

        served.serve(lambda: "Total 12")
        yield served


def test_no_converter_is_answered_before_one_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(in_process_run, "_preset_file_converter", None)
    with pytest.raises(RuntimeError, match="preset_file_converter is not installed"):
        in_process_run.preset_file_converter()


# -- what the input map reads -------------------------------------------------


@pytest.mark.parametrize("prefix", ["", MEDIA_ROUTE_PREFIX], ids=["media id", "served link"])
async def test_the_map_reads_a_converted_file_under_its_reference_as_the_caller_wrote_it(
    rig: _PresetRig, prefix: str
) -> None:
    media_id = await rig.upload()
    await rig.preset(input_schema=_ONE, input_map=_READ)
    assert await rig.call(document=f"{prefix}{media_id}") == {
        f"{prefix}{media_id}": {
            "format": TEXT,
            "tool": "reader",
            "url": await rig.result_url(media_id),
            "text": "Total 12",
            "error": None,
        }
    }


async def test_a_file_written_in_two_ways_has_a_key_for_each_and_is_converted_once(rig: _PresetRig) -> None:
    media_id = await rig.upload()
    link = f"{MEDIA_ROUTE_PREFIX}{media_id}"
    await rig.preset(input_schema=_LIST, input_map="{payload: ($converted | map_values(.text))}")
    assert await rig.call(documents=[media_id, link]) == {media_id: "Total 12", link: "Total 12"}
    assert len(rig.sources) == 1


async def test_a_map_reads_the_text_of_each_file_of_a_list_and_null_where_no_line_names_the_format(
    rig: _PresetRig,
) -> None:
    pdf, csv = await rig.upload("a"), await rig.upload("b", mime="text/csv")
    input_map = "{payload: {texts: [.documents[] | $converted[.].text], keys: ($converted | keys)}}"
    await rig.preset(input_schema=_LIST, input_map=input_map)
    assert await rig.call(documents=[pdf, csv]) == {"texts": ["Total 12", None], "keys": [pdf]}


async def test_a_failure_is_read_as_its_error_beside_a_null_text_and_its_warning_names_the_preset(
    rig: _PresetRig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.declare("broken")
    media_id = await rig.upload()
    await rig.preset(input_schema=_ONE, input_map=_READ)
    with caplog.at_level(logging.WARNING, logger=convert.__name__):
        answered = await rig.call(document=media_id)
    assert answered == {
        media_id: {"format": TEXT, "tool": "broken", "url": None, "text": None, "error": "the file is locked"}
    }
    [warning] = warnings_of(caplog)
    assert warning.startswith("media conversion: the preset p has a file that was not converted: ")


async def test_a_file_that_is_gone_and_another_s_upload_are_read_as_their_error_and_the_base_runs(
    rig: _PresetRig,
) -> None:
    others = await rig.upload("b", pending_of="bob")
    await rig.preset(input_schema=_LIST, input_map="{payload: ($converted | map_values({text, error}))}")
    assert await rig.call(documents=[MISSING, others]) == {
        media_id: {"text": None, "error": _refused(media_id)} for media_id in (MISSING, others)
    }
    assert rig.sources == []
    assert (await rig.stored(others)).pending is True


# -- which files --------------------------------------------------------------


@pytest.mark.parametrize("schema", [_ONE, _MEMBER, _LIST], ids=["an argument", "a member", "an item"])
async def test_a_file_is_converted_at_each_place_the_preset_s_own_schema_marks(
    rig: _PresetRig, schema: dict[str, Any]
) -> None:
    media_id = await rig.upload()
    arguments = {
        "document": {"document": media_id},
        "report": {"report": {"document": media_id, "note": MISSING}},
        "documents": {"documents": [media_id]},
    }
    [argument] = schema["properties"]
    await rig.preset(input_schema=schema, input_map="{payload: ($converted | map_values(.text))}")
    assert await rig.call(**arguments[argument]) == {media_id: "Total 12"}


async def test_a_preset_with_no_schema_converts_at_its_base_s_marks_and_hands_on_the_originals(rig: _PresetRig) -> None:
    first, second = await rig.upload("a"), await rig.upload("b")
    await rig.preset("send")
    given = {"document": first, "others": [second]}
    assert await rig.call(**given) == "sent"
    assert rig.given == [given]
    assert [(await rig.stored(media_id)).converted[TEXT].tool for media_id in (first, second)] == ["reader"] * 2


async def test_a_preset_with_no_schema_converts_at_a_mark_on_a_member_of_its_base_s_object(rig: _PresetRig) -> None:
    media_id = await rig.upload()
    await rig.preset("send_report")
    report = {"document": media_id, "note": MISSING}
    assert await rig.call(report=report) == "sent"
    assert rig.given == [{"report": report}]
    assert (await rig.stored(media_id)).converted[TEXT].tool == "reader"
    assert len(rig.sources) == 1


async def test_a_fixed_value_a_storage_key_and_an_outside_address_are_left_as_they_are(rig: _PresetRig) -> None:
    fixed = await rig.upload()
    await rig.preset("send", {"document": fixed})
    assert await rig.call(others=[_KEY, _OUTSIDE]) == "sent"
    assert rig.given == [{"document": fixed, "others": [_KEY, _OUTSIDE]}]
    assert rig.sources == []
    assert (await rig.stored(fixed)).converted == {}


async def test_a_tool_called_directly_converts_nothing(rig: _PresetRig) -> None:
    media_id = await rig.upload()
    assert await rig.call("send", document=media_id) == "sent"
    assert rig.sources == []


# -- whose upload, whose list, whose run ---------------------------------------


async def test_the_caller_s_own_pending_upload_is_bound_to_the_run_and_converted(rig: _PresetRig) -> None:
    media_id = await rig.upload(pending_of="alice")
    await rig.preset(input_schema=_ONE, input_map="{payload: $converted[.document].text}")
    assert await rig.call(document=media_id) == "Total 12"
    [start] = rig.runs.starts
    stored = await rig.stored(media_id)
    assert (stored.pending, stored.bound_record_id) == (False, start["run_id"])


async def test_the_owner_s_list_picks_the_tool_and_the_caller_runs_it(rig: _PresetRig) -> None:
    rig.declare("whose", owner="olga")
    rig.declare("broken", owner="alice")
    media_id = await rig.upload()
    await rig.preset(input_schema=_ONE, input_map="{payload: $converted[.document].text}")
    assert await rig.call(document=media_id) == "alice"


async def test_a_conversion_is_an_entry_of_the_preset_s_run(rig: _PresetRig) -> None:
    await rig.preset(input_schema=_ONE, input_map=_READ)
    await rig.call(document=await rig.upload())
    [start], [end] = rig.runs.starts, rig.runs.terminals
    assert (start["tool_name"], end["outcome"]) == ("p", "success")
    assert [(entry["name"], entry["ok"]) for entry in end["calls"]] == [("reader", True)]


async def test_a_preset_that_is_its_own_pair_s_default_fails_the_file_and_runs_nothing(rig: _PresetRig) -> None:
    default = rig.declared[None, PDF, TEXT]
    rig.declared[None, PDF, TEXT] = default.model_copy(update={"tool": "p", "file_argument": "document"})
    media_id = await rig.upload()
    await rig.preset(input_schema=_ONE, input_map="{payload: $converted[.document].error}")
    assert await rig.call(document=media_id) == "p cannot convert the file it was called with"
    [end] = rig.runs.terminals
    assert end["calls"] == []


# -- what it costs -------------------------------------------------------------


async def test_a_second_call_with_the_file_runs_no_conversion(rig: _PresetRig) -> None:
    media_id = await rig.upload()
    await rig.preset(input_schema=_ONE, input_map="{payload: $converted[.document].text}")
    assert [await rig.call(document=media_id) for _ in range(2)] == ["Total 12"] * 2
    assert len(rig.sources) == 1


@pytest.mark.parametrize("input_map", [None, "{payload: $converted[.document].text}"], ids=["no map", "a map"])
async def test_a_result_s_text_is_loaded_only_for_an_input_map(
    rig: _PresetRig, monkeypatch: pytest.MonkeyPatch, input_map: str | None
) -> None:
    loaded: list[str] = []

    async def load(media_id: str, *, max_bytes: int | None) -> Any:
        loaded.append(media_id)
        return await load_served_media(media_id, max_bytes=max_bytes)

    monkeypatch.setattr(convert, "load_served_media", load)
    rig.app.presets.register_input_schema_support("echo", PresetInputSchemaSupport(payload_arg="payload"))
    media_id = await rig.upload()
    await rig.preset(input_schema=_ONE, input_map=input_map)
    answered = await rig.call(document=media_id)
    result_id = (await rig.stored(media_id)).converted[TEXT].media_id
    assert result_id is not None
    if input_map is None:
        assert (answered, loaded) == ({"document": media_id}, [])
    else:
        assert (answered, loaded) == ("Total 12", [result_id])


async def test_a_run_of_a_preset_with_lines_reads_its_owner_once(rig: _PresetRig) -> None:
    media_id = await rig.upload()
    await rig.preset(input_schema=_ONE, input_map="{payload: $converted[.document].text}")
    body = in_process_body("p", await rig.app.tools.get_tool("p"), rig.app.fastmcp)
    rig.owner_reads.clear()
    assert await body({"document": media_id}) == "Total 12"
    assert rig.owner_reads == ["p"]
