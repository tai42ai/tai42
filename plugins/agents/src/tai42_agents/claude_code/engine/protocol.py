r"""The protocol between the worker's holder and the engine's daemon inside the sandbox session.

A frame is a JSON object preceded by its byte length in decimal and a newline, ``<length>\n<json>``.
It names the protocol's version ``v`` and its ``type``; its other members are the fields of the type's
class below. A member that is ``ABSENT`` is left out of the JSON, which ``None`` is not: it is ``null``.

An up frame's body is bounded: one whose body would pass the bound has its one payload member written
whole to a workspace file, ``spilled`` naming it in the member's place. A down frame has no bound.

This module runs in the worker and, with no ``tai42_agents`` installed, in the session: it imports the
standard library alone.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum, StrEnum
from functools import cache
from types import NoneType, UnionType
from typing import Any, ClassVar, Final, Literal, Union, get_args, get_origin, get_type_hints

PROTOCOL_VERSION: Final = 2

#: The ``claude-agent-sdk`` release the engine is written against, the one ``hello`` must report.
CLAUDE_AGENT_SDK_VERSION: Final = "0.2.187"


class ErrorCode(StrEnum):
    """Every error code the kind writes; a code the platform writes is none of them."""

    # The engine's start.
    ENGINE_START_FAILED = "engine_start_failed"
    ENGINE_VERSION_MISMATCH = "engine_version_mismatch"
    # The connect of the SDK's client.
    RESUME_FAILED = "resume_failed"
    ENGINE_SERVER_FAILED = "engine_server_failed"
    PLUGIN_LOAD_FAILED = "plugin_load_failed"
    LOGIN_FAILED = "login_failed"
    REMOTE_CONTROL_REFUSED = "remote_control_refused"
    # A write under the session's home.
    HOME_WRITE_FAILED = "home_write_failed"
    # The holder's reader met a ``ProtocolFault``; the relay passed the sandbox's output bound.
    ENGINE_PROTOCOL = "engine_protocol"
    RELAY_KILLED = "relay_killed"
    # A turn, and what it asks of the platform.
    TURN_TIMEOUT = "turn_timeout"
    TURN_BOUND = "turn_bound"
    ENGINE_RESULT_ERROR = "engine_result_error"
    UNKNOWN_ASK = "unknown_ask"
    DESCRIBE_FAILED = "describe_failed"
    # A rewind.
    REWIND_REFUSED = "rewind_refused"
    # The steps a shutdown owes, carried on ``shutdown_result`` alone.
    TRANSCRIPT_REDACTION_FAILED = "transcript_redaction_failed"
    CREDENTIAL_REMOVAL_FAILED = "credential_removal_failed"


class ProtocolFault(Exception):  # noqa: N818 - the protocol's own word for what a side cannot read
    """What one side read is no frame of this protocol; the text names the fault and what was read.

    ``read`` is what was read, as it came.
    """

    def __init__(self, fault: str, read: bytes) -> None:
        """Build the fault's text from its name and what was read."""
        super().__init__(f"{fault}: {read.decode(errors='backslashreplace').removesuffix('\n')}")
        self.read = read


class Absent(Enum):
    """The type of ``ABSENT``, a member the frame does not carry."""

    ABSENT = "absent"


ABSENT: Final = Absent.ABSENT


def _require(condition: bool, rule: str) -> None:
    if not condition:
        raise ValueError(rule)


def _require_one(first: object, second: object, rule: str) -> None:
    _require((first is ABSENT) is not (second is ABSENT), rule)


@dataclass(frozen=True, kw_only=True, slots=True)
class FrameError:
    """A refusal or a failure a frame carries: its code, and a text a person reads."""

    code: str
    message: str


# --- Down frames: the holder to the daemon --------------------------------------------------


@dataclass(frozen=True, kw_only=True, slots=True)
class KeptDownFrame:
    """A down frame the holder keeps, and sends again on each new relay, until the daemon's reply names its ``id``.

    The daemon takes an ``id`` once, and answers one it already took with the same reply.
    """

    id: str


@dataclass(frozen=True, kw_only=True, slots=True)
class StartFrame:
    """The start exec's stdin: the SDK's composed options and the settings this engine life runs by."""

    type: ClassVar[str] = "start"

    options: dict[str, Any]
    frame_max_bytes: int
    scrub_transcript: bool
    log_tail_lines: int
    lock_wait_interval_seconds: float
    event_result_max_bytes: int
    turn_timeout_seconds: float
    exec_timeout_seconds: float


@dataclass(frozen=True, kw_only=True, slots=True)
class OpenTurn:
    """The turn the log holds open; ``frame_id`` is its ``engine_turn``'s where the engine originated it."""

    turn: int
    frame_id: str | None


@dataclass(frozen=True, kw_only=True, slots=True)
class RaisedAsk:
    """An ask the platform raised: the id of the ``ask`` frame that asked, and the platform's id."""

    frame_id: str
    ask_id: str


@dataclass(frozen=True, kw_only=True, slots=True)
class AttachFrame:
    """A relay's first frame: what the log already holds of the engine's up frames.

    ``acknowledged`` is the newest frame id on the log. Where it names the daemon's own engine life, the
    daemon drops each kept ``event`` at or below it, and each kept ``turn_done`` at or below it with its
    turn's ``figures``; it presents every other kept frame again unless ``turn`` or ``asks`` answers it.
    """

    type: ClassVar[str] = "attach"

    acknowledged: str | None
    turn: OpenTurn | None
    asks: list[RaisedAsk]


@dataclass(frozen=True, kw_only=True, slots=True)
class Attachment:
    """A file of the input in the turn's inbox."""

    path: str
    media_type: str
    kind: str


@dataclass(frozen=True, kw_only=True, slots=True)
class TurnInput:
    """What the person sent: the text as written, ``None`` where they sent files alone."""

    text: str | None
    attachments: list[Attachment]


@dataclass(frozen=True, kw_only=True, slots=True)
class ReachTool:
    """A platform tool of the session's reach."""

    name: str
    description: str


@dataclass(frozen=True, kw_only=True, slots=True)
class TurnFrame(KeptDownFrame):
    """Run one turn; replied to by ``taken``."""

    type: ClassVar[str] = "turn"

    turn: int
    input_id: str
    input: TurnInput
    reach: list[ReachTool]


@dataclass(frozen=True, kw_only=True, slots=True)
class InterruptFrame(KeptDownFrame):
    """Stop the turn; replied to by ``taken``."""

    type: ClassVar[str] = "interrupt"

    turn: int


@dataclass(frozen=True, kw_only=True, slots=True)
class AnswerFrame(KeptDownFrame):
    """An ask's end; replied to by ``taken``."""

    type: ClassVar[str] = "answer"

    ask_id: str
    outcome: Literal["answered", "expired", "withdrawn"]
    answer: Any | Absent = ABSENT
    cause: str | Absent = ABSENT

    def __post_init__(self) -> None:
        """Hold the answer and the cause to their outcomes."""
        _require(
            (self.answer is not ABSENT) is (self.outcome == "answered"), "an answer goes with the outcome answered"
        )
        _require((self.cause is not ABSENT) is (self.outcome == "withdrawn"), "a cause goes with the outcome withdrawn")


@dataclass(frozen=True, kw_only=True, slots=True)
class CallResultFrame:
    """A bridge call's end, and its ``call`` frame's acknowledgement."""

    type: ClassVar[str] = "call_result"

    call_id: str
    ok: bool
    result: Any | Absent = ABSENT
    error: str | Absent = ABSENT

    def __post_init__(self) -> None:
        """Hold the result and the error to ``ok``."""
        _require((self.result is not ABSENT) is self.ok, "a result goes with a call that is ok")
        _require((self.error is ABSENT) is self.ok, "an error goes with a call that is not ok")


@dataclass(frozen=True, kw_only=True, slots=True)
class DescribeResultFrame:
    """A tool's full definition, or why there is none, and its ``describe`` frame's acknowledgement."""

    type: ClassVar[str] = "describe_result"

    name: str
    definition: dict[str, Any] | Absent = ABSENT
    error: str | Absent = ABSENT

    def __post_init__(self) -> None:
        """Hold the frame to one outcome."""
        _require_one(self.definition, self.error, "a describe_result carries a definition or an error")


@dataclass(frozen=True, kw_only=True, slots=True)
class AckFrame:
    """The acknowledgement of an ``event`` the log holds, or of a ``turn_done`` and its turn's ``figures``."""

    type: ClassVar[str] = "ack"

    seq: int


@dataclass(frozen=True, kw_only=True, slots=True)
class AskRaisedFrame:
    """The platform's id of an ask, or its refusal's text, and the ``ask`` frame's acknowledgement."""

    type: ClassVar[str] = "ask_raised"

    seq: int
    ask_id: str | Absent = ABSENT
    error: str | Absent = ABSENT

    def __post_init__(self) -> None:
        """Hold the frame to one outcome."""
        _require_one(self.ask_id, self.error, "an ask_raised carries an ask_id or an error")


@dataclass(frozen=True, kw_only=True, slots=True)
class ConnectionSignin:
    """The turn's sign-in is a connection, made the ``way`` whose label a person reads."""

    way: str
    label: str


@dataclass(frozen=True, kw_only=True, slots=True)
class SettingSignin:
    """The turn's sign-in is the deployment's credential, the value of the named setting."""

    setting: str


@dataclass(frozen=True, kw_only=True, slots=True)
class CredentialsFrame(KeptDownFrame):
    """The credential files were written again, with the options as they now compose; replied to by ``taken``."""

    type: ClassVar[str] = "credentials"

    signin: ConnectionSignin | SettingSignin
    options: dict[str, Any]


@dataclass(frozen=True, kw_only=True, slots=True)
class TurnOpenedFrame:
    """The number of the turn an ``engine_turn`` runs under, or the open's refusal, and that frame's acknowledgement."""

    type: ClassVar[str] = "turn_opened"

    seq: int
    turn: int | Absent = ABSENT
    error: FrameError | Absent = ABSENT

    def __post_init__(self) -> None:
        """Hold the frame to one outcome."""
        _require_one(self.turn, self.error, "a turn_opened carries a turn or an error")


@dataclass(frozen=True, kw_only=True, slots=True)
class RewindFrame(KeptDownFrame):
    """Rewind the conversation and the files to the turn's start; replied to by ``rewind_result``."""

    type: ClassVar[str] = "rewind"

    turn: int


@dataclass(frozen=True, kw_only=True, slots=True)
class ShutdownFrame(KeptDownFrame):
    """End the engine; replied to by ``shutdown_result``."""

    type: ClassVar[str] = "shutdown"


DownFrame = (
    StartFrame
    | AttachFrame
    | TurnFrame
    | InterruptFrame
    | AnswerFrame
    | CallResultFrame
    | DescribeResultFrame
    | AckFrame
    | AskRaisedFrame
    | CredentialsFrame
    | TurnOpenedFrame
    | RewindFrame
    | ShutdownFrame
)


# --- Up frames: the daemon to the holder ----------------------------------------------------


@dataclass(frozen=True, kw_only=True, slots=True)
class KeptUpFrame:
    """An up frame the daemon keeps, and presents again on a new relay, until its acknowledgement.

    ``seq`` is the daemon's own number, rising over the engine's life. The holder reads kept frames in
    ``seq`` order and acknowledges an ``event`` only once the log holds it.
    """

    seq: int


@dataclass(frozen=True, kw_only=True, slots=True)
class HelloFrame:
    """The daemon's first frame on a connection; ``turn`` is the platform's number of the turn it has open."""

    type: ClassVar[str] = "hello"

    engine_id: str
    sdk_version: str
    state: Literal["idle", "mid_turn"]
    turn: int | Absent = ABSENT

    def __post_init__(self) -> None:
        """Hold the turn to the state."""
        _require((self.turn is not ABSENT) is (self.state == "mid_turn"), "a turn goes with the state mid_turn")


@dataclass(frozen=True, kw_only=True, slots=True)
class EngineEvent:
    """An event of the session's vocabulary, as the engine produced it."""

    name: str
    data: dict[str, Any]


@dataclass(frozen=True, kw_only=True, slots=True)
class EventFrame(KeptUpFrame):
    """An event of the turn, or of the open work ``work_id`` names; acknowledged by ``ack``."""

    type: ClassVar[str] = "event"

    turn: int
    work_id: str | Absent = ABSENT
    event: EngineEvent


@dataclass(frozen=True, kw_only=True, slots=True)
class AskFrame(KeptUpFrame):
    """A question to the session's person; acknowledged by ``ask_raised``."""

    type: ClassVar[str] = "ask"

    turn: int
    work_id: str | Absent = ABSENT
    question: str
    answer_format: str
    options: list[str] | Absent = ABSENT
    schema: dict[str, Any] | Absent = ABSENT


@dataclass(frozen=True, kw_only=True, slots=True)
class CallFrame(KeptUpFrame):
    """A call of a platform tool; acknowledged by ``call_result``."""

    type: ClassVar[str] = "call"

    turn: int
    work_id: str | Absent = ABSENT
    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True, kw_only=True, slots=True)
class EngineTurnFrame(KeptUpFrame):
    """A turn the engine originated asks for its number; acknowledged by ``turn_opened``, or by a ``turn`` crossing it.

    ``kind`` is the vendor's word for what started the turn, ``None`` where the engine has not named it yet.
    """

    type: ClassVar[str] = "engine_turn"

    kind: str | None


@dataclass(frozen=True, kw_only=True, slots=True)
class DescribeFrame(KeptUpFrame):
    """A request for a platform tool's full definition; acknowledged by ``describe_result``."""

    type: ClassVar[str] = "describe"

    name: str


@dataclass(frozen=True, kw_only=True, slots=True)
class FiguresFrame(KeptUpFrame):
    """A result's figures, each ``None`` where the result reported none; acknowledged with its turn's ``turn_done``."""

    type: ClassVar[str] = "figures"

    turn: int
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None


@dataclass(frozen=True, kw_only=True, slots=True)
class TurnDoneFrame(KeptUpFrame):
    """A turn's last frame; acknowledged by ``ack``.

    ``origin_kind`` is on a turn the engine originated alone: the vendor's word on the turn's result,
    ``None`` where the result names none.
    """

    type: ClassVar[str] = "turn_done"

    turn: int
    origin_kind: str | Absent | None = ABSENT


@dataclass(frozen=True, kw_only=True, slots=True)
class TakenFrame:
    """The daemon took the ``turn``, ``interrupt``, ``answer`` or ``credentials`` frame of this ``id``."""

    type: ClassVar[str] = "taken"

    id: str


@dataclass(frozen=True, kw_only=True, slots=True)
class RewindResultFrame:
    """The end of the ``rewind`` of this ``id``."""

    type: ClassVar[str] = "rewind_result"

    id: str
    files_restored: bool | Absent = ABSENT
    error: FrameError | Absent = ABSENT

    def __post_init__(self) -> None:
        """Hold the frame to one outcome."""
        _require_one(self.files_restored, self.error, "a rewind_result carries files_restored or an error")


@dataclass(frozen=True, kw_only=True, slots=True)
class ShutdownResultFrame:
    """The end of the ``shutdown`` of this ``id``: one error per owed step that failed, in the steps' order."""

    type: ClassVar[str] = "shutdown_result"

    id: str
    ok: Literal[True] | Absent = ABSENT
    errors: list[FrameError] | Absent = ABSENT

    def __post_init__(self) -> None:
        """Hold the frame to one outcome."""
        _require_one(self.ok, self.errors, "a shutdown_result carries ok or errors")
        _require(self.errors != [], "a shutdown_result's errors name at least one")


@dataclass(frozen=True, kw_only=True, slots=True)
class RelayEndFrame:
    """The relay's own last frame, in the place of the up frame that would take its output past its bound."""

    type: ClassVar[str] = "relay_end"


@dataclass(frozen=True, kw_only=True, slots=True)
class FatalFrame:
    """The daemon's last frame: the failure it exits on."""

    type: ClassVar[str] = "fatal"

    message: str


UpFrame = (
    HelloFrame
    | EventFrame
    | AskFrame
    | CallFrame
    | EngineTurnFrame
    | DescribeFrame
    | FiguresFrame
    | TurnDoneFrame
    | TakenFrame
    | RewindResultFrame
    | ShutdownResultFrame
    | RelayEndFrame
    | FatalFrame
)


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


def spill_path(turn: int, seq: int) -> str:
    """The workspace-relative path of the file a frame's payload is spilled to."""
    return f".outbox/{turn}/frames/{seq}"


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
    if spilled.member != member or not isinstance(place, dict) or name in place:
        raise ProtocolFault(f"a malformed frame, it spills {spilled.member} where {member} belongs", body)
    try:
        payload = await fetch(spilled.path)
    except Exception as error:
        read = f"{type(error).__name__}: {error}".encode(errors="backslashreplace")
        raise ProtocolFault(f"the spilled file {spilled.path} could not be read", read) from error
    if len(payload) != spilled.bytes:
        raise ProtocolFault(f"the spilled file {spilled.path} holds {len(payload)} bytes, not {spilled.bytes}", body)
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

    A frame the stream's end cut short was never acknowledged, so its sender presents it again.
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
