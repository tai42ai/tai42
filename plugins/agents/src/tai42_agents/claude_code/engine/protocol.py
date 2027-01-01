"""The protocol between the worker's holder and the engine's daemon inside the sandbox session: its frames.

A frame is an object of the protocol's version ``v`` and its ``type``; its other members are the fields
of the type's class below. A member that is ``ABSENT`` is one the frame does not carry, which ``None`` is
not: it is carried as ``null``. An ``event``, a ``call`` or an ``ask`` too large for the bound travels
without its payload, and with ``spilled``, which names the file that holds it.

This module runs in the worker and, with no ``tai42_agents`` installed, in the session: it imports the
standard library alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, ClassVar, Final, Literal

PROTOCOL_VERSION: Final = 2

#: The ``claude-agent-sdk`` release the engine is written against, the one ``hello`` must report.
CLAUDE_AGENT_SDK_VERSION: Final = "0.2.187"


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
    """The start exec's stdin: the SDK's composed options and the settings this engine life runs by.

    ``remote_control`` is the Remote Control session's name, the session's id, where the template asks for
    the owner terminal, and ``None`` where it does not.
    """

    type: ClassVar[str] = "start"

    options: dict[str, Any]
    frame_max_bytes: int
    scrub_transcript: bool
    log_tail_lines: int
    lock_wait_interval_seconds: float
    event_result_max_bytes: int
    turn_timeout_seconds: float
    exec_timeout_seconds: float
    remote_control: str | None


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

    ``acknowledged`` is the newest frame id among the events on the log, or a later one the holder
    acknowledged. Where it names the daemon's own engine life, the daemon drops each kept ``event`` at or
    below it, and each kept ``turn_done`` at or below it with its turn's ``figures``; it presents every
    other kept frame again unless ``turn`` or ``asks`` answers it, or ``held`` names it: the holder has that
    one and answers it on this connection or a later one.
    """

    type: ClassVar[str] = "attach"

    acknowledged: str | None
    turn: OpenTurn | None
    asks: list[RaisedAsk]
    held: list[str]


@dataclass(frozen=True, kw_only=True, slots=True)
class Attachment:
    """A file of the input in the turn's inbox.

    ``converted`` is its conversion's result, a file of its own there; ``conversion_error`` says why it could not be
    converted.
    """

    path: str
    media_type: str
    kind: str
    converted: Attachment | Absent = ABSENT
    conversion_error: str | Absent = ABSENT


@dataclass(frozen=True, kw_only=True, slots=True)
class UnseenLine:
    """A line of the conversation from before the input that the engine did not answer, with its files."""

    role: Literal["user", "assistant"]
    content: str
    attachments: list[Attachment]


@dataclass(frozen=True, kw_only=True, slots=True)
class TurnInput:
    """What the person sent: the text as written, ``None`` where they sent files alone.

    ``unseen`` holds the conversation's lines from before it, oldest first.
    """

    text: str | None
    attachments: list[Attachment]
    unseen: list[UnseenLine]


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
    """The acknowledgement of an ``event``, a ``turn_done`` with its turn's ``figures``, or a ``fail``."""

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
    """The credential files were written again, with the options as they now compose; replied to by ``taken``.

    ``secret`` names the credential files whose values are credentials, empty where none is placed; a file
    it does not name only locates or switches, as a region does.
    """

    type: ClassVar[str] = "credentials"

    signin: ConnectionSignin | SettingSignin
    secret: list[str]
    options: dict[str, Any]


@dataclass(frozen=True, kw_only=True, slots=True)
class TurnOpenedFrame:
    """The number of the turn an ``engine_turn`` runs under, or the refusal's text, and that frame's acknowledgement."""

    type: ClassVar[str] = "turn_opened"

    seq: int
    turn: int | Absent = ABSENT
    error: str | Absent = ABSENT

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
    """An up frame the daemon keeps until its acknowledgement, presented on each new relay whose holder lacks it.

    ``seq`` is the daemon's own number, rising over the engine's life. The holder reads kept frames in
    ``seq`` order and acknowledges an ``event`` only once the log holds it or, for one no log keeps, once it
    is handed on.
    """

    seq: int


@dataclass(frozen=True, kw_only=True, slots=True)
class HelloFrame:
    """The daemon's first frame on a connection: the engine as it stands once it read the ``attach``.

    ``turn`` is the platform's number of the turn it has open. ``unanswered`` is each id of the ``attach``'s
    ``held`` whose answer the daemon has not read: one given on an earlier connection was lost with it.
    """

    type: ClassVar[str] = "hello"

    engine_id: str
    sdk_version: str
    state: Literal["idle", "mid_turn"]
    unanswered: list[str]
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
class ToolPermission:
    """The tool call a permission question is about, its input as given: the holder writes the question's text.

    ``tool_name`` is the engine's name of the tool, ``platform_tool`` the platform's own, ``None`` where the tool is
    none of the bridge's. ``reason`` and ``blocked_path`` are why it is asked about and
    the path it was stopped at, each ``None`` where the engine names none.
    """

    tool_name: str
    platform_tool: str | None
    tool_input: dict[str, Any]
    reason: str | None
    blocked_path: str | None


@dataclass(frozen=True, kw_only=True, slots=True)
class AskFrame(KeptUpFrame):
    """A question to the session's person, its text or the tool call it asks about; acknowledged by ``ask_raised``."""

    type: ClassVar[str] = "ask"

    turn: int
    work_id: str | Absent = ABSENT
    question: str | ToolPermission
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
class FailFrame(KeptUpFrame):
    """A failure the daemon met with no numbered turn open, which fails the session; acknowledged by ``ack``.

    Inside a numbered turn a failure is the turn's ``error`` event instead.
    """

    type: ClassVar[str] = "fail"

    code: str
    message: str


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
    | FailFrame
    | TakenFrame
    | RewindResultFrame
    | ShutdownResultFrame
    | RelayEndFrame
    | FatalFrame
)
