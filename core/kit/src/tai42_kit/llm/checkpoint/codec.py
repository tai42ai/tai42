"""The Redis store's faithful JSON codec.

The Redis checkpoint saver stores checkpoints as JSON. JSON has no encoding for most Python values a
graph state holds (a ``Decimal``, a ``timedelta``, an int-keyed dict, a tuple, a pydantic model, an
exception, ...), and the saver's own serializer degrades them silently. The faithful walk rewrites
every such value into a kit-owned envelope before the saver's JSON encoding —
:class:`~tai42_kit.llm.checkpoint.redis_codec.RedisFaithfulCodec` drives it for a value the saver hands
its serializer — and :class:`FaithfulRedisSerializer` decodes those envelopes on every read path. A value
the codec cannot store faithfully is refused at write; an envelope that cannot be decoded raises at read.

A ``datetime`` or ``time`` is stored as its fields: the wall-clock text, its ``tzinfo`` and its
``fold``. A ``tzinfo`` is kept when it is a fixed offset (``datetime.timezone`` or the
``pydantic_core.TzInfo`` pydantic attaches to a parsed value — read back as a ``datetime.timezone`` with
the same offset and name) or an IANA zone (``zoneinfo.ZoneInfo``, by its key); any other ``tzinfo``, and a
zone read from a file (which has no key), is refused at write.

Every kind is carried by the kit envelope (:mod:`tai42_kit.llm.checkpoint.envelope`), LangGraph's own
``Interrupt``, ``Send`` and ``_DeltaSnapshot`` among them. A dictionary JSON has no object for, one with a key
that is no text or one shaped as a marker a read gives a meaning of its own, is stored as its items, so data
of any shape reads back as the data it is.

Where large values are stored once per thread, a sub-value whose encoding is above
``LLM_PROVIDER_CHECKPOINT_SHARED_VALUE_BYTES`` is stored in the saver's value store and the checkpoint
holds a ``ref`` envelope in its place (see :mod:`tai42_kit.llm.checkpoint.chunking`); decoding a ``ref``
envelope announces it to the read in progress. A channel value or pending write whose encoding is above
``LLM_PROVIDER_CHECKPOINT_INLINE_COMPRESS_BYTES`` is stored inline as an ``inflate`` envelope: its JSON
text, zlib compressed and base64 encoded.

The saver encodes a checkpoint in one pass (:mod:`tai42_kit.llm.checkpoint.redis_values`): one faithful
walk per channel whose version changed (an unchanged channel reuses the parent checkpoint's stored form),
every node's encoding measured once for both thresholds and the digest, and the checkpoint text
assembled from the channels' encodings.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import enum
import importlib
import math
import uuid
import zlib
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal
from typing import Any, Final, TypeIs, override
from zoneinfo import ZoneInfo

import pydantic
from langchain_core.load.serializable import Serializable
from langgraph.checkpoint.redis.jsonplus_redis import JsonPlusRedisSerializer
from langgraph.checkpoint.serde.jsonplus import LC_REVIVER, _is_safe_json_type
from langgraph.checkpoint.serde.types import _DeltaSnapshot
from langgraph.types import Interrupt, Send
from pydantic_core import TzInfo

from tai42_kit.llm.checkpoint.chunking import RedisSnapshot, SharedValue
from tai42_kit.llm.checkpoint.envelope import envelope, is_kit_envelope, reference_from_payload
from tai42_kit.llm.checkpoint.errors import CheckpointSerializationError
from tai42_kit.llm.checkpoint.reads import record_failure, record_reference


# --------------------------------------------------------------------------- #
# Exceptions: stored as a readable record, revived as CheckpointedException
# --------------------------------------------------------------------------- #
class CheckpointedException(Exception):  # noqa: N818 - a published name; it is a revived record, not an error kind
    """An exception revived from a checkpoint: its class name, message, attributes and cause chain as data.

    ``record`` is the stored record (plain JSON): ``id`` (module path parts and class name),
    ``message``, ``kwargs`` (the exception's attributes; a value JSON cannot hold is its ``repr()``
    and its name is listed in ``repr_kwargs``), and ``cause`` (the record of the exception it was
    raised from, or ``None``). Storing a ``CheckpointedException`` again stores its record unchanged.
    """

    def __init__(self, record: dict[str, Any]) -> None:
        """Revive the exception from its stored ``record`` (its cause chain revived with it)."""
        super().__init__(record["message"])
        self.record: dict[str, Any] = record
        self.exc_type: str = ".".join(record["id"])
        cause = record.get("cause")
        self.cause: CheckpointedException | None = CheckpointedException(cause) if cause is not None else None
        self.__cause__ = self.cause

    def __str__(self) -> str:
        """The stored message."""
        return self.record["message"]

    def __reduce__(self) -> tuple[Any, ...]:
        """Rebuild from the record (the default reduction passes the message as the record)."""
        return (CheckpointedException, (self.record,))


def _is_json_native(value: Any) -> bool:
    if value is None or type(value) in (bool, int, str):
        return True
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is dict:
        return all(type(k) is str and _is_json_native(v) for k, v in value.items())
    if type(value) is list:
        return all(_is_json_native(v) for v in value)
    return False


def exception_record(exc: BaseException) -> dict[str, Any]:
    """The JSON record a checkpoint stores for ``exc`` (its revived form is :class:`CheckpointedException`)."""
    return _exception_record(exc, set())


def _exception_record(exc: BaseException, chain: set[int]) -> dict[str, Any]:
    if isinstance(exc, CheckpointedException):
        return exc.record
    chain.add(id(exc))
    kwargs: dict[str, Any] = {}
    repr_kwargs: list[str] = []
    for name, value in vars(exc).items():
        if _is_json_native(value):
            kwargs[name] = value
        elif isinstance(value, BaseException) and id(value) not in chain:
            kwargs[name] = _exception_record(value, chain)
        else:
            kwargs[name] = repr(value)
            repr_kwargs.append(name)
    record: dict[str, Any] = {
        "id": [*type(exc).__module__.split("."), type(exc).__name__],
        "message": str(exc),
        "kwargs": kwargs,
        "repr_kwargs": repr_kwargs,
        "cause": None,
    }
    nxt = exc.__cause__ if exc.__cause__ is not None else (None if exc.__suppress_context__ else exc.__context__)
    if nxt is not None:
        if id(nxt) in chain:
            record["cause_cycle"] = True
        else:
            record["cause"] = _exception_record(nxt, chain)
    return record


def _validated_record(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise TypeError("an exception record must be an object")
    ident = record.get("id")
    if not isinstance(ident, list) or not ident or not all(isinstance(part, str) for part in ident):
        raise TypeError("an exception record needs an 'id' list of names")
    if not isinstance(record.get("message"), str):
        raise TypeError("an exception record needs a 'message' text")
    if not isinstance(record.get("kwargs"), dict) or not isinstance(record.get("repr_kwargs"), list):
        raise TypeError("an exception record needs 'kwargs' and 'repr_kwargs'")
    cause = record.get("cause")
    if cause is not None:
        _validated_record(cause)
    return record


# --------------------------------------------------------------------------- #
# The write side: one copy-on-write walk
# --------------------------------------------------------------------------- #
def _refuse(value: Any, path: str, reason: str | None = None) -> CheckpointSerializationError:
    message = (
        f"checkpoint value at {path} of type {type(value).__qualname__} cannot be stored faithfully on the redis "
        "checkpointer"
    )
    return CheckpointSerializationError(message if reason is None else f"{message}: {reason}")


def _class_ref(value: Any, path: str) -> list[str]:
    """The import path of ``value``'s class, refused where it gives back no class."""
    cls = type(value)
    try:
        found = _import_class(cls.__module__, cls.__qualname__)
    except (ImportError, AttributeError, ValueError):
        found = None
    if not isinstance(found, type):
        raise _refuse(value, path, f"importing {cls.__module__}.{cls.__qualname__} gives back no class to read it with")
    return [cls.__module__, cls.__qualname__]


def _finite(value: float, path: str) -> float:
    # JSON has no NaN or infinity: the saver's encoder would store either as null.
    if not math.isfinite(value):
        raise _refuse(value, path, f"{value!r} has no JSON form")
    return float.__float__(value)


def _walk_items(items: Any, path: str) -> list[Any]:
    return [_walk(item, f"{path}[{index}]") for index, item in enumerate(items)]


def _is_marker(value: dict[Any, Any]) -> bool:
    """Whether a read of the store takes a dictionary of ``value``'s shape for something else than data."""
    return (
        (value.get("lc") in (1, 2) and value.get("type") == "constructor")
        or ("__bytes__" in value and len(value) == 1)
        or any(value.get(name) is True for name in ("__interrupt__", "__send__", "__delta_snapshot__"))
    )


def _walk_dict(value: dict[Any, Any], path: str) -> Any:
    if all(type(key) is str for key in value) and not _is_marker(value):
        return {key: _walk(item, f"{path}.{key}") for key, item in value.items()}
    return envelope(
        "dict",
        [[_walk(key, f"{path}<key>"), _walk(item, f"{path}[{key!r}]")] for key, item in value.items()],
    )


def _walk_dataclass(value: Any, path: str) -> dict[str, Any]:
    """The envelope of a dataclass instance: every attribute it holds, its fields first."""
    held: dict[str, Any] = {}
    for field in dataclasses.fields(value):
        try:
            held[field.name] = getattr(value, field.name)
        except AttributeError as exc:
            raise _refuse(value, path, f"its field {field.name!r} is not set") from exc
    state: Any = object.__getstate__(value)
    for attributes in state if isinstance(state, tuple) else (state,):
        for name, item in (attributes or {}).items():
            held.setdefault(name, item)
    return envelope("dataclass", [*_class_ref(value, path), _walk_dict(held, path)])


def _is_class_path(ident: Any) -> TypeIs[list[str]]:
    return isinstance(ident, list) and all(isinstance(name, str) for name in ident)


def _langchain_revives(ident: tuple[str, ...]) -> bool:
    """Whether an lc:1 constructor with this id is revived on read: LangChain allows it and the reader admits it.

    The reader is built with no JSON allowlist, so it admits only the library's safe types, after LangChain maps
    the id to its import path.
    """
    allowed = LC_REVIVER.allowed_class_paths
    return (allowed is None or ident in allowed) and _is_safe_json_type(
        list(LC_REVIVER.import_mappings.get(ident, ident))
    )


def _walk_langchain(value: Serializable, path: str) -> Any:
    data = value.to_json()
    if data.get("type") != "constructor":
        raise _refuse(value, path)
    kwargs = data.get("kwargs", {})
    # Read back, the value is revived by LangChain's reviver; refuse here what it would not revive.
    ident = tuple(data["id"])
    if not _langchain_revives(ident):
        raise _refuse(value, path, f"LangChain will not revive {ident!r} from a checkpoint")
    if LC_REVIVER.init_validator is not None:
        try:
            LC_REVIVER.init_validator(ident, kwargs)
        except Exception as exc:
            raise _refuse(value, path, f"LangChain will not revive {ident!r} from a checkpoint: {exc}") from exc
    return {**data, "kwargs": _walk_dict(kwargs, path)}


def _walk_timedelta(value: timedelta) -> dict[str, Any]:
    return envelope("timedelta", [value.days, value.seconds, value.microseconds])


def _walk_tzinfo(tz: tzinfo, owner: Any, path: str) -> dict[str, Any]:
    """The envelope of ``tz``, a bare value or the tzinfo of ``owner`` at ``path``; any other kind is refused."""
    if isinstance(tz, (timezone, TzInfo)):
        offset = tz.utcoffset(None)
        if offset is None:
            raise _refuse(owner, path, f"its fixed-offset tzinfo of type {type(tz).__qualname__} answers no offset")
        default_name = timezone(offset).tzname(None)
        name = tz.tzname(None)
        return envelope("timezone", [_walk_timedelta(offset), None if name == default_name else name])
    if type(tz) is ZoneInfo:
        if tz.key is None:
            raise _refuse(owner, path, "its zone was read from a file and carries no key to read it back by")
        return envelope("zoneinfo", tz.key)
    raise _refuse(
        owner,
        path,
        f"its tzinfo of type {type(tz).__qualname__} is neither a fixed offset "
        "(datetime.timezone, pydantic_core.TzInfo) nor a zoneinfo.ZoneInfo",
    )


def _walk_wall_clock(kind: str, value: datetime | time, path: str) -> dict[str, Any]:
    tz = None if value.tzinfo is None else _walk_tzinfo(value.tzinfo, value, path)
    return envelope(kind, [value.replace(tzinfo=None).isoformat(), tz, value.fold])


def _walk_exception(value: BaseException, path: str) -> Any:
    return envelope("exception", _walk(exception_record(value), path))


def _walk_enum(value: enum.Enum, path: str) -> Any:
    return envelope("enum", [*_class_ref(value, path), _walk(value.value, f"{path}.value")])


def _walk_interrupt(value: Interrupt, path: str) -> Any:
    schema = _walk(value.response_schema, f"{path}.response_schema")
    return Interrupt(value=_walk(value.value, f"{path}.value"), id=value.id, response_schema=schema)


def _walk_send(value: Send, path: str) -> Any:
    return Send(value.node, _walk(value.arg, f"{path}.arg"), timeout=value.timeout)


def _walk_model(value: pydantic.BaseModel, path: str) -> Any:
    dumped = value.model_dump(by_alias=False, round_trip=True)
    return envelope("model", [*_class_ref(value, path), _walk(dumped, path)])


def _walk_bytes(name: str, value: bytes | bytearray) -> Any:
    return envelope("bytes", [name, base64.b64encode(bytes(value)).decode("ascii")])


# The walk of each kind of marker the graph library or the kit puts among the values.
_MARKERS: Final[tuple[tuple[type[Any], Callable[[Any, str], Any]], ...]] = (
    (Interrupt, _walk_interrupt),
    (Send, _walk_send),
    (_DeltaSnapshot, lambda value, path: RedisSnapshot(_walk(value.value, f"{path}.value"))),
    (SharedValue, lambda value, path: SharedValue(_walk(value.value, f"{path}.value"))),
)
_MARKER_TYPES: Final = tuple(kind for kind, _ in _MARKERS)

# The walk of each kind of plain data, a value's first kind deciding: a datetime is a date too.
_DATA: Final[tuple[tuple[type[Any], Callable[[Any, str], Any]], ...]] = (
    (datetime, lambda value, path: _walk_wall_clock("datetime", value, path)),
    (date, lambda value, _path: envelope("date", value.isoformat())),
    (time, lambda value, path: _walk_wall_clock("time", value, path)),
    (timedelta, lambda value, _path: _walk_timedelta(value)),
    (timezone, lambda value, path: _walk_tzinfo(value, value, path)),
    (TzInfo, lambda value, path: _walk_tzinfo(value, value, path)),
    (Decimal, lambda value, _path: envelope("decimal", str(value))),
    (uuid.UUID, lambda value, _path: envelope("uuid", str(value))),
    (frozenset, lambda value, path: envelope("frozenset", _walk_items(value, path))),
    (set, lambda value, path: envelope("set", _walk_items(value, path))),
    (bytes, lambda value, _path: _walk_bytes("bytes", value)),
    (bytearray, lambda value, _path: _walk_bytes("bytearray", value)),
    (dict, _walk_dict),
    (list, _walk_items),
    # Both checkpointers' own encoders store every str/int/float subclass as its base value.
    (str, lambda value, _path: str.__str__(value)),
    (int, lambda value, _path: int.__index__(value)),
    (float, _finite),
)
# The walk of a value of exactly this type, found in one step. A subclass of the last two has none.
_BY_TYPE: Final[dict[type[Any], Callable[[Any, str], Any]]] = {
    **dict(_MARKERS),
    **dict(_DATA),
    tuple: lambda value, path: envelope("tuple", _walk_items(value, path)),
    ZoneInfo: lambda value, path: _walk_tzinfo(value, value, path),
}


def _first_walk(
    value: Any, kinds: tuple[tuple[type[Any], Callable[[Any, str], Any]], ...]
) -> Callable[[Any, str], Any] | None:
    for kind, walk in kinds:
        if isinstance(value, kind):
            return walk
    return None


def _walk_by_kind(value: Any) -> Callable[[Any, str], Any] | None:
    """The walk of a value whose own type has none: an object, or a subclass of a plain type; ``None`` for no kind."""
    if isinstance(value, BaseException):
        return _walk_exception
    if isinstance(value, enum.Enum):
        return _walk_enum
    if isinstance(value, _MARKER_TYPES):
        return _first_walk(value, _MARKERS)
    if isinstance(value, Serializable) and value.is_lc_serializable():
        return _walk_langchain
    if isinstance(value, pydantic.BaseModel):
        return _walk_model
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _walk_dataclass
    return _first_walk(value, _DATA)


def _walk(value: Any, path: str) -> Any:
    kind = type(value)
    if value is None or kind in (bool, int, str):
        return value
    if kind is float:
        return _finite(value, path)
    walk = _BY_TYPE.get(kind) or _walk_by_kind(value)
    if walk is None:
        raise _refuse(value, path)
    return walk(value, path)


# --------------------------------------------------------------------------- #
# The read side: the kit reviver
# --------------------------------------------------------------------------- #
def _import_class(module: Any, qualname: Any) -> Any:
    if not isinstance(module, str) or not isinstance(qualname, str):
        raise TypeError("a class reference needs a module and a qualified name")
    target: Any = importlib.import_module(module)
    for part in qualname.split("."):
        target = getattr(target, part)
    return target


def _subclass_of(module: Any, qualname: Any, base: type) -> Any:
    cls = _import_class(module, qualname)
    if not (isinstance(cls, type) and issubclass(cls, base)):
        raise TypeError(f"{module}.{qualname} is not a {base.__name__}")
    return cls


def _decode_model(payload: Any) -> pydantic.BaseModel:
    module, qualname, values = payload
    return _subclass_of(module, qualname, pydantic.BaseModel).model_validate(values, by_alias=False, by_name=True)


def _decode_dataclass(payload: Any) -> Any:
    """The instance as it was held: its attributes set, its constructor not run."""
    module, qualname, values = payload
    cls = _import_class(module, qualname)
    if not (isinstance(cls, type) and dataclasses.is_dataclass(cls)):
        raise TypeError(f"{module}.{qualname} is not a dataclass")
    if not isinstance(values, dict):
        raise TypeError("dataclass attributes must be an object")
    missing = [field.name for field in dataclasses.fields(cls) if field.name not in values]
    if missing:
        raise ValueError(f"{module}.{qualname} has a field {missing[0]!r} the stored value does not hold")
    obj = object.__new__(cls)
    for name, item in values.items():
        object.__setattr__(obj, name, item)
    return obj


def _expect(payload: Any, kind: type) -> Any:
    if not isinstance(payload, kind):
        raise TypeError(f"payload must be a {kind.__name__}")
    return payload


def _decode_bytes(payload: Any) -> bytes | bytearray:
    name, text = payload
    raw = base64.b64decode(_expect(text, str), validate=True)
    if name == "bytes":
        return raw
    if name == "bytearray":
        return bytearray(raw)
    raise ValueError(f"unknown bytes type {name!r}")


def _decode_timezone(payload: Any) -> timezone:
    offset, name = payload
    _expect(offset, timedelta)
    return timezone(offset) if name is None else timezone(offset, _expect(name, str))


def _decode_wall_clock[T: (datetime, time)](payload: Any, parse: Callable[[str], T]) -> T:
    text, tz, fold = _expect(payload, list)
    if tz is not None and not isinstance(tz, tzinfo):
        raise TypeError("the tzinfo slot must be a tzinfo envelope or null")
    if type(fold) is not int or fold not in (0, 1):
        raise ValueError("fold must be 0 or 1")
    wall = parse(_expect(text, str))
    if wall.tzinfo is not None:
        raise ValueError("the wall-clock text must carry no offset")
    return wall.replace(tzinfo=tz, fold=fold)


def _decode_timedelta(payload: Any) -> timedelta:
    days, seconds, microseconds = payload
    return timedelta(days=_expect(days, int), seconds=_expect(seconds, int), microseconds=_expect(microseconds, int))


def _decode_interrupt(payload: Any) -> Interrupt:
    value, ident, schema = payload
    return Interrupt(value=value, id=_expect(ident, str), response_schema=schema)


def _decode_send(payload: Any) -> Send:
    node, arg, timeout = payload
    return Send(_expect(node, str), arg, timeout=timeout)


_SIMPLE_DECODERS: Final[dict[str, Callable[[Any], Any]]] = {
    "dict": lambda p: dict(_expect(p, list)),
    "datetime": lambda p: _decode_wall_clock(p, datetime.fromisoformat),
    "date": lambda p: date.fromisoformat(_expect(p, str)),
    "time": lambda p: _decode_wall_clock(p, time.fromisoformat),
    "timedelta": _decode_timedelta,
    "timezone": _decode_timezone,
    "zoneinfo": lambda p: ZoneInfo(_expect(p, str)),
    "decimal": lambda p: Decimal(_expect(p, str)),
    "uuid": lambda p: uuid.UUID(_expect(p, str)),
    "tuple": lambda p: tuple(_expect(p, list)),
    "set": lambda p: set(_expect(p, list)),
    "frozenset": lambda p: frozenset(_expect(p, list)),
    "bytes": _decode_bytes,
    "enum": lambda p: _subclass_of(p[0], p[1], enum.Enum)(p[2]),
    "model": _decode_model,
    "dataclass": _decode_dataclass,
    "exception": lambda p: CheckpointedException(_validated_record(p)),
    "interrupt": _decode_interrupt,
    "send": _decode_send,
    "snapshot": _DeltaSnapshot,
}


class FaithfulRedisSerializer(JsonPlusRedisSerializer):
    """The Redis saver's serializer with the kit reviver: every kit envelope is decoded by the kit.

    The write side is the library serializer, except that a marker the walk kept (a LangGraph ``Interrupt``,
    ``Send`` or ``_DeltaSnapshot``, a :class:`SharedValue`) is written as its kit envelope. On read, a kit
    envelope is decoded by the kit table; an envelope that cannot be decoded, any other lc:2 constructor
    envelope that is not a type the library itself marks safe (the kit writes none), and any lc:1
    constructor envelope the kit write gate refuses, raises :class:`CheckpointSerializationError` and is
    recorded for the read in progress.
    """

    def _decode_kit(self, value: dict[str, Any]) -> Any:
        args = value.get("args")
        if not isinstance(args, list) or len(args) != 2:
            raise TypeError("a kit envelope carries [kind, payload]")
        kind, payload = args
        if kind == "ref":
            ref = reference_from_payload(payload)
            record_reference(ref)
            return ref
        if kind == "inflate":
            tag, text = payload
            if tag != "json":
                raise ValueError(f"unknown inflate encoding {tag!r}")
            return self.loads_typed(("json", zlib.decompress(base64.b64decode(_expect(text, str), validate=True))))
        decoder = _SIMPLE_DECODERS.get(kind) if isinstance(kind, str) else None
        if decoder is None:
            raise ValueError("unknown envelope kind")
        return decoder(payload)

    def _reviver(self, value: dict[str, Any]) -> Any:
        if is_kit_envelope(value):
            args = value.get("args")
            kind = args[0] if isinstance(args, list) and args else None
            try:
                return self._decode_kit(value)
            except CheckpointSerializationError:
                # A nested envelope inside an inflated value has already recorded its own failure.
                raise
            except (Exception, binascii.Error, zlib.error) as exc:
                error = CheckpointSerializationError(f"checkpoint envelope {kind!r} cannot be decoded: {exc}")
                record_failure(error)
                raise error from exc
        ident = value.get("id")
        lc = value.get("lc")
        if value.get("type") == "constructor" and (
            (lc == 2 and not (_is_class_path(ident) and _is_safe_json_type(ident)))
            or (lc == 1 and not (_is_class_path(ident) and _langchain_revives(tuple(ident))))
        ):
            error = CheckpointSerializationError(
                f"checkpoint envelope {ident!r} cannot be decoded: not a value the kit codec wrote"
            )
            record_failure(error)
            raise error
        try:
            return super()._reviver(value)
        except Exception as exc:
            error = CheckpointSerializationError(f"checkpoint envelope {ident!r} cannot be decoded: {exc}")
            record_failure(error)
            raise error from exc

    def _default_handler(self, obj: Any) -> Any:
        if isinstance(obj, SharedValue):
            return envelope("dataclass", [*_class_ref(obj, "$"), {"value": obj.value}])
        if isinstance(obj, Interrupt):
            return envelope("interrupt", [obj.value, obj.id, obj.response_schema])
        if isinstance(obj, Send):
            return envelope("send", [obj.node, obj.arg, _walk(obj.timeout, "$.timeout")])
        if isinstance(obj, RedisSnapshot):
            return envelope("snapshot", obj.value)
        return super()._default_handler(obj)

    @override
    def _reconstruct_dataclass_constructor(self, obj: dict[str, Any], cls: type[Any]) -> Any:
        # The library rebuilds an lc:2 dataclass envelope before the reviver sees it. The kit writes
        # dataclasses as its own envelope, so a library dataclass envelope goes to the reviver,
        # which refuses it.
        raise TypeError(f"dataclass envelope {obj.get('id')!r} is not a value the kit codec wrote")
