"""A tool result JSON cannot encode is refused with a named error at the shared seam.

``find_unencodable_place`` is the one pure detector every door shares: it walks a reduced
JSON-native value and returns the dotted JSON path of the first place a door cannot write: a
``str`` holding a lone UTF-16 surrogate — the value ``to_jsonable_python`` passes through but the
wire encode ``str.encode("utf-8")`` refuses — or a container past the deepest answer. The
``run_tool`` seam calls it after the result is reduced and raises a named
:class:`ToolResultEncodingError` (tool + path), so every door that flows through the seam refuses
loudly instead of reaching its encode.
"""

import asyncio
import subprocess
import sys
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Self

import meteorjson
import pytest
from fastmcp.tools.base import ToolResult
from mcp.types import ImageContent, TextContent
from pydantic import BaseModel
from tai42_contract.interactions import ResumeBuffered, RunEnd, SuspendedInteraction
from tai42_contract.secrets import SecretValue
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tests.tools._answer_cases import Spelled

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import run_value
from tai42_skeleton.tools.run_value import (
    ToolResultEncodingError,
    UnencodableLeafError,
    _walk_unencodable_place,
    find_unencodable_place,
    serialize_tool_result,
)

pytestmark = pytest.mark.usefixtures("door_context", "as_the_platform")

# A real lone high surrogate: a Python ``str`` code point in U+D800-U+DFFF that
# ``json.dumps(...).encode("utf-8")`` rejects with "surrogates not allowed".
_LONE_SURROGATE = "\ud83d"


class _SurrogateKeyModel(BaseModel):
    """A model whose ``data`` field is a dict keyed by a surrogate — un-encodable, not deep-walked."""

    data: dict


class _KeyedModel(BaseModel):
    """A leaf whose mapping takes any hashable key."""

    data: dict[Any, str]


@dataclass
class _KeyedDataclass:
    """A leaf whose mapping takes any hashable key."""

    data: dict[Any, str]


class _Coordinate(bytes, Enum):
    """An enum of bytes whose member has a number as its value."""

    P = (b"\x01", 1)

    def __new__(cls, content: bytes, value: int) -> Self:
        member = bytes.__new__(cls, content)
        member._value_ = value
        return member


class _LabelledDict(dict, Enum):
    """A dict whose member has a text as its value."""

    P = ({"k": 1}, "lab")

    def __new__(cls, content: dict[str, int], value: str) -> Self:
        member = dict.__new__(cls)
        member._value_ = value
        return member

    def __init__(self, content: dict[str, int], value: str) -> None:
        self.update(content)


class _LabelledList(list, Enum):
    """A list whose member has a text as its value."""

    P = ([1, 2], "lab")

    def __new__(cls, content: list[int], value: str) -> Self:
        member = list.__new__(cls)
        member._value_ = value
        return member

    def __init__(self, content: list[int], value: str) -> None:
        self.extend(content)


class _LabelledTuple(tuple, Enum):
    """A tuple whose member has a text as its value."""

    P = ((1, 2), "lab")

    def __new__(cls, *given: Any) -> Self:
        # ``Enum`` hands a tuple's member all it was given as one argument.
        [(content, value)] = given
        member = tuple.__new__(cls, content)
        member._value_ = value
        return member


class _LabelledSet(frozenset, Enum):
    """A frozenset whose member has a text as its value."""

    P = (frozenset({1}), "lab")

    def __new__(cls, content: frozenset[int], value: str) -> Self:
        member = frozenset.__new__(cls, content)
        member._value_ = value
        return member


class _Spelling(Enum):
    """An enum of bytes, mixed with no type."""

    TEXT = b"hi"
    NO_TEXT = b"\xff"


# -- find_unencodable_place (the pure detector) --------------------------------


def test_detector_finds_surrogate_in_scalar() -> None:
    assert find_unencodable_place(_LONE_SURROGATE) == "$"


def test_detector_none_for_clean_value_including_a_real_emoji() -> None:
    # A real multi-byte emoji is a single non-surrogate code point — encodable, not flagged.
    assert find_unencodable_place({"a": 1, "b": ["ok", "😀", {"c": "plain"}]}) is None


def test_detector_names_the_path_through_dict_and_list() -> None:
    value = {"items": [{"name": "ok"}, {"name": _LONE_SURROGATE}]}
    assert find_unencodable_place(value) == "$.items[1].name"


def test_detector_short_circuits_on_the_first_hit() -> None:
    # Two offending leaves: the walk returns the FIRST in document order, never the second.
    value = {"a": _LONE_SURROGATE, "b": _LONE_SURROGATE}
    assert find_unencodable_place(value) == "$.a"


def test_detector_descends_into_a_secret_and_names_the_field_not_the_value() -> None:
    # A door that reveals the secret later would encode the surrogate; the detector reveals
    # it here and names the FIELD path — never the value.
    value = {"token": SecretValue(_LONE_SURROGATE)}
    assert find_unencodable_place(value) == "$.token"


def test_detector_flags_a_surrogate_dict_key_named_ascii_safely() -> None:
    # A KEY holding a surrogate is un-encodable exactly as a value is; it is named via
    # ``ascii()`` so the path itself carries no surrogate and stays encodable.
    path = find_unencodable_place({_LONE_SURROGATE: "ok"})
    assert path == f"$.{_LONE_SURROGATE!a}"
    assert path is not None
    path.encode("utf-8")  # the path is ASCII-safe — no surrogate leaks into it


def test_detector_flags_a_surrogate_dict_key_nested_in_a_list() -> None:
    path = find_unencodable_place({"items": ["ok", {_LONE_SURROGATE: "v"}]})
    assert path == f"$.items[1].{_LONE_SURROGATE!a}"
    assert path is not None
    path.encode("utf-8")


def test_detector_names_the_first_container_past_the_deepest_answer() -> None:
    assert find_unencodable_place(_nested(251, "ok")) is None
    assert find_unencodable_place(_nested(252, "ok")) == "$" + "[0]" * 251


def test_detector_names_a_place_in_a_value_that_holds_itself() -> None:
    itself: dict[str, object] = {}
    itself["k"] = itself
    assert find_unencodable_place(itself) == "$" + ".k" * 251


def test_reducer_signals_an_unencodable_model_leaf_with_its_path() -> None:
    # A leaf ``to_jsonable_python`` cannot render (a model holding a surrogate dict key) surfaces
    # as ``UnencodableLeafError`` carrying the leaf's path — without deep-reducing the model.
    with pytest.raises(UnencodableLeafError) as top:
        serialize_tool_result(_SurrogateKeyModel(data={_LONE_SURROGATE: "v"}))
    assert top.value.path == "$"

    with pytest.raises(UnencodableLeafError) as nested:
        serialize_tool_result({"payload": _SurrogateKeyModel(data={_LONE_SURROGATE: "v"})})
    assert nested.value.path == "$.payload"
    assert str(nested.value) == "result leaf at $.payload cannot be JSON-encoded"


def test_a_refused_key_is_named_by_itself_after_a_good_sibling() -> None:
    bad = object()
    with pytest.raises(UnencodableLeafError) as refused:
        serialize_tool_result({"o": {"fine": 1, bad: 2}})
    assert refused.value.path == f"$.o.{bad}"


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ([1, SecretValue({"a": [0, object()]})], "$[1].a[1]"),
        (RunEnd(run_delivery_id="rd-1", result={"a": [object()]}), "$.result.a[0]"),
        ({"a": [b"x", meteorjson.Fragment(b"1")]}, "$.a[1]"),
        ([1, meteorjson.Fragment(b"1")], "$[1]"),
        ({"a": {frozenset({1}): 1}}, "$.a.frozenset({1})"),
        ({"a": [_Spelling.NO_TEXT]}, "$.a[0]"),
    ],
    ids=[
        "inside-a-secret",
        "below-a-run-end",
        "raw-json-beside-bytes",
        "raw-json-alone",
        "a-key-no-encoder-writes",
        "an-enum-of-no-text",
    ],
)
def test_an_unknown_leaf_is_refused_at_its_place(value: object, path: str) -> None:
    with pytest.raises(UnencodableLeafError) as refused:
        serialize_tool_result(value)
    assert refused.value.path == path


@pytest.mark.parametrize(
    ("member", "value"),
    [
        (_Coordinate.P, 1),
        (_LabelledDict.P, "lab"),
        (_LabelledList.P, "lab"),
        (_LabelledTuple.P, "lab"),
        (_LabelledSet.P, "lab"),
        (Spelled.HI, "hi"),
        (_Spelling.TEXT, "hi"),
    ],
    ids=["bytes", "dict", "list", "tuple", "frozenset", "bytes-as-its-value", "no-mixin"],
)
def test_an_enum_member_is_its_value_alone_and_beside_a_walked_one(member: Enum, value: object) -> None:
    assert serialize_tool_result(member) == value
    assert serialize_tool_result([member, datetime(2026, 1, 2, tzinfo=UTC)]) == [value, "2026-01-02T00:00:00Z"]


def test_an_enum_member_as_a_key_is_its_value() -> None:
    assert serialize_tool_result({_Coordinate.P: 1}) == {"1": 1}


@pytest.mark.parametrize("holding", [deque, lambda items: (item for item in items)], ids=["deque", "generator"])
def test_bytes_in_an_inner_deque_or_generator_are_base64(holding: Callable[[list[bytes]], object]) -> None:
    assert serialize_tool_result({"a": holding([b"hi", b"\xff"])}) == {"a": ["aGk=", "/w=="]}


@pytest.mark.parametrize("innermost", [[], [1]], ids=["empty", "holding-a-value"])
def test_the_252nd_container_is_refused_whatever_it_holds(innermost: list[int]) -> None:
    with pytest.raises(UnencodableLeafError) as refused:
        serialize_tool_result(_nested(251, innermost))
    assert refused.value.path == "$" + "[0]" * 251


# An encoder given a value it does not survive ends the interpreter, which no test of this process would report.
def _run_alone(*program: str) -> subprocess.CompletedProcess[str]:
    """Run the parts of ``program``, in their order, as one program in an interpreter of its own."""
    return subprocess.run(
        [sys.executable, "-c", "\n".join(program)],
        capture_output=True,
        text=True,
        timeout=WAIT_TIMEOUT_S,
        check=False,
    )


_UNREADABLE_MEMBER = """
from enum import Enum


class Unreadable(Enum):
    P = 1

    @property
    def value(self):
        {body}
"""

_ANSWERING_THE_MEMBER = """
from tai42_skeleton.tools.run_value import ToolResultEncodingError, tool_run_value

try:
    tool_run_value("probe", [Unreadable.P])
except ToolResultEncodingError as refusal:
    print(refusal.json_path)
"""

_CHECKING_THE_MEMBER = """
from tai42_skeleton.tools.run_value import find_unencodable_place

print(find_unencodable_place([Unreadable.P]))
"""

_UNREADABLE_BODIES = pytest.mark.parametrize(
    "body", ['raise ValueError("own")', "return self"], ids=["raising", "itself"]
)


@_UNREADABLE_BODIES
def test_a_member_whose_value_cannot_be_read_is_refused_at_its_place(body: str) -> None:
    done = _run_alone(_UNREADABLE_MEMBER.format(body=body), _ANSWERING_THE_MEMBER)
    assert (done.returncode, done.stdout.strip()) == (0, "$[0]"), done.stderr


@_UNREADABLE_BODIES
def test_the_check_of_an_answer_survives_a_member_whose_value_cannot_be_read(body: str) -> None:
    done = _run_alone(_UNREADABLE_MEMBER.format(body=body), _CHECKING_THE_MEMBER)
    assert (done.returncode, done.stdout.strip()) == (0, "None"), done.stderr


# How far an encoder's buffer is filled when the lists begin decides whether their closing overruns it.
_LISTS_BEHIND_ZEROS = """
def lists_behind(zeros):
    value = 0
    for _ in range(200):
        value = [value]
    return [0] * zeros + [value]
"""

_ANSWERING_THE_LISTS = """
from tai42_skeleton.tools.run_value import tool_run_value

for zeros in range(200, 340):
    value = lists_behind(zeros)
    for _ in range(20):
        assert tool_run_value("probe", value) == value
print("answered")
"""

_SERVING_THE_LISTS = """
import asyncio
import json
import os

os.environ["ACCESS_CONTROL_ENABLE"] = "false"

from fastmcp import Client
from tai42_contract.app import tai42_app

from tai42_skeleton.app.build import build_app
from tai42_skeleton.app.bus.models import WorkerKind
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL
from tai42_skeleton.manifest import Manifest


async def main(app):
    async with app.app_context(Manifest.model_validate({})):
        app.tools.tool(force=True, name="probe")(lists_behind)
        async with Client(app._fast_mcp) as client:
            for zeros in range(200, 340):
                answer = await client.call_tool("probe", {"zeros": zeros})
                assert json.loads(answer.content[0].text) == lists_behind(zeros)


app = build_app()
app._bus = app._build_bus(WorkerKind.serve)
with tai42_app.bound(app), execution_identity_scope(INTERNAL_PRINCIPAL):
    asyncio.run(main(app))
print("answered")
"""


@pytest.mark.parametrize("program", [_ANSWERING_THE_LISTS, _SERVING_THE_LISTS], ids=["reduction", "mcp-client"])
def test_lists_nested_deep_behind_other_items_are_answered(program: str) -> None:
    done = _run_alone(_LISTS_BEHIND_ZEROS, program)
    assert (done.returncode, done.stdout.strip()) == (0, "answered"), done.stderr


# -- what the reduction runs ------------------------------------------------


def _refuse_a_call(*_: object, **__: object) -> None:
    raise AssertionError("this is not needed for the answer")


def test_a_walked_answer_builds_no_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_value, "_child_path", _refuse_a_call)
    returned = {"rows": [{"at": datetime(2026, 1, 2, tzinfo=UTC), "raw": b"\xfb\xff", "n": [1, {"k": "v"}]}]}

    assert serialize_tool_result(returned) == {
        "rows": [{"at": "2026-01-02T00:00:00Z", "raw": "+/8=", "n": [1, {"k": "v"}]}]
    }


# -- the run_tool seam ------------------------------------------------------


def _dispatch(tool_fn: Callable[[], object], *, pauses: bool = False) -> object:
    """Register ``tool_fn`` (declared able to pause when ``pauses``) on a fresh app and dispatch it via ``run_tool``."""

    async def run() -> object:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True, meta={TOOL_META_PAUSES: True} if pauses else None)(tool_fn)
            return await app.tools.run_tool(tool_fn.__name__, {})

    return asyncio.run(run())


async def emit_scalar() -> str:
    """A tool whose scalar return holds a lone surrogate."""
    return _LONE_SURROGATE


async def emit_nested() -> dict:
    """A tool whose nested dict value holds a lone surrogate."""
    return {"outer": {"inner": _LONE_SURROGATE}}


async def emit_list() -> dict:
    """A tool whose list element holds a lone surrogate."""
    return {"items": ["ok", _LONE_SURROGATE]}


async def emit_secret() -> dict:
    """A tool whose wrapped-secret field, once revealed, holds a lone surrogate."""
    return {"token": SecretValue(_LONE_SURROGATE)}


async def emit_emoji() -> dict:
    """A tool whose return is a real, encodable emoji."""
    return {"emoji": "😀"}


async def emit_park() -> SuspendedInteraction:
    """A tool that async-parks and returns the suspension sentinel."""
    return SuspendedInteraction(interaction_id="i1")


async def emit_surrogate_key() -> dict:
    """A tool whose dict KEY holds a lone surrogate."""
    return {_LONE_SURROGATE: "v"}


async def emit_model_leaf() -> dict:
    """A tool whose result field is a model the encoder cannot render (a surrogate dict key inside)."""
    return {"payload": _SurrogateKeyModel(data={_LONE_SURROGATE: "v"})}


async def emit_buffered() -> ResumeBuffered:
    """A tool that returns the non-terminal resume-buffered park signal."""
    return ResumeBuffered(remaining_ids=["i1"])


@pytest.mark.parametrize(
    ("tool_fn", "expected_path"),
    [
        (emit_scalar, "$"),
        (emit_nested, "$.outer.inner"),
        (emit_list, "$.items[1]"),
        (emit_secret, "$.token"),
    ],
)
def test_seam_raises_named_error_with_tool_and_path(tool_fn: Callable[[], object], expected_path: str) -> None:
    with pytest.raises(ToolResultEncodingError) as excinfo:
        _dispatch(tool_fn)
    assert excinfo.value.tool_name == tool_fn.__name__
    assert excinfo.value.json_path == expected_path
    # The message names the tool and the path, never the offending value.
    assert tool_fn.__name__ in str(excinfo.value)
    assert expected_path in str(excinfo.value)


def test_seam_flags_a_surrogate_key_with_a_safe_encodable_path_and_body() -> None:
    import json

    with pytest.raises(ToolResultEncodingError) as excinfo:
        _dispatch(emit_surrogate_key)
    assert excinfo.value.json_path == f"$.{_LONE_SURROGATE!a}"
    # The error and the JSON body a door builds from it are themselves encodable — no 500
    # from the very refusal that guards against one.
    body = {"error": str(excinfo.value), "tool": excinfo.value.tool_name, "path": excinfo.value.json_path}
    json.dumps(body).encode("utf-8")


def test_seam_flags_an_unencodable_model_leaf_with_the_field_path() -> None:
    import json

    with pytest.raises(ToolResultEncodingError) as excinfo:
        _dispatch(emit_model_leaf)
    assert excinfo.value.json_path == "$.payload"
    body = {"error": str(excinfo.value), "tool": excinfo.value.tool_name, "path": excinfo.value.json_path}
    json.dumps(body).encode("utf-8")


def _image(extra: object) -> ImageContent:
    return ImageContent(type="image", data="aGk=", mimeType="image/png", _meta={"extra": extra})


async def emit_image_with_unwritable_extra() -> ToolResult:
    """A tool whose one image block carries extra data JSON has no form for."""
    return ToolResult(content=[_image(object())])


async def emit_second_image_with_unwritable_extra() -> ToolResult:
    """A tool whose second block carries extra data JSON has no form for."""
    return ToolResult(content=[TextContent(type="text", text="before"), _image({frozenset({1}): 1})])


async def emit_model_with_unwritable_key() -> dict:
    """A tool whose result field is a model holding a mapping under a key no JSON object has."""
    return {"payload": _KeyedModel(data={frozenset({1}): "v"})}


async def emit_dataclass_with_unwritable_key() -> _KeyedDataclass:
    """A tool whose result is a dataclass holding a mapping under a key no JSON object has."""
    return _KeyedDataclass(data={frozenset({1}): "v"})


@pytest.mark.parametrize(
    ("tool_fn", "path"),
    [
        (emit_image_with_unwritable_extra, "$"),
        (emit_second_image_with_unwritable_extra, "$[1]"),
        (emit_model_with_unwritable_key, "$.payload"),
        (emit_dataclass_with_unwritable_key, "$"),
    ],
)
def test_seam_names_the_tool_and_the_place_of_what_no_encoder_writes(tool_fn: Callable[[], object], path: str) -> None:
    with pytest.raises(ToolResultEncodingError) as refused:
        _dispatch(tool_fn)
    assert (refused.value.tool_name, refused.value.json_path) == (tool_fn.__name__, path)


def test_a_block_below_a_run_end_is_refused_at_its_place_in_the_whole_return() -> None:
    result = ToolResult(content=[TextContent(type="text", text="before"), _image(object())])
    with pytest.raises(UnencodableLeafError) as refused:
        serialize_tool_result(RunEnd(run_delivery_id="rd-1", result=result))
    assert refused.value.path == "$.result[1]"


def test_seam_passes_an_encodable_emoji_unchanged() -> None:
    assert _dispatch(emit_emoji) == {"emoji": "😀"}


def test_seam_does_not_flag_a_suspended_interaction_park() -> None:
    result = _dispatch(emit_park, pauses=True)
    assert isinstance(result, SuspendedInteraction)
    assert result.interaction_id == "i1"


def test_seam_does_not_flag_a_resume_buffered_park() -> None:
    result = _dispatch(emit_buffered, pauses=True)
    assert isinstance(result, ResumeBuffered)
    assert result.remaining_ids == ["i1"]


# -- the C-encoder fast path answers exactly as the walk ------------------------------------


@dataclass
class _Leaf:
    text: str


class _ModelLeaf(BaseModel):
    text: str


def _nested(depth: int, leaf: object) -> object:
    value = leaf
    for _ in range(depth):
        value = [value]
    return value


_PARITY_CASES: dict[str, object] = {
    "surrogate in a value": {"a": {"b": ["ok", _LONE_SURROGATE]}},
    "surrogate in a key": {_LONE_SURROGATE: 1},
    "surrogate in a nested key": {"a": [{"x": 1}, {f"k{_LONE_SURROGATE}": 2}]},
    "surrogate in a revealed secret": {"token": SecretValue(f"s{_LONE_SURROGATE}")},
    "clean secret": {"token": SecretValue("plain")},
    "surrogate pair held as two code points": chr(0xD83D) + chr(0xDE00),
    "top-level surrogate string": _LONE_SURROGATE,
    "surrogate in a tuple item": ("a", (_LONE_SURROGATE,)),
    "non-str key": {1: _LONE_SURROGATE, 2: "ok"},
    "non-str key, clean": {1: "a", (2, 3): "b"},
    "integer beyond 64 bits": {"n": 2**70, "s": _LONE_SURROGATE},
    "integer beyond 64 bits, clean": {"n": 2**70},
    "depth 251, clean": _nested(251, "ok"),
    "depth 252, clean": _nested(252, "ok"),
    "depth 252, the innermost empty": _nested(251, []),
    "depth 251 round a secret, clean": _nested(250, SecretValue(["ok"])),
    "depth 252 round a secret, clean": _nested(250, SecretValue([["ok"]])),
    "depth 300": _nested(300, _LONE_SURROGATE),
    "depth 300, clean": _nested(300, "ok"),
    "dataclass leaf holding a surrogate": {"d": _Leaf(_LONE_SURROGATE)},
    "pydantic model leaf holding a surrogate": {"m": _ModelLeaf(text=_LONE_SURROGATE)},
    "clean 1 KB": {"rows": [{"id": i, "name": f"row {i}"} for i in range(40)]},
    "clean 4 MB": {"blob": "x" * (4 * 1024 * 1024), "items": list(range(1000))},
    "unicode, clean": {"é": "日本語", "emoji": "😀"},
}


@pytest.mark.parametrize("case", sorted(_PARITY_CASES))
def test_the_encoder_fast_path_answers_exactly_as_the_walk(case: str) -> None:
    value = _PARITY_CASES[case]
    assert find_unencodable_place(value) == _walk_unencodable_place(value, "$", 0)


def test_a_clean_result_is_decided_without_the_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    walked: list[object] = []
    monkeypatch.setattr(run_value, "_walk_unencodable_place", lambda value, path, depth: walked.append(value))

    assert find_unencodable_place({"rows": [{"id": 1, "token": SecretValue("plain")}], "t": ("a", "b")}) is None
    assert walked == []


def test_a_failed_encode_runs_the_walk_for_the_path() -> None:
    assert find_unencodable_place({"outer": {"in": [0, _LONE_SURROGATE]}}) == "$.outer.in[1]"
