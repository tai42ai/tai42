"""The checkpoint codecs, offline: the faithful Redis codec's walk, envelopes, reviver and inline compression,
the exception record, and the Postgres blob compression.

The Redis saver's two read paths are exercised without a server: the writes path is the serializer's
``loads_typed``; the checkpoint-document path is the saver's own ``_recursive_deserialize`` over the
stored JSON (run on the kit's saver class). The real-saver round trips live in
``test_checkpoint_codec_redis.py``.
"""

from __future__ import annotations

import base64
import dataclasses
import enum
import importlib
import importlib.resources
import json
import pickle
import sys
import zlib
import zoneinfo
from datetime import UTC, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import meteorjson
import pydantic
import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde import _msgpack as lg_msgpack
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.serde.types import _DeltaSnapshot
from langgraph.pregel._algo import _coerce_pending_error
from langgraph.types import Interrupt, Send, TimeoutPolicy
from pydantic_core import TzInfo

from tai42_kit.llm.checkpoint import codec, reads
from tai42_kit.llm.checkpoint.checkpoint import _GuardedSerializer
from tai42_kit.llm.checkpoint.codec import CODEC_KINDS, CheckpointedException, FaithfulRedisSerializer, exception_record
from tai42_kit.llm.checkpoint.envelope import COMPRESSED_BLOB_TYPE, KIT_ENVELOPE_ID, BlobCompressCodec
from tai42_kit.llm.checkpoint.errors import CheckpointSerializationError
from tai42_kit.llm.checkpoint.redis_codec import RedisFaithfulCodec
from tai42_kit.llm.checkpoint.redis_saver import GuardedAsyncRedisSaver

from .._nested_values import nested  # noqa: TID252 shared across the suite's packages
from .conftest import NodeFailureError

THRESHOLD = 65536
PAD = "x" * 70_000


class Shade(enum.Enum):
    DARK = "dark"


class Row(pydantic.BaseModel):
    count: int
    amount: Decimal


class NotAModel:
    pass


@dataclasses.dataclass
class Tally:
    total: int
    label: str = dataclasses.field(init=False, default="")


@dataclasses.dataclass(frozen=True)
class FrozenPoint:
    x: int


@dataclasses.dataclass
class Link:
    held: Any


class Opaque:
    def __repr__(self) -> str:
        return "<Opaque handle>"


class Renamed(pydantic.BaseModel):
    """A field written under another name, one read under another name, and one read under several."""

    written: int = pydantic.Field(serialization_alias="Written")
    read: int = pydantic.Field(validation_alias="Read")
    either: int = pydantic.Field(default=0, validation_alias=pydantic.AliasChoices("one", "other"))


@dataclasses.dataclass
class Prepared:
    """Its preparation changes a field and sets an attribute that is no field."""

    text: str

    def __post_init__(self) -> None:
        self.text = f"<{self.text}>"
        self.size = len(self.text)


@dataclasses.dataclass
class Halved:
    """It refuses an odd value, so it refuses the value it leaves itself with."""

    value: int

    def __post_init__(self) -> None:
        if self.value % 2:
            raise ValueError("an odd value")
        self.value = 3


@dataclasses.dataclass(frozen=True, slots=True)
class SlottedPoint:
    x: int
    y: int = 0


#: Data shaped as each marker the store gives a meaning of its own.
MARKER_SHAPED: dict[str, dict[str, Any]] = {
    "a kit envelope": {"lc": 2, "type": "constructor", "id": list(KIT_ENVELOPE_ID), "args": ["decimal", "1.5"]},
    "a broken kit envelope": {"lc": 2, "type": "constructor", "id": list(KIT_ENVELOPE_ID), "args": ["ref", "x"]},
    "a reference": {
        "lc": 2,
        "type": "constructor",
        "id": list(KIT_ENVELOPE_ID),
        "args": ["ref", ["ab" * 32, 9, []]],
    },
    "a class to load": {"lc": 2, "type": "constructor", "id": ["os", "getcwd"], "args": []},
    "a message": {
        "lc": 1,
        "type": "constructor",
        "id": ["langchain", "schema", "messages", "AIMessage"],
        "kwargs": {"content": "x"},
    },
    "a set": {"lc": 2, "type": "constructor", "id": ["builtins", "set"], "args": [[1, 2]]},
    "bytes": {"__bytes__": "AAEC"},
    "an interrupt": {"__interrupt__": True, "value": 1, "id": "i"},
    "a send": {"__send__": True, "node": "n", "arg": 1},
    "a snapshot": {"__delta_snapshot__": True, "value": [1]},
    "a marker holding a marker": {"__send__": True, "node": "n", "arg": {"__bytes__": "AAEC"}},
}


class TaggedMessage(AIMessage):
    """A message subclass the LangChain reviver does not allow."""


BERLIN = ZoneInfo("Europe/Berlin")
PLUS_TWO = timezone(timedelta(hours=2), "Plus Two")


class FixedHourZone(tzinfo):
    """A fixed-offset tzinfo class of its own: the codec cannot name its rule from the class, so it is refused."""

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "FIXED"


class Stamp(pydantic.BaseModel):
    at: datetime


def _keyless_berlin() -> ZoneInfo:
    """The Europe/Berlin zone read from its file: a ``ZoneInfo`` with no key."""
    for root in zoneinfo.TZPATH:
        path = Path(root) / "Europe" / "Berlin"
        if path.is_file():
            with path.open("rb") as handle:
                return ZoneInfo.from_file(handle)
    with importlib.resources.files("tzdata.zoneinfo.Europe").joinpath("Berlin").open("rb") as handle:
        return ZoneInfo.from_file(handle)


def _serde(threshold: int | None = THRESHOLD) -> _GuardedSerializer:
    return _GuardedSerializer(FaithfulRedisSerializer(), RedisFaithfulCodec(threshold))


def _env(kind: str, payload: Any) -> dict[str, Any]:
    return {"lc": 2, "type": "constructor", "id": list(KIT_ENVELOPE_ID), "args": [kind, payload]}


def _document_saver(serde: Any) -> GuardedAsyncRedisSaver:
    """The kit's Redis saver over ``serde``; building it does no I/O, and its document walk needs no server."""
    from redis.asyncio import Redis as AsyncRedis

    client = AsyncRedis.from_url("redis://127.0.0.1:1/0")
    saver = GuardedAsyncRedisSaver(redis_client=client, search_client=client)
    saver.serde = serde
    return saver


def _document_read(serde: Any, stored: Any) -> tuple[Any, list[CheckpointSerializationError]]:
    failures: list[CheckpointSerializationError] = []
    token = reads.decode_failures.set(failures)
    try:
        return _document_saver(serde)._recursive_deserialize(stored), failures
    finally:
        reads.decode_failures.reset(token)


def _checkpoint(values: dict[str, Any]) -> dict[str, Any]:
    return {
        "v": 4,
        "id": "c1",
        "ts": "2026-01-01T00:00:00+00:00",
        "channel_values": values,
        "channel_versions": dict.fromkeys(values, "1"),
        "versions_seen": {},
        "updated_channels": None,
    }


def _both_paths(value: Any, threshold: int | None = THRESHOLD) -> tuple[Any, Any, dict[str, Any]]:
    serde = _serde(threshold)
    type_, data = serde.dumps_typed(_checkpoint({"v": value}))
    assert type_ == "json"
    stored = meteorjson.loads(data)
    from_document, failures = _document_read(serde, stored["channel_values"])
    assert failures == []
    from_write = serde.loads_typed(serde.dumps_typed(value))
    return from_document["v"], from_write, stored["channel_values"]["v"]


def _raising_node_failure() -> NodeFailureError:
    try:
        try:
            raise ValueError("root cause")
        except ValueError as cause:
            failure = NodeFailureError("node n1 failed", "n1")
            failure.add_note("while running the step")
            raise failure from cause
    except NodeFailureError as raised:
        return raised


def test_the_codec_kinds():
    assert {
        "dict",
        "interrupt",
        "send",
        "snapshot",
        "datetime",
        "date",
        "time",
        "timedelta",
        "timezone",
        "decimal",
        "uuid",
        "tuple",
        "set",
        "frozenset",
        "bytes",
        "enum",
        "model",
        "dataclass",
        "exception",
        "inflate",
        "zoneinfo",
        "ref",
    } == CODEC_KINDS


# --------------------------------------------------------------------------- #
# The walk: what is stored, and what is refused
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("value", "kind"),
    [
        (Decimal("1.5"), "decimal"),
        ((1, 2), "tuple"),
        ({1: "a"}, "dict"),
        (frozenset({1}), "frozenset"),
        (Shade.DARK, "enum"),
        (UTC, "timezone"),
        (BERLIN, "zoneinfo"),
        (TzInfo(7200), "timezone"),
    ],
)
def test_each_degrading_type_is_stored_as_its_kit_envelope(value, kind):
    _serde_ = _serde()
    stored = meteorjson.loads(_serde_.dumps_typed(_checkpoint({"v": value}))[1])["channel_values"]["v"]
    assert stored["id"] == list(KIT_ENVELOPE_ID)
    assert stored["args"][0] == kind


def test_an_unknown_object_is_refused_naming_its_path():
    with pytest.raises(CheckpointSerializationError) as excinfo:
        _serde().dumps_typed(_checkpoint({"state": {"items": [1, {"handle": NotAModel()}]}}))
    assert str(excinfo.value) == (
        "checkpoint value at $.channel_values.state.items[1].handle of type NotAModel cannot be stored "
        "faithfully on the redis checkpointer"
    )


def test_a_class_defined_in_a_function_is_refused():
    class Local(enum.Enum):
        A = 1

    with pytest.raises(CheckpointSerializationError, match="gives back no class"):
        _serde().dumps_typed({"v": Local.A})


def test_a_model_made_in_a_function_is_refused():
    made = pydantic.create_model("Made", n=(int, ...))
    assert "<locals>" not in made.__qualname__
    with pytest.raises(CheckpointSerializationError, match="gives back no class"):
        _serde().dumps_typed({"v": made(n=1)})


def test_a_value_of_a_class_whose_module_was_imported_again_is_stored_and_read_back(monkeypatch, tmp_path):
    (tmp_path / "shapes_imported_twice.py").write_text(
        "import dataclasses\n\n\n@dataclasses.dataclass\nclass Point:\n    x: int\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    first = importlib.import_module("shapes_imported_twice")
    held = first.Point(4)
    monkeypatch.delitem(sys.modules, "shapes_imported_twice")
    again = importlib.import_module("shapes_imported_twice")
    assert again.Point is not first.Point
    try:
        got_document, got_write, _ = _both_paths(held)
    finally:
        sys.modules.pop("shapes_imported_twice")
    assert got_document == got_write == again.Point(4)


@pytest.mark.parametrize("name", list(MARKER_SHAPED))
@pytest.mark.parametrize(
    "hold",
    [
        pytest.param(lambda data: data, id="alone"),
        pytest.param(lambda data: {"rows": [data]}, id="nested"),
        pytest.param(lambda data: _DeltaSnapshot([data]), id="in-a-snapshot"),
        pytest.param(lambda data: Interrupt(value=data, id="i1"), id="in-an-interrupt"),
        pytest.param(lambda data: Send("node", data), id="in-a-send"),
        pytest.param(lambda data: Link(data), id="in-a-dataclass"),
        pytest.param(lambda data: AIMessage(content="", additional_kwargs=data), id="in-a-message"),
        pytest.param(lambda data: {1: data}, id="under-an-int-key"),
    ],
)
def test_data_shaped_as_a_marker_reads_back_as_the_data_it_is(name, hold):
    value = hold(MARKER_SHAPED[name])
    got_document, got_write, _ = _both_paths(value)
    assert got_document == got_write == value


@pytest.mark.parametrize("name", list(MARKER_SHAPED))
def test_data_shaped_as_a_marker_inside_an_error_reads_back_as_the_data_it_is(name):
    failure = NodeFailureError("failed", "n1")
    failure.details = MARKER_SHAPED[name]  # pyright: ignore[reportAttributeAccessIssue]
    failure.__cause__ = ValueError("root")
    failure.__cause__.seen = [MARKER_SHAPED[name]]  # pyright: ignore[reportAttributeAccessIssue]
    for got in _both_paths(failure)[:2]:
        assert isinstance(got, CheckpointedException)
        assert got.record == exception_record(failure)


@pytest.mark.parametrize("name", list(MARKER_SHAPED))
def test_data_shaped_as_a_marker_reads_back_from_a_compressed_value(name):
    value = {"pad": PAD, "data": MARKER_SHAPED[name]}
    got_document, got_write, _ = _both_paths(value)
    assert got_document == got_write == value


def test_the_callers_value_is_never_mutated():
    value = {"t": (1, Decimal("2")), "k": {3: "c"}}
    snapshot = repr(value)
    _serde().dumps_typed(_checkpoint({"v": value}))
    assert repr(value) == snapshot


def test_str_int_float_subclasses_are_stored_as_their_base_value():
    class Label(str):
        __slots__ = ()

    class Count(int):
        pass

    class Ratio(float):
        pass

    got_document, got_write, _ = _both_paths({"s": Label("x"), "i": Count(3), "f": Ratio(0.5)})
    for got in (got_document, got_write):
        assert got == {"s": "x", "i": 3, "f": 0.5}
        assert [type(v) for v in got.values()] == [str, int, float]


def test_bool_none_and_exact_scalars_pass_unchanged():
    got_document, got_write, stored = _both_paths({"b": True, "n": None, "i": 2**63, "f": 1.5, "s": "t"})
    assert stored == {"b": True, "n": None, "i": 2**63, "f": 1.5, "s": "t"}
    assert got_document == got_write == stored


def test_a_frozen_dataclass_round_trips():
    got_document, got_write, _ = _both_paths(FrozenPoint(4))
    assert got_document == got_write == FrozenPoint(4)


def test_a_slotted_dataclass_round_trips():
    got_document, got_write, _ = _both_paths(SlottedPoint(4, 5))
    assert got_document == got_write == SlottedPoint(4, 5)


def test_a_dataclass_comes_back_as_it_was_held_its_constructor_not_run():
    held = Prepared("a")
    for got in _both_paths(held)[:2]:
        assert type(got) is Prepared
        assert vars(got) == vars(held) == {"text": "<a>", "size": 3}


def test_a_dataclass_that_refuses_what_it_holds_is_read_back():
    held = Halved(2)
    for got in _both_paths(held)[:2]:
        assert vars(got) == {"value": 3}


def test_a_dataclass_attribute_with_no_stored_form_is_refused_naming_its_path():
    held = Prepared("a")
    held.handle = NotAModel()  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(CheckpointSerializationError, match=r"at \$\.v\.handle of type NotAModel"):
        _serde().dumps_typed({"v": held})


def test_a_dataclass_whose_field_was_never_set_is_refused():
    held = Prepared("a")
    del held.text
    with pytest.raises(CheckpointSerializationError, match="its field 'text' is not set"):
        _serde().dumps_typed({"v": held})


def test_a_model_is_stored_and_read_by_its_field_names():
    held = Renamed.model_validate({"written": 1, "Read": 2, "other": 3})
    got_document, got_write, stored = _both_paths(held)
    assert stored["args"][1][2] == {"written": 1, "read": 2, "either": 3}
    assert got_document == got_write == held


def test_an_interrupt_keeps_its_response_schema():
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    held = Interrupt(value={"amount": Decimal("1")}, id="i1", response_schema=schema)
    for got in _both_paths(held)[:2]:
        assert isinstance(got, Interrupt)
        assert got == held
        assert got.response_schema == schema


@pytest.mark.parametrize(
    "timeout", [None, 5.0, TimeoutPolicy(run_timeout=9.0, idle_timeout=2.5, refresh_on="heartbeat")]
)
def test_a_send_keeps_its_timeout(timeout):
    held = Send("node", {"amount": Decimal("1")}, timeout=timeout)
    for got in _both_paths(held)[:2]:
        assert got == held
        assert got.timeout == held.timeout


def test_a_shared_value_round_trips_inline_through_the_faithful_codec():
    from tai42_kit.llm.checkpoint.chunking import SharedValue

    value = SharedValue({"amount": Decimal("1.25"), "pair": (1, 2), "n": 3})
    got_document, got_write, stored = _both_paths(value)
    assert stored["id"] == list(KIT_ENVELOPE_ID)
    assert got_document == got_write == value


def test_a_nested_model_and_aliases_round_trip():
    class_value = Row(count=2, amount=Decimal("0.10"))
    got_document, got_write, _ = _both_paths([class_value, {"r": class_value}])
    assert got_document == got_write == [class_value, {"r": class_value}]


def test_a_dict_key_that_is_an_enum_keeps_its_type():
    got_document, got_write, _ = _both_paths({Shade.DARK: 1})
    assert got_document == got_write == {Shade.DARK: 1}


def test_a_top_level_none_write_is_stored_by_the_library():
    serde = _serde()
    assert serde.dumps_typed(None) == ("null", b"")
    assert serde.loads_typed(("null", b"")) is None


def test_a_top_level_bytes_write_is_stored_by_the_library():
    serde = _serde()
    assert serde.dumps_typed(b"\x00raw") == ("bytes", b"\x00raw")
    assert serde.dumps_typed(bytearray(b"\x01")) == ("bytearray", b"\x01")


def test_a_langchain_value_with_no_constructor_form_is_refused(monkeypatch):
    from langchain_core.messages import AIMessage

    message = AIMessage(content="x")
    monkeypatch.setattr(AIMessage, "to_json", lambda self: {"lc": 1, "type": "not_implemented", "id": ["x"]})
    with pytest.raises(CheckpointSerializationError, match="of type AIMessage cannot be stored faithfully"):
        _serde().dumps_typed({"m": message})


def test_an_unencodable_integer_names_its_path():
    with pytest.raises(CheckpointSerializationError) as excinfo:
        _serde().dumps_typed({"payload": {"count": 2**64}})
    assert "['count']" in str(excinfo.value)
    assert str(2**64) in str(excinfo.value)


def test_a_value_json_cannot_encode_after_the_rewrite_is_refused(monkeypatch):
    def _refuse(*args: Any, **kwargs: Any) -> bytes:
        raise TypeError("cannot encode")

    from tai42_kit.llm.checkpoint import redis_values

    monkeypatch.setattr(redis_values, "json_bytes", _refuse)
    with pytest.raises(CheckpointSerializationError, match="could not be JSON-encoded after the faithful rewrite"):
        RedisFaithfulCodec(None).dumps_typed(FaithfulRedisSerializer(), {"v": 1})


#: One holder of each stored shape, with the deepest nesting of it whose stored JSON is within 254 levels.
_DEEPEST_STORED = [
    pytest.param(lambda value: [value], 254, id="list"),
    pytest.param(lambda value: {"k": value}, 254, id="dict"),
    pytest.param(lambda value: (value,), 84, id="tuple"),
    pytest.param(lambda value: frozenset([value]), 84, id="frozenset"),
    pytest.param(lambda value: {1: value}, 63, id="integer-key"),
    pytest.param(Link, 63, id="dataclass"),
]


@pytest.mark.parametrize(("hold", "levels"), _DEEPEST_STORED)
def test_a_value_at_the_deepest_stored_level_reads_back(hold, levels):
    codec, serializer = RedisFaithfulCodec(None), FaithfulRedisSerializer()
    value = nested(levels, hold)
    assert codec.loads_typed(serializer, codec.dumps_typed(serializer, value)) == value


@pytest.mark.parametrize(("hold", "levels"), _DEEPEST_STORED)
def test_a_value_nested_one_level_deeper_is_refused(hold, levels):
    with pytest.raises(CheckpointSerializationError, match="nested more than 254 levels deep in its stored JSON"):
        RedisFaithfulCodec(None).dumps_typed(FaithfulRedisSerializer(), nested(levels + 1, hold))


def test_a_channel_name_json_escapes_reads_back():
    _type, data = _serde().dumps_typed(_checkpoint({'a"b': 1, "c\\": 2}))
    assert meteorjson.loads(data)["channel_values"] == {'a"b': 1, "c\\": 2}


# --------------------------------------------------------------------------- #
# Exceptions: a readable record, revived as CheckpointedException
# --------------------------------------------------------------------------- #
def test_an_exception_chain_is_stored_as_a_record_and_revived():
    failure = _raising_node_failure()
    got_document, got_write, stored = _both_paths(failure)
    assert stored["args"][0] == "exception"
    for got in (got_document, got_write):
        assert isinstance(got, CheckpointedException)
        assert str(got) == "node n1 failed"
        assert got.exc_type == f"{NodeFailureError.__module__}.NodeFailureError"
        assert got.record["id"][-1] == "NodeFailureError"
        assert got.record["kwargs"]["node_id"] == "n1"
        assert got.record["kwargs"]["__notes__"] == ["while running the step"]
        assert got.record["repr_kwargs"] == []
        assert got.cause is not None
        assert str(got.cause) == "root cause"
        assert got.cause.exc_type == "builtins.ValueError"
        assert got.__cause__ is got.cause


def test_an_attribute_json_cannot_hold_is_its_repr_and_listed():
    failure = NodeFailureError("boom", "n2")
    failure.amount = Decimal("1.5")  # type: ignore[attr-defined]
    failure.handle = Opaque()  # type: ignore[attr-defined]
    failure.original_exc = KeyError("inner")  # type: ignore[attr-defined]
    record = exception_record(failure)
    assert record["kwargs"]["amount"] == "Decimal('1.5')"
    assert record["kwargs"]["handle"] == "<Opaque handle>"
    assert sorted(record["repr_kwargs"]) == ["amount", "handle"]
    assert record["kwargs"]["original_exc"]["id"] == ["builtins", "KeyError"]
    assert record["kwargs"]["original_exc"]["message"] == "'inner'"
    json.dumps(record)


def test_a_cyclic_context_stops_with_cause_cycle():
    first = ValueError("first")
    second = RuntimeError("second")
    first.__context__ = second
    second.__context__ = first
    record = exception_record(first)
    assert record["cause"]["message"] == "second"
    assert record["cause"]["cause"] is None
    assert record["cause"]["cause_cycle"] is True
    json.dumps(record)


def test_a_suppressed_context_is_not_recorded():
    try:
        try:
            raise ValueError("hidden")
        except ValueError:
            raise RuntimeError("shown") from None
    except RuntimeError as exc:
        record = exception_record(exc)
    assert record["cause"] is None


def test_a_revived_exception_is_stored_again_unchanged():
    revived = _serde().loads_typed(_serde().dumps_typed(_raising_node_failure()))
    again = _serde().loads_typed(_serde().dumps_typed(revived))
    assert again.record == revived.record


def test_a_revived_exception_pickles():
    revived = CheckpointedException(exception_record(_raising_node_failure()))
    copy = pickle.loads(pickle.dumps(revived))  # noqa: S301 -- our own payload
    assert copy.record == revived.record


def test_an_error_pending_write_revives_for_langgraph():
    serde = _serde()
    revived = serde.loads_typed(serde.dumps_typed(_raising_node_failure()))
    assert _coerce_pending_error(revived) is revived


# --------------------------------------------------------------------------- #
# The inline compressed envelope
# --------------------------------------------------------------------------- #
def _large_values() -> dict[str, Any]:
    tally = Tally(total=3)
    tally.label = "set after init"
    return {
        "tuple": (1, 2),
        "dataclass": tally,
        "exception": _raising_node_failure(),
        "model": Row(count=5, amount=Decimal("1.50")),
        "enum": Shade.DARK,
    }


@pytest.mark.parametrize("strict", [False, True], ids=["default", "strict-msgpack"])
@pytest.mark.parametrize("name", list(_large_values()))
def test_a_value_above_the_threshold_is_stored_compressed_and_comes_back_faithful(monkeypatch, strict, name):
    monkeypatch.setattr(lg_msgpack, "STRICT_MSGPACK_ENABLED", strict)
    value = {"pad": PAD, "v": _large_values()[name]}
    got_document, got_write, stored = _both_paths(value)
    assert stored["id"] == list(KIT_ENVELOPE_ID)
    assert stored["args"][0] == "inflate"
    assert stored["args"][1][0] == "json"
    for got in (got_document["v"], got_write["v"]):
        original = value["v"]
        if name == "exception":
            assert isinstance(got, CheckpointedException)
            assert str(got) == "node n1 failed"
            assert got.record["kwargs"]["node_id"] == "n1"
            assert str(got.cause) == "root cause"
        else:
            assert type(got) is type(original)
            assert got == original
            if name == "dataclass":
                assert got.label == "set after init"


def test_a_value_at_or_below_the_threshold_is_stored_inline():
    serde = _serde(threshold=10_000)
    value = {"pad": "y" * 100}
    exact = len(FaithfulRedisSerializer().dumps_typed(value)[1])
    stored = meteorjson.loads(_serde(threshold=exact).dumps_typed(_checkpoint({"v": value}))[1])
    assert stored["channel_values"]["v"] == value
    stored = meteorjson.loads(serde.dumps_typed(_checkpoint({"v": value}))[1])
    assert stored["channel_values"]["v"] == value


def test_no_threshold_never_compresses():
    _, _, stored = _both_paths({"pad": PAD}, threshold=None)
    assert stored == {"pad": PAD}


def test_a_write_value_above_the_threshold_is_compressed():
    serde = _serde()
    stored = meteorjson.loads(serde.dumps_typed({"pad": PAD})[1])
    assert stored["args"][0] == "inflate"
    assert serde.loads_typed(serde.dumps_typed({"pad": PAD})) == {"pad": PAD}


def test_compression_keeps_the_library_markers():
    serde = _serde()
    value = [Interrupt(value={"amount": Decimal("1"), "pad": PAD}, id="i1")]
    back = serde.loads_typed(serde.dumps_typed(value))
    assert back == value
    assert isinstance(back[0], Interrupt)


# --------------------------------------------------------------------------- #
# The read side: every undecodable envelope raises, on both paths
# --------------------------------------------------------------------------- #
def _inflate(json_bytes: bytes) -> dict[str, Any]:
    return _env("inflate", ["json", base64.b64encode(zlib.compress(json_bytes, 1)).decode()])


_CORRUPT: dict[str, dict[str, Any]] = {
    "corrupt decimal": _env("decimal", "not-a-number"),
    "unknown kind": _env("no-such-kind", 1),
    "malformed args": {"lc": 2, "type": "constructor", "id": list(KIT_ENVELOPE_ID), "args": "decimal"},
    "enum of a non-enum class": _env("enum", [__name__, "Row", 1]),
    "model of a non-model class": _env("model", [__name__, "NotAModel", {}]),
    "dataclass of a non-dataclass": _env("dataclass", [__name__, "NotAModel", {}]),
    "unimportable class": _env("model", ["no_such_module_anywhere", "X", {}]),
    "malformed exception record": _env("exception", {"id": "x"}),
    "exception record that is not an object": _env("exception", "boom"),
    "exception record without a message": _env("exception", {"id": ["builtins", "ValueError"], "message": 1}),
    "exception record without kwargs": _env("exception", {"id": ["builtins", "ValueError"], "message": "m"}),
    "class reference without a module": _env("model", [1, "Row", {}]),
    "dataclass fields that are not an object": _env("dataclass", [__name__, "Tally", [1]]),
    "datetime that is not text": _env("datetime", 5),
    "datetime that is not a 3-list": _env("datetime", ["2026-03-01T10:00:00", None]),
    "datetime with a fold of 2": _env("datetime", ["2026-03-01T10:00:00", None, 2]),
    "datetime with a fold that is not an integer": _env("datetime", ["2026-03-01T10:00:00", None, True]),
    "datetime whose tzinfo slot is not a tzinfo": _env("datetime", ["2026-03-01T10:00:00", "Europe/Berlin", 0]),
    "datetime whose wall-clock text carries an offset": _env("datetime", ["2026-03-01T10:00:00+01:00", None, 0]),
    "time that is not a 3-list": _env("time", "10:00:00"),
    "time with a fold of 2": _env("time", ["10:00:00", None, 2]),
    "time whose tzinfo slot is not a tzinfo": _env("time", ["10:00:00", 1, 0]),
    "zoneinfo with an unknown key": _env("zoneinfo", "No/Such_Zone"),
    "zoneinfo that is not text": _env("zoneinfo", 5),
    "zone-aware datetime with an unknown zone key": _env(
        "datetime", ["2026-03-01T10:00:00", _env("zoneinfo", "No/Such_Zone"), 0]
    ),
    "inflate with bad base64": _env("inflate", ["json", "!!not-base64!!"]),
    "inflate of a non-zlib payload": _env("inflate", ["json", base64.b64encode(b"plain").decode()]),
    "inflate with another tag": _env("inflate", ["msgpack", base64.b64encode(zlib.compress(b"{}")).decode()]),
    "corrupt decimal inside inflated JSON": _inflate(meteorjson.dumps({"d": _env("decimal", "nan-ish")})),
    "bad bytes": _env("bytes", ["str", "AA=="]),
    "ref with a short digest": _env("ref", ["abc", 10, []]),
    "ref with a negative size": _env("ref", ["a" * 64, -1, []]),
    "ref without a closure": _env("ref", ["a" * 64, 10]),
    "ref whose closure is not digests": _env("ref", ["a" * 64, 10, ["x"]]),
    "foreign lc:2 id": {"lc": 2, "type": "constructor", "id": ["os", "getcwd"], "args": []},
    "foreign lc:2 dataclass": {"lc": 2, "type": "constructor", "id": [__name__, "Tally"], "kwargs": {"total": 1}},
    "lc:1 id the LangChain reviver refuses": {
        "lc": 1,
        "type": "constructor",
        "id": ["langchain", "schema", "messages", "TaggedMessage"],
        "kwargs": {"content": "x", "type": "ai"},
    },
    "lc:1 core id the checkpoint reader does not revive": {
        "lc": 1,
        "type": "constructor",
        "id": ["langchain", "prompts", "base", "StringPromptValue"],
        "kwargs": {"text": "x", "type": "StringPromptValue"},
    },
    "lc:1 id that is not a list of names": {"lc": 1, "type": "constructor", "id": [["langchain"], "x"], "kwargs": {}},
}


@pytest.mark.parametrize("name", list(_CORRUPT))
def test_an_undecodable_envelope_raises_on_the_writes_path(name):
    serde = _serde()
    with pytest.raises(CheckpointSerializationError, match="cannot be decoded"):
        serde.loads_typed(("json", meteorjson.dumps({"x": _CORRUPT[name]})))


@pytest.mark.parametrize("name", list(_CORRUPT))
def test_an_undecodable_envelope_is_collected_once_on_the_document_path(name):
    _value, failures = _document_read(_serde(), {"x": _CORRUPT[name]})
    assert len(failures) == 1
    assert "cannot be decoded" in str(failures[0])


def test_a_safe_library_envelope_still_revives():
    serde = _serde()
    stored = {"lc": 2, "type": "constructor", "id": ["builtins", "set"], "args": [[1, 2]]}
    assert serde.loads_typed(("json", meteorjson.dumps({"x": stored}))) == {"x": {1, 2}}


def test_an_interrupt_at_document_level_revives():
    got_document, got_write, _ = _both_paths(Interrupt(value={"amount": Decimal("4.5")}, id="i1"))
    assert got_document == got_write == Interrupt(value={"amount": Decimal("4.5")}, id="i1")


# --------------------------------------------------------------------------- #
# Compressed msgpack blobs
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("strict", [False, True], ids=["default", "strict-msgpack"])
@pytest.mark.parametrize("codec", [None, BlobCompressCodec(10)], ids=["no codec", "blob compression"])
def test_a_shared_value_round_trips_inline_through_jsonplus(monkeypatch, strict, codec):
    from tai42_kit.llm.checkpoint.chunking import SharedValue

    monkeypatch.setattr(lg_msgpack, "STRICT_MSGPACK_ENABLED", strict)
    serde = _GuardedSerializer(JsonPlusSerializer(), codec)
    value = SharedValue({"amount": Decimal("1.25"), "items": [1, 2], "pad": "z" * 100})
    got = serde.loads_typed(serde.dumps_typed(value))
    assert type(got) is SharedValue
    assert got == value


def test_a_large_msgpack_blob_is_compressed_and_read_back():
    inner = JsonPlusSerializer()
    blob_codec = BlobCompressCodec(1024)
    value = {"pad": "z" * 5000, "d": Decimal("1.25")}
    type_, data = blob_codec.dumps_typed(inner, value)
    assert type_ == COMPRESSED_BLOB_TYPE
    assert len(data) < 5000
    assert blob_codec.loads_typed(inner, (type_, data)) == value


def test_a_small_blob_and_no_threshold_stay_uncompressed():
    inner = JsonPlusSerializer()
    assert BlobCompressCodec(1024).dumps_typed(inner, {"a": 1})[0] == "msgpack"
    assert BlobCompressCodec(None).dumps_typed(inner, {"pad": "z" * 5000})[0] == "msgpack"
    assert BlobCompressCodec(1024).loads_typed(inner, inner.dumps_typed({"a": 1})) == {"a": 1}


def test_a_corrupt_compressed_blob_raises():
    with pytest.raises(CheckpointSerializationError, match="checkpoint blob cannot be decompressed"):
        BlobCompressCodec(1024).loads_typed(JsonPlusSerializer(), (COMPRESSED_BLOB_TYPE, b"not zlib"))


def test_the_guard_routes_blobs_through_the_codec():
    serde = _GuardedSerializer(JsonPlusSerializer(), BlobCompressCodec(10))
    type_, data = serde.dumps_typed({"pad": "z" * 100})
    assert type_ == COMPRESSED_BLOB_TYPE
    assert serde.loads_typed((type_, data)) == {"pad": "z" * 100}


@pytest.mark.parametrize("codec", [None, BlobCompressCodec(10)], ids=["no codec", "blob compression"])
def test_a_value_encoded_ahead_of_the_saver_takes_the_form_its_serializer_reads_back(codec):
    from tai42_kit.llm.checkpoint.pre_encoded import PreEncodedValue

    serde = _GuardedSerializer(JsonPlusSerializer(), codec)
    value = {"pad": "z" * 100}
    stored = serde.dumps_typed(PreEncodedValue(serde.inline_form(serde.dumps_plain_typed(value))))
    assert stored == serde.dumps_typed(value)
    assert stored[0] == ("msgpack" if codec is None else COMPRESSED_BLOB_TYPE)
    assert serde.loads_typed(stored) == value


def test_the_redis_codec_keeps_a_value_encoded_ahead_of_the_saver_as_its_text():
    from tai42_kit.llm.checkpoint.codec import FaithfulRedisSerializer
    from tai42_kit.llm.checkpoint.redis_codec import RedisFaithfulCodec

    encoded = ("json", b'{"pad": "' + b"z" * 100 + b'"}')
    serde = _GuardedSerializer(FaithfulRedisSerializer(), RedisFaithfulCodec(10))
    assert serde.inline_form(encoded) == encoded


# --------------------------------------------------------------------------- #
# A read announces the references it decodes
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("codec", [None, BlobCompressCodec(1024)], ids=["no codec", "blob compression"])
def test_a_shared_snapshot_is_stored_under_the_referencing_tag(codec):
    from tai42_kit.llm.checkpoint.chunking import SharedSnapshot

    serde = _GuardedSerializer(JsonPlusSerializer(), codec)
    small = SharedSnapshot([{"a": 1}])
    large = SharedSnapshot([{"pad": "z" * 5000}])
    assert serde.dumps_typed(small)[0] == "msgpack+ref"
    assert serde.dumps_typed(large)[0] == ("msgpack+ref" if codec is None else "msgpack+zlib+ref")
    assert serde.dumps_typed(_DeltaSnapshot([{"a": 1}]))[0] == "msgpack"


def test_a_pre_encoded_value_holding_a_reference_is_stored_under_the_referencing_tag():
    from tai42_kit.llm.checkpoint.pre_encoded import PreEncodedCheckpoint, PreEncodedValue

    serde = _GuardedSerializer(JsonPlusSerializer())
    assert serde.dumps_typed(PreEncodedValue(("msgpack", b"\x01"), references=True)) == ("msgpack+ref", b"\x01")
    assert serde.dumps_typed(PreEncodedValue(("msgpack", b"\x01"))) == ("msgpack", b"\x01")
    whole = PreEncodedCheckpoint(_checkpoint({"v": 1}), ("msgpack", b"\x02"), references=True)
    assert serde.dumps_typed(whole.copy()) == ("msgpack+ref", b"\x02")


@pytest.mark.parametrize("tag", ["msgpack+ref", "msgpack+zlib+ref"])
def test_a_referencing_blob_announces_and_decodes_as_its_plain_tag(tag):
    inner = JsonPlusSerializer()
    value = {"pad": "z" * 5000}
    _plain, data = inner.dumps_typed(value)
    if tag.startswith(COMPRESSED_BLOB_TYPE):
        data = zlib.compress(data)
    serde = _GuardedSerializer(inner, BlobCompressCodec(1024))
    with reads.CheckpointRead() as read:
        assert serde.loads_typed((tag, data)) == value
    assert read.references


def test_any_store_announces_a_referencing_value_through_the_guard():
    inner = JsonPlusSerializer()
    _plain, data = inner.dumps_typed({"a": 1})
    with reads.CheckpointRead() as read:
        assert _GuardedSerializer(inner).loads_typed(("msgpack+ref", data)) == {"a": 1}
    assert read.references


def test_the_blob_codec_knows_no_reference_tag():
    inner = JsonPlusSerializer()
    assert BlobCompressCodec(1024).dumps_typed(inner, {"a": 1})[0] == "msgpack"


def test_a_plain_blob_announces_nothing():
    serde = _GuardedSerializer(JsonPlusSerializer(), BlobCompressCodec(1024))
    with reads.CheckpointRead() as read:
        assert serde.loads_typed(serde.dumps_typed({"a": 1})) == {"a": 1}
    assert read.references == []


def test_a_referencing_blob_read_with_no_collector_open_decodes_as_its_plain_tag():
    inner = JsonPlusSerializer()
    _plain, data = inner.dumps_typed({"a": 1})
    assert _GuardedSerializer(inner, BlobCompressCodec(1024)).loads_typed(("msgpack+ref", data)) == {"a": 1}


def test_the_redis_reviver_announces_a_reference():
    from tai42_kit.llm.checkpoint.chunking import CheckpointValueRef
    from tai42_kit.llm.checkpoint.envelope import reference_envelope

    ref = CheckpointValueRef("a" * 64, 10, ())
    stored = meteorjson.dumps({"v": reference_envelope(ref), "n": 1})
    with reads.CheckpointRead() as read:
        assert FaithfulRedisSerializer().loads_typed(("json", stored)) == {"v": ref, "n": 1}
    assert read.references == [ref]


def test_the_redis_reviver_announces_nothing_for_a_value_without_references():
    stored = meteorjson.dumps({"v": _env("decimal", "1.5")})
    with reads.CheckpointRead() as read:
        assert FaithfulRedisSerializer().loads_typed(("json", stored)) == {"v": Decimal("1.5")}
    assert read.references == []


# --------------------------------------------------------------------------- #
# Metadata never passes through the codec
# --------------------------------------------------------------------------- #
def test_metadata_is_encoded_by_the_library_serializer_alone():
    serde = _serde(threshold=1)
    metadata = {"source": "loop", "step": 3, "parents": {}, "counters_since_delta_snapshot": {"messages": (2, 3)}}
    type_, data = serde.dumps_metadata_typed(metadata)
    assert (type_, data) == FaithfulRedisSerializer().dumps_typed(metadata)
    assert json.loads(data)["counters_since_delta_snapshot"] == {"messages": [2, 3]}


def test_a_metadata_encode_failure_raises_the_typed_error():
    serde = _GuardedSerializer(JsonPlusSerializer())
    with pytest.raises(CheckpointSerializationError):
        serde.dumps_metadata_typed({"n": 2**64})


def test_a_naive_and_an_aware_datetime_round_trip():
    naive = datetime(2026, 1, 1, 1, 1)
    aware = datetime(2026, 1, 1, 1, 1, tzinfo=UTC)
    got_document, got_write, _ = _both_paths([naive, aware, timedelta(days=-1, seconds=5)])
    assert got_document == got_write == [naive, aware, timedelta(days=-1, seconds=5)]
    assert got_document[0].tzinfo is None


def test_a_datetime_in_an_iana_zone_keeps_its_zone_across_a_dst_change():
    value = datetime(2026, 3, 1, 10, 0, tzinfo=BERLIN)
    got_document, got_write, _ = _both_paths(value)
    for back in (got_document, got_write):
        assert back == value
        assert back.tzinfo == value.tzinfo
        assert (back + timedelta(days=180)).isoformat() == (value + timedelta(days=180)).isoformat()


def test_a_repeated_wall_clock_hour_keeps_its_fold():
    # The second 02:30 of the night the clocks go back: the instant 01:30 UTC.
    value = datetime(2026, 10, 25, 2, 30, tzinfo=BERLIN, fold=1)
    got_document, got_write, _ = _both_paths(value)
    for back in (got_document, got_write):
        assert back.fold == 1
        assert back.astimezone(UTC) == value.astimezone(UTC) == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
        assert (back + timedelta(days=180)).isoformat() == (value + timedelta(days=180)).isoformat()


def test_a_named_fixed_offset_inside_a_datetime_and_a_time_keeps_its_name():
    values = [datetime(2026, 3, 1, 10, 0, tzinfo=PLUS_TWO), time(10, 0, tzinfo=PLUS_TWO)]
    got_document, got_write, _ = _both_paths(values)
    for back in (got_document, got_write):
        assert back == values
        assert [item.tzname() for item in back] == ["Plus Two", "Plus Two"]


def test_a_time_in_an_iana_zone_keeps_its_zone_and_fold():
    value = time(2, 30, tzinfo=BERLIN, fold=1)
    got_document, got_write, _ = _both_paths(value)
    for back in (got_document, got_write):
        assert back.tzinfo == BERLIN
        assert back.fold == 1
        assert back.replace(tzinfo=None) == value.replace(tzinfo=None)


def test_a_model_field_holding_a_zoned_datetime_keeps_its_zone():
    value = Stamp(at=datetime(2026, 3, 1, 10, 0, tzinfo=BERLIN))
    got_document, got_write, _ = _both_paths(value)
    for back in (got_document, got_write):
        assert back == value
        assert back.at.tzinfo == BERLIN


def test_a_datetime_and_a_time_parsed_by_pydantic_round_trip_as_their_fixed_offset():
    model = Stamp.model_validate_json('{"at":"2026-03-01T10:00:00Z"}')
    clocks = [
        pydantic.TypeAdapter(datetime).validate_python("2026-03-01T10:00:00+02:00"),
        pydantic.TypeAdapter(time).validate_python("10:00:00-05:00"),
    ]
    assert all(type(value.tzinfo) is TzInfo for value in [model.at, *clocks])
    got_document, got_write, _ = _both_paths([model, *clocks])
    for back in (got_document, got_write):
        assert back[0] == model
        for got, value in zip([back[0].at, *back[1:]], [model.at, *clocks], strict=True):
            assert got == value
            assert got.utcoffset() == value.utcoffset()
            assert got.tzname() == value.tzname()
            assert got.dst() == value.dst()
            assert got.isoformat() == value.isoformat()
            assert type(got.tzinfo) is timezone


def test_a_datetime_and_a_time_are_stored_as_wall_clock_text_tzinfo_and_fold():
    values = [
        datetime(2026, 3, 1, 10, 0, tzinfo=BERLIN),
        datetime(2026, 10, 25, 2, 30, tzinfo=BERLIN, fold=1),
        datetime(2026, 1, 1, 1, 1),
        datetime(2026, 1, 1, 1, 1, tzinfo=PLUS_TWO),
        time(10, 0, 0, 5, tzinfo=BERLIN),
        pydantic.TypeAdapter(datetime).validate_python("2026-03-01T10:00:00Z"),
        pydantic.TypeAdapter(datetime).validate_python("2026-03-01T10:00:00+02:00"),
    ]
    _, _, stored = _both_paths(values)
    plus_two = _env("timezone", [_env("timedelta", [0, 7200, 0]), "Plus Two"])
    assert stored == [
        _env("datetime", ["2026-03-01T10:00:00", _env("zoneinfo", "Europe/Berlin"), 0]),
        _env("datetime", ["2026-10-25T02:30:00", _env("zoneinfo", "Europe/Berlin"), 1]),
        _env("datetime", ["2026-01-01T01:01:00", None, 0]),
        _env("datetime", ["2026-01-01T01:01:00", plus_two, 0]),
        _env("time", ["10:00:00.000005", _env("zoneinfo", "Europe/Berlin"), 0]),
        _env("datetime", ["2026-03-01T10:00:00", _env("timezone", [_env("timedelta", [0, 0, 0]), None]), 0]),
        _env("datetime", ["2026-03-01T10:00:00", _env("timezone", [_env("timedelta", [0, 7200, 0]), "+02:00"]), 0]),
    ]


def test_a_bare_iana_zone_round_trips_by_its_key():
    got_document, got_write, stored = _both_paths(BERLIN)
    assert got_document is got_write is BERLIN
    assert stored == _env("zoneinfo", "Europe/Berlin")


def test_a_bare_pydantic_fixed_offset_round_trips_as_a_datetime_timezone():
    got_document, got_write, _ = _both_paths(TzInfo(7200))
    for back in (got_document, got_write):
        assert type(back) is timezone
        assert back == timezone(timedelta(hours=2))
        assert back.tzname(None) == "+02:00"


@pytest.mark.parametrize(
    "value",
    [datetime(2026, 3, 1, 10, 0, tzinfo=FixedHourZone()), time(10, 0, tzinfo=FixedHourZone())],
    ids=["datetime", "time"],
)
def test_a_value_whose_tzinfo_is_another_class_is_refused_naming_its_path(value):
    with pytest.raises(CheckpointSerializationError) as excinfo:
        _serde().dumps_typed(_checkpoint({"v": {"at": value}}))
    assert str(excinfo.value) == (
        f"checkpoint value at $.channel_values.v.at of type {type(value).__name__} cannot be stored faithfully on "
        "the redis checkpointer: its tzinfo of type FixedHourZone is neither a fixed offset (datetime.timezone, "
        "pydantic_core.TzInfo) nor a zoneinfo.ZoneInfo"
    )


class NoOffsetZone(tzinfo):
    """A tzinfo answering no offset, standing in for a fixed-offset class."""

    def utcoffset(self, dt: datetime | None) -> None:
        return None


def test_a_fixed_offset_class_answering_no_offset_is_refused_naming_its_path(monkeypatch):
    monkeypatch.setattr(codec, "TzInfo", NoOffsetZone)
    with pytest.raises(CheckpointSerializationError) as excinfo:
        _serde().dumps_typed({"at": datetime(2026, 3, 1, 10, 0, tzinfo=NoOffsetZone())})
    assert str(excinfo.value) == (
        "checkpoint value at $.at of type datetime cannot be stored faithfully on the redis checkpointer: "
        "its fixed-offset tzinfo of type NoOffsetZone answers no offset"
    )


def test_a_zone_read_from_a_file_is_refused_naming_its_path():
    keyless = _keyless_berlin()
    for value, kind in ((datetime(2026, 3, 1, 10, 0, tzinfo=keyless), "datetime"), (keyless, "ZoneInfo")):
        with pytest.raises(CheckpointSerializationError) as excinfo:
            _serde().dumps_typed({"at": value})
        assert str(excinfo.value) == (
            f"checkpoint value at $.at of type {kind} cannot be stored faithfully on the redis checkpointer: "
            "its zone was read from a file and carries no key to read it back by"
        )


def test_a_delta_snapshot_keeps_its_marker_and_its_values():
    got_document, got_write, stored = _both_paths(_DeltaSnapshot([Decimal("1.5")]))
    assert got_document == got_write == _DeltaSnapshot([Decimal("1.5")])
    assert (stored["id"], stored["args"][0]) == (list(KIT_ENVELOPE_ID), "snapshot")


def test_an_exception_attribute_holding_a_json_object_is_kept_as_is():
    error = NodeFailureError("failed", "n1")
    error.details = {"attempts": [1, 2], "ok": None}  # pyright: ignore[reportAttributeAccessIssue]
    error.keyed = {1: "a"}  # pyright: ignore[reportAttributeAccessIssue]
    record = exception_record(error)
    assert record["kwargs"]["details"] == {"attempts": [1, 2], "ok": None}
    assert record["kwargs"]["keyed"] == repr({1: "a"})
    assert "keyed" in record["repr_kwargs"]


def test_a_saver_without_a_codec_reads_through_its_own_serializer():
    from tai42_kit.llm.checkpoint.checkpoint import _guard_saver_serialization
    from tai42_kit.llm.checkpoint.providers import checkpoint_provider

    saver = _guard_saver_serialization(InMemorySaver(), checkpoint_provider("memory"), 65536)
    serde: Any = saver.serde
    assert serde.loads_typed(serde.dumps_typed({"n": Decimal("1.5")})) == {"n": Decimal("1.5")}


# --------------------------------------------------------------------------- #
# Values JSON cannot hold faithfully are refused at write
# --------------------------------------------------------------------------- #
class _FloatSubclass(float):
    pass


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), _FloatSubclass("nan")])
def test_a_non_finite_float_is_refused_naming_its_path_on_both_write_paths(value):
    serde = _serde()
    with pytest.raises(CheckpointSerializationError) as in_document:
        serde.dumps_typed(_checkpoint({"v": {"readings": [1.0, value]}}))
    assert str(in_document.value) == (
        f"checkpoint value at $.channel_values.v.readings[1] of type {type(value).__qualname__} cannot be stored "
        f"faithfully on the redis checkpointer: {value!r} has no JSON form"
    )
    with pytest.raises(CheckpointSerializationError, match=r"at \$\.readings\[1\] .*has no JSON form"):
        serde.dumps_typed({"readings": [1.0, value]})


def test_a_finite_float_round_trips_unchanged():
    got_document, got_write, stored = _both_paths([0.5, -0.0, 1e308])
    assert got_document == got_write == stored == [0.5, -0.0, 1e308]


def test_a_non_finite_exception_attribute_is_its_repr_and_listed():
    failure = NodeFailureError("boom", "n3")
    failure.ratio = float("nan")  # type: ignore[attr-defined]
    failure.readings = [1.0, float("inf")]  # type: ignore[attr-defined]
    record = exception_record(failure)
    assert record["kwargs"]["ratio"] == "nan"
    assert record["kwargs"]["readings"] == "[1.0, inf]"
    assert sorted(record["repr_kwargs"]) == ["ratio", "readings"]
    json.dumps(record, allow_nan=False)


def test_a_langchain_serializable_the_reviver_does_not_allow_is_refused_at_write():
    serde = _serde()
    message = TaggedMessage(content="hi")
    with pytest.raises(CheckpointSerializationError) as in_document:
        serde.dumps_typed(_checkpoint({"messages": [message]}))
    assert str(in_document.value) == (
        "checkpoint value at $.channel_values.messages[0] of type TaggedMessage cannot be stored faithfully on "
        "the redis checkpointer: LangChain will not revive "
        "('langchain', 'schema', 'messages', 'TaggedMessage') from a checkpoint"
    )
    with pytest.raises(CheckpointSerializationError, match="LangChain will not revive"):
        serde.dumps_typed(message)


def test_a_core_langchain_value_the_checkpoint_reader_does_not_revive_is_refused_at_write():
    from langchain_core.prompt_values import StringPromptValue

    with pytest.raises(CheckpointSerializationError) as refused:
        _serde().dumps_typed({"prompt": StringPromptValue(text="hi")})
    assert str(refused.value) == (
        "checkpoint value at $.prompt of type StringPromptValue cannot be stored faithfully on the redis "
        "checkpointer: LangChain will not revive ('langchain', 'prompts', 'base', 'StringPromptValue') "
        "from a checkpoint"
    )


def test_a_core_langchain_message_is_stored_and_revived():
    message = AIMessage(content="hi", additional_kwargs={"amount": Decimal("1.5")})
    got_document, got_write, _ = _both_paths(message)
    for got in (got_document, got_write):
        assert type(got) is AIMessage
        assert got == message


def test_a_langchain_value_the_reviver_validator_refuses_is_refused_at_write(monkeypatch):
    from langgraph.checkpoint.serde.jsonplus import LC_REVIVER

    def refuse(class_path: tuple[str, ...], kwargs: dict[str, Any]) -> None:
        raise ValueError(f"{class_path[-1]} refused")

    monkeypatch.setattr(LC_REVIVER, "init_validator", refuse)
    with pytest.raises(CheckpointSerializationError) as refused:
        _serde().dumps_typed({"message": AIMessage(content="hi")})
    assert str(refused.value) == (
        "checkpoint value at $.message of type AIMessage cannot be stored faithfully on the redis checkpointer: "
        "LangChain will not revive ('langchain', 'schema', 'messages', 'AIMessage') from a checkpoint: "
        "AIMessage refused"
    )


# --------------------------------------------------------------------------- #
# Shared values: the ref kind, values the kit saver encoded, the residue's markers
# --------------------------------------------------------------------------- #
_DIGEST = "ab" * 32


def test_a_ref_envelope_is_read_back_as_a_reference_on_both_paths():
    from tai42_kit.llm.checkpoint.chunking import CheckpointValueRef

    stored = {"x": _env("ref", [_DIGEST, 10, ["cd" * 32]])}
    expected = CheckpointValueRef(_DIGEST, 10, ("cd" * 32,))
    assert _serde().loads_typed(("json", meteorjson.dumps(stored))) == {"x": expected}
    from_document, failures = _document_read(_serde(), stored)
    assert failures == []
    assert from_document == {"x": expected}


def test_a_pre_encoded_value_and_checkpoint_pass_the_guard_as_encoded():
    from tai42_kit.llm.checkpoint.pre_encoded import PreEncodedCheckpoint, PreEncodedValue

    serde = _serde()
    assert serde.dumps_typed(PreEncodedValue(("json", b"[1]"))) == ("json", b"[1]")
    checkpoint = PreEncodedCheckpoint(_checkpoint({"v": 1}), ("json", b"{}"))
    copied = checkpoint.copy()
    assert copied == checkpoint
    assert serde.dumps_typed(copied) == ("json", b"{}")
    postgres = _GuardedSerializer(JsonPlusSerializer(), BlobCompressCodec(1))
    assert postgres.dumps_typed(PreEncodedValue(("msgpack", b"\x01"))) == ("msgpack", b"\x01")


def test_a_checkpoint_encoded_once_keeps_the_library_markers():
    from langgraph.types import Send

    from tai42_kit.llm.checkpoint.chunking import ValueChunker
    from tai42_kit.llm.checkpoint.redis_values import RedisCheckpointEncoder, RedisJsonValueEncoding

    values = {
        "interrupt": [Interrupt(value={"amount": Decimal("1")}, id="i1")],
        "send": [Send("node", {"amount": Decimal("2")})],
        "snapshot": _DeltaSnapshot([Decimal("3")]),
    }
    encoder = RedisCheckpointEncoder(RedisJsonValueEncoding(FaithfulRedisSerializer(), None))
    data = encoder.encode_checkpoint(_checkpoint(values), {}, ValueChunker(encoder.encoding, None))
    back, failures = _document_read(_serde(), meteorjson.loads(data)["channel_values"])
    assert failures == []
    assert back == values


def test_an_out_of_range_integer_in_a_checkpoint_names_its_path():
    with pytest.raises(CheckpointSerializationError) as excinfo:
        _serde().dumps_typed(_checkpoint({"v": {"count": -(2**63) - 1}}))
    assert "['count']" in str(excinfo.value)
