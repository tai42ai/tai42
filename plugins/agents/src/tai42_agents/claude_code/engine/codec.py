r"""A frame's bytes: how each side writes a frame, and reads one back against the protocol's classes.

A frame is a JSON object preceded by its byte length in decimal and a newline, ``<length>\n<json>``.

The reader refuses an up frame whose body passes the bound. The writer keeps an ``event``, a ``call`` and
an ``ask`` under it by writing the payload, the one member that grows, whole to a workspace file, which
``spilled`` names in the member's place. Any other up frame is written as it is, whatever its size, and so is one
of these three still over the bound without its payload: over the bound, the reader refuses it. A down frame has
no bound.

This module runs in the worker and, with no ``tai42_agents`` installed, in the session: it imports the
protocol and the standard library alone.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from functools import cache
from types import NoneType, UnionType
from typing import Any, Final, Literal, Union, get_args, get_origin, get_type_hints

from .protocol import ABSENT, PROTOCOL_VERSION, Absent, AskFrame, CallFrame, DownFrame, EventFrame, UpFrame


class ProtocolFault(Exception):  # noqa: N818 - the start's stderr and the fatal frame show this name to a person
    """What one side read is no frame of this protocol; the text names the fault and what was read.

    ``read`` is what was read, as it came; of a spilled file that could not be fetched, the fetch's error.
    """

    def __init__(self, fault: str, read: bytes) -> None:
        """Build the fault's text from its name and what was read."""
        super().__init__(f"{fault}: {read.decode(errors='backslashreplace').removesuffix('\n')}")
        self.read = read


def frame_id(engine_id: str, seq: int) -> str:
    """The id the log holds a kept up frame by."""
    return f"{engine_id}/{seq}"


def split_frame_id(value: str) -> tuple[str, int]:
    """The ``engine_id`` and the ``seq`` of a frame id."""
    engine_id, slash, seq = value.rpartition("/")
    if not (engine_id and slash and seq.isascii() and seq.isdigit()):
        raise ProtocolFault("not a frame id", value.encode(errors="backslashreplace"))
    return engine_id, int(seq)


# --- The table: a frame's JSON members against its class ------------------------------------


class _MemberRefusedError(Exception):
    """A value the member's declared type does not take."""


def _read_member(declared: Any, value: Any, at: str) -> Any:
    if declared is Any:
        return value
    origin = get_origin(declared)
    if origin in (Union, UnionType):
        return _read_choice(declared, value, at)
    if isinstance(declared, type) and is_dataclass(declared) and isinstance(value, dict):
        return _read_object(declared, value, at)
    if origin is list and type(value) is list:
        (item,) = get_args(declared)
        return [_read_member(item, entry, f"{at}[{index}]") for index, entry in enumerate(value)]
    if origin is Literal:
        taken = any(type(value) is type(literal) and value == literal for literal in get_args(declared))
    elif declared is float:
        taken = type(value) in (int, float)
    else:
        # A JSON object's names are strings, so a dict's declared parameters hold of every one.
        taken = type(value) is (origin or declared)
    if not taken:
        raise _MemberRefusedError(f"{at} is not {_type_name(declared)}")
    return value


def _read_choice(declared: Any, value: Any, at: str) -> Any:
    choices = [choice for choice in get_args(declared) if choice is not Absent]
    refusals = []
    for choice in choices:
        try:
            return _read_member(choice, value, at)
        except _MemberRefusedError as refusal:
            refusals.append(str(refusal))
    raise _MemberRefusedError(" and ".join(refusals))


def _type_name(declared: Any) -> str:
    if declared is NoneType:
        return "null"
    return getattr(declared, "__name__", str(declared)) if get_origin(declared) is None else str(declared)


@cache
def _members(declared: type) -> dict[str, tuple[Any, bool]]:
    """Each member's declared type, and whether the JSON must hold it."""
    hints = get_type_hints(declared)
    return {field.name: (hints[field.name], field.default is not ABSENT) for field in fields(declared)}


def _read_object(declared: type, raw: dict[str, Any], at: str) -> Any:
    members = _members(declared)
    unknown = sorted(raw.keys() - members.keys())
    if unknown:
        raise _MemberRefusedError(f"{at} has no member {', '.join(unknown)}")
    missing = [name for name, (_, required) in members.items() if required and name not in raw]
    if missing:
        raise _MemberRefusedError(f"{at} lacks {', '.join(missing)}")
    values = {name: _read_member(members[name][0], value, f"{at}.{name}") for name, value in raw.items()}
    try:
        return declared(**values)
    except ValueError as error:
        raise _MemberRefusedError(str(error)) from error


def _plain(value: Any) -> Any:
    """A frame's value as JSON's own types, its absent members left out."""
    if is_dataclass(value):
        members = {field.name: getattr(value, field.name) for field in fields(value)}
        return {name: _plain(member) for name, member in members.items() if member is not ABSENT}
    if isinstance(value, list):
        return [_plain(entry) for entry in value]
    return value


_DOWN_FRAMES: Final[dict[str, type]] = {frame.type: frame for frame in get_args(DownFrame)}
_UP_FRAMES: Final[dict[str, type]] = {frame.type: frame for frame in get_args(UpFrame)}


# --- JSON, and the spill of an up frame's payload -------------------------------------------


def _dump_json(value: Any) -> bytes:
    # Escaped to ASCII: the engine's text may hold a lone surrogate, which UTF-8 cannot encode.
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("ascii")


def _refuse_constant(constant: str) -> Any:
    raise ValueError(f"{constant} is not JSON")


def _load_json(data: bytes) -> Any:
    """``data``'s JSON value; a ``ValueError`` where it holds none."""
    try:
        return json.loads(data.decode("utf-8"), parse_constant=_refuse_constant)
    except RecursionError as error:
        raise ValueError("the JSON is nested too deep") from error


#: The one member of a frame type that grows with the engine's work, by its path from the frame's root.
_PAYLOAD_MEMBERS: Final = {EventFrame.type: "event.data", CallFrame.type: "arguments", AskFrame.type: "question"}


@dataclass(frozen=True, kw_only=True, slots=True)
class Spilled:
    """Where a frame's payload ``member`` is: its JSON value is the file at ``path``, ``bytes`` long."""

    member: str
    path: str
    bytes: int


#: The workspace's directory of every turn's directory of spilled files, and their name in a turn's directory.
SPILL_ROOT: Final = ".outbox"
SPILL_FRAMES: Final = "frames"


def spill_path(turn: int, seq: int) -> str:
    """The workspace-relative path of the file a frame's payload is spilled to."""
    return f"{SPILL_ROOT}/{turn}/{SPILL_FRAMES}/{seq}"


def _payload_place(raw: dict[str, Any], member: str) -> tuple[Any, str]:
    """The object of the frame that holds ``member``, and its name there."""
    *parents, name = member.split(".")
    place: Any = raw
    for parent in parents:
        place = place.get(parent) if isinstance(place, dict) else None
    return place, name


def _spill(raw: dict[str, Any], store: Callable[[str, bytes], None]) -> None:
    member = _PAYLOAD_MEMBERS[raw["type"]]
    place, name = _payload_place(raw, member)
    payload = _dump_json(place.pop(name))
    path = spill_path(raw["turn"], raw["seq"])
    store(path, payload)
    raw["spilled"] = _plain(Spilled(member=member, path=path, bytes=len(payload)))


async def _restore(raw: dict[str, Any], member: str, body: bytes, fetch: Callable[[str], Awaitable[bytes]]) -> None:
    """Put the spilled payload back at ``member``."""
    try:
        spilled: Spilled = _read_member(Spilled, raw.pop("spilled"), "spilled")
    except _MemberRefusedError as refusal:
        raise ProtocolFault(f"a malformed frame, {refusal}", body) from refusal
    place, name = _payload_place(raw, member)
    if spilled.member != member:
        raise ProtocolFault(f"a malformed frame, it spills {spilled.member} where {member} belongs", body)
    if not isinstance(place, dict) or name in place:
        raise ProtocolFault(f"a malformed frame, it has no empty place for its spilled {member}", body)
    try:
        payload = await fetch(spilled.path)
    except Exception as error:
        read = f"{type(error).__name__}: {error}".encode(errors="backslashreplace")
        raise ProtocolFault(f"the spilled file {spilled.path} could not be read", read) from error
    if len(payload) != spilled.bytes:
        size = len(payload)
        raise ProtocolFault(
            f"the spilled file {spilled.path} holds {size} byte{'' if size == 1 else 's'}, not {spilled.bytes}", body
        )
    try:
        place[name] = _load_json(payload)
    except ValueError as error:
        raise ProtocolFault(f"the spilled file {spilled.path} is not JSON, {error}", body) from error


# --- Writing --------------------------------------------------------------------------------


def frame_bytes(body: bytes) -> bytes:
    """A frame's body under its length line."""
    return b"%d\n%b" % (len(body), body)


def _object(frame: DownFrame | UpFrame) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "type": frame.type, **_plain(frame)}


def write_down_frame(frame: DownFrame) -> bytes:
    """The frame's bytes, for the daemon."""
    return frame_bytes(_dump_json(_object(frame)))


def write_up_frame(frame: UpFrame, *, max_body_bytes: int, store: Callable[[str, bytes], None]) -> bytes:
    """The frame's bytes, for the holder.

    A payload that would take the body past ``max_body_bytes`` goes through ``store``, which writes the
    workspace file at the path it is given, before the frame that names the file is returned.
    """
    raw = _object(frame)
    body = _dump_json(raw)
    if len(body) > max_body_bytes and frame.type in _PAYLOAD_MEMBERS:
        _spill(raw, store)
        body = _dump_json(raw)
    return frame_bytes(body)


# --- Reading --------------------------------------------------------------------------------


async def read_body(stream: asyncio.StreamReader, *, max_body_bytes: int | None = None) -> bytes | None:
    """The next frame's body, or ``None`` where the stream ends before a whole frame.

    A frame the stream's end cut short reads as the end: a sender that keeps its frames until they are
    acknowledged presents it again, and one nobody keeps is lost with the stream.
    """
    try:
        line = await stream.readuntil(b"\n")
    except asyncio.LimitOverrunError as error:
        raise ProtocolFault("a malformed length line", await stream.readexactly(error.consumed)) from error
    except asyncio.IncompleteReadError as error:
        if error.partial and not error.partial.isdigit():
            raise ProtocolFault("a malformed length line", error.partial) from error
        return None
    digits = line.removesuffix(b"\n")
    if not digits.isdigit():
        raise ProtocolFault("a malformed length line", line)
    try:
        length = int(digits)
    except ValueError as error:
        raise ProtocolFault("a malformed length line", line) from error
    if max_body_bytes is not None and length > max_body_bytes:
        raise ProtocolFault(f"a frame's length over the bound of {max_body_bytes} bytes", line)
    try:
        return await stream.readexactly(length)
    except asyncio.IncompleteReadError:
        return None


def _load_object(body: bytes) -> dict[str, Any]:
    try:
        raw = _load_json(body)
    except ValueError as error:
        raise ProtocolFault(f"a frame's body is not JSON, {error}", body) from error
    if not isinstance(raw, dict):
        raise ProtocolFault("a frame's body is not a JSON object", body)
    version = raw.pop("v", None)
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise ProtocolFault(f"a frame of version {version!r}, not {PROTOCOL_VERSION}", body)
    return raw


def _frame_type(table: Mapping[str, type], raw: dict[str, Any], body: bytes) -> str:
    name = raw.pop("type", None)
    if not isinstance(name, str) or name not in table:
        raise ProtocolFault(f"a frame of unknown type {name!r}", body)
    return name


def _read_frame(table: Mapping[str, type], name: str, raw: dict[str, Any], body: bytes) -> Any:
    try:
        return _read_object(table[name], raw, name)
    except _MemberRefusedError as refusal:
        raise ProtocolFault(f"a malformed frame, {refusal}", body) from refusal


async def read_down_frame(stream: asyncio.StreamReader) -> DownFrame | None:
    """The holder's next frame, or ``None`` at the stream's end."""
    body = await read_body(stream)
    if body is None:
        return None
    raw = _load_object(body)
    return _read_frame(_DOWN_FRAMES, _frame_type(_DOWN_FRAMES, raw, body), raw, body)


async def read_up_frame(
    stream: asyncio.StreamReader, *, max_body_bytes: int, fetch: Callable[[str], Awaitable[bytes]]
) -> UpFrame | None:
    """The daemon's next frame, a spilled payload back in its place, or ``None`` at the stream's end.

    ``fetch`` reads a workspace file by its workspace-relative path.
    """
    body = await read_body(stream, max_body_bytes=max_body_bytes)
    if body is None:
        return None
    raw = _load_object(body)
    name = _frame_type(_UP_FRAMES, raw, body)
    if "spilled" in raw and name in _PAYLOAD_MEMBERS:
        await _restore(raw, _PAYLOAD_MEMBERS[name], body, fetch)
    return _read_frame(_UP_FRAMES, name, raw, body)
