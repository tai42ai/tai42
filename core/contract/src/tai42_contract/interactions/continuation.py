"""The driver-continuation context for an async ``ask``.

Two generic context variables naming registered tools a resuming driver binds:

* the RESUME continuation — the tool that resumes the CURRENT driver when a tool
  async-suspends. The resuming driver SETS it around a tool dispatch; the platform
  READS it when an ``ask`` is raised with ``mode="async"``, stamping the value
  onto the parked interaction as its ``continuation_tool``.
* the COMPLETION continuation — the :class:`DeliveryAddress` a driver fires with the FINAL
  answer when a resumed run drives to a clean terminal (not a re-park), so a deferred response
  is delivered out of band: the delivery tool, an opaque routing context the tool reads to route
  that answer back, and the conversation thread the run belongs to. A driver binds it around a
  run and keeps it with its own resume state; an address naming no tool (the default) means no
  completion delivery is wired.

The resume continuation is a bare tool name. The platform runs it with
``{"interaction_id", "ask_result", "answered_by"}``: ``ask_result`` is the value the parked call
reads in place of the ask, which the driver hands back to it unchanged; ``answered_by`` is who
resolved the park — the answering principal's id, or the machinery's provenance where the
machinery resolved it (its expiry, a person's cancel). It is always the
:class:`~tai42_contract.interactions.AskAnswer` JSON a synchronous ask returns (the answer, the
message the answering reply quoted and the answer's params). On an answer it is mapped by the
output stage of every preset the park sits under between the driver's call and the ask, so a
parked asker reads what a synchronous asker reads. On expiry its ``answer`` is
:data:`EXPIRY_ANSWER` and its ``reply_to`` and ``params`` are null; no output stage maps it.

Both context variables are a generic platform mechanism that never names a consumer, a session, or
any engine state — the address's ``context`` is fully opaque to this contract (it carries no
route/consumer/thread meaning here) and MUST be JSON-serializable, since a durable resume path
round-trips it. A resume name of ``None`` (the default) means no resuming
driver is bound, and an async ask raised there fails loudly.

The platform declares to the driver it resumes whether it delivers the outcome itself
(:func:`drive_is_redelivered`), and delivers an answer again whose resume ended in a plain raise.
A resume runs no step of a run whose earlier resume had begun: what that one started may have run. It tells the end the
run recorded, drives a run no resume of which began, and else ends the run failed. A driver that parks on the kit's park
index tells a begun step from the barrier it holds, after it has told a recorded end, and ends the run on it. It marks
the beginning with ``DriveLease.begin()`` right before the first step it runs.

The rest is shared vocabulary: the chain routing a platform seam binds around a nested dispatch
and the keys its fires carry, the completion statuses, and the signals and errors that cross the
delivery seam (the park markers' vocabulary is :mod:`tai42_contract.interactions.park_markers`).
The logic over them — park adoption, the marker builders/readers, the kill handlers, the outcome
text — lives in ``tai42_kit.interactions``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from pydantic import BaseModel, model_validator

from tai42_contract.errors import ErrorKind
from tai42_contract.interactions.reply_text import validate_reply_text

if TYPE_CHECKING:
    from tai42_contract.interactions.caller_ask_landing import CallerAskLanding
    from tai42_contract.interactions.run_door import RunDoor, SeenRunDoor

__all__ = [
    "CHAINED_PARK_KEY_PREFIX",
    "CHAINED_PARK_TOKEN_KEY",
    "EXPIRY_ANSWER",
    "PARK_COMPLETION_FAILED",
    "PARK_COMPLETION_SUCCEEDED",
    "ChainedResume",
    "DeliveryAddress",
    "NestedParkOwnershipError",
    "ParkDeliveryUnauthorizedError",
    "ParkResumeUnauthorizedError",
    "RunTerminalFailed",
    "chained_door",
    "chained_holder_landing",
    "chained_lineage",
    "current_run_face",
    "drive_is_redelivered",
    "get_chained_resume",
    "get_park_completion",
    "get_resume_continuation_tool",
    "open_nested_run_face",
    "outer_run_face",
    "reset_chained_resume",
    "reset_drive_redelivery",
    "reset_park_completion",
    "reset_resume_continuation_tool",
    "reset_resumed_lineage",
    "set_chained_resume",
    "set_drive_redelivery",
    "set_park_completion",
    "set_resume_continuation_tool",
    "set_resumed_lineage",
]

# The keys the completion fire itself writes into its payload beside the bound context; a
# context carrying one of them would be silently overwritten by the fire (or, for ``reply``,
# reach the address tool as if it were the target's participant-facing text), so it is refused.
_FIRE_PAYLOAD_KEYS: Final[frozenset[str]] = frozenset({"thread_id", "result", "completion_id", "status", "reply"})


class DeliveryAddress(BaseModel, frozen=True, extra="forbid"):
    """Where a run's deferred final answer is delivered.

    The delivery tool and its opaque routing context; the conversation thread the run belongs to
    is its door context's. Every field is required, so a stored address that lacks one fails to
    decode loudly.
    """

    tool: str | None
    context: dict[str, Any] | None

    @model_validator(mode="after")
    def _reserved_keys(self) -> DeliveryAddress:
        clash = sorted(set(self.context or {}) & _FIRE_PAYLOAD_KEYS)
        if clash:
            raise ValueError(f"completion context may not carry the fire payload's own key(s) {clash}")
        return self


_NO_DELIVERY: Final[DeliveryAddress] = DeliveryAddress(tool=None, context=None)

_park_completion: ContextVar[DeliveryAddress] = ContextVar("tai42_park_completion", default=_NO_DELIVERY)


class ChainedResume(NamedTuple):
    """The cross-driver chain routing a nested driver captures at park time.

    A run whose nested tool ran on ANOTHER driver re-enters that waiting run ACROSS drivers by
    firing a chain-delivery tool at its own terminal. The three facts that fire needs ride this
    contextvar, bound by the platform around the nested dispatch and captured by the nested driver
    onto its own park index (never on ``_park_completion``, which is left carrying only the door's
    out-of-band address so it flows down unchanged):

    * ``delivery_tool`` — the chain-delivery tool the terminal fires to re-enter the ancestor;
    * ``chain_key`` — the key the ancestor's park is recorded under and the fire reverses back to it;
    * ``asked_by`` — the ANCESTOR's own call chain, passed on the chain re-entry as
      ``continues_chain`` so the ancestor's re-park records its OWN chain, not the descendant's plus
      the chain tool's name.
    """

    delivery_tool: str
    chain_key: str
    asked_by: tuple[str, ...]


class _Dispatcher(NamedTuple):
    """The run that made a nested dispatch: its door, ``None`` outside any, and its declaration as a holder."""

    door: SeenRunDoor | None
    holder_landing: CallerAskLanding | None


class _ResumeFrame(NamedTuple):
    """The resume binding of the current context: the driver continuation, the chain routing and the crossed lineage.

    ``continuation_tool`` is the bound driver continuation. ``routing`` is the chain routing bound
    around the current nested dispatch. ``lineage`` holds the chain key of every chained call whose
    run face the context crossed, outermost first: a key joins it when a driver binds its resume
    continuation under the routing that carries it, or with a resumed run's own
    (:func:`set_resumed_lineage`). ``face`` identifies the run the context
    belongs to: a token minted fresh by every :func:`set_resume_continuation_tool` bind and by
    :func:`open_nested_run_face`, compared by identity only. ``outer_face`` is the face a nested run's
    face was opened in, ``None`` for a run that binds a continuation of its own or is resumed. ``dispatcher``
    is who made the dispatch ``routing`` is bound around, ``None`` without a routing.
    """

    continuation_tool: str | None
    routing: ChainedResume | None
    lineage: tuple[str, ...]
    face: object
    outer_face: object | None = None
    dispatcher: _Dispatcher | None = None


# The frame outside any driver and any chained dispatch, under the root run face.
_UNBOUND: Final[_ResumeFrame] = _ResumeFrame(None, None, (), object())

_resume_frame: ContextVar[_ResumeFrame] = ContextVar("tai42_resume_frame", default=_UNBOUND)


def get_chained_resume() -> ChainedResume | None:
    """The chain routing bound around the current nested dispatch, or ``None`` when unchained."""
    return _resume_frame.get().routing


def chained_door() -> RunDoor | None:
    """The door of the run that made the current nested dispatch, for the platform to store: its binding is taken.

    ``None`` when unchained, or when that run was started at no door.
    """
    dispatcher = _resume_frame.get().dispatcher
    return None if dispatcher is None or dispatcher.door is None else dispatcher.door.take()


def chained_holder_landing() -> CallerAskLanding | None:
    """The caller-ask declaration the run that made the current nested dispatch stood under as a holder, or ``None``."""
    dispatcher = _resume_frame.get().dispatcher
    return None if dispatcher is None else dispatcher.holder_landing


def chained_lineage() -> tuple[str, ...]:
    """The chain keys of every chained call whose run face the current context crossed, outermost first.

    A key joins when a driver binds its resume continuation under the routing that carries it (a
    nested run starts), and a bind under a key already here goes back to that call, dropping the
    keys after it. A parked run driven on starts with every key its step is nested under
    (:func:`set_resumed_lineage`). A park raised by the dispatcher itself, under its own binding, is nested
    under none of its own calls and records nothing of them. Empty outside any crossed chained call.
    """
    return _resume_frame.get().lineage


def set_resumed_lineage(chain_keys: Sequence[str]) -> Token[_ResumeFrame]:
    """Start a resumed run nested in the chained calls ``chain_keys``, outermost first; return the reset token.

    For the drive of a parked run, and for a fire at a waiting one, under the calls its step is nested in. No routing
    is bound and nothing of the surrounding context's nesting is kept.
    """
    frame = _resume_frame.get()
    return _resume_frame.set(_ResumeFrame(frame.continuation_tool, None, tuple(chain_keys), frame.face))


def reset_resumed_lineage(token: Token[_ResumeFrame]) -> None:
    """Restore the chain routing and the lineage to the values captured in ``token``."""
    _resume_frame.reset(token)


def set_chained_resume(routing: ChainedResume | None) -> Token[_ResumeFrame]:
    """Bind ``routing`` as the current nested dispatch's chain routing and return the reset token.

    The lineage is not extended here: the routing's key joins it only when a nested run binds its
    continuation under it (:func:`set_resume_continuation_tool`). A ``None`` routing starts a new,
    empty lineage: a dispatch nothing can wait on keeps no chain of an outer dispatch.

    The dispatching run's door and its holder's caller-ask declaration are read here, in its own
    frame (:func:`chained_door`, :func:`chained_holder_landing`): what the dispatch reaches may run in
    another run's.
    """
    # Function-local: both modules name this one's types.
    from tai42_contract.interactions.caller_ask_landing import holder_caller_ask_landing
    from tai42_contract.interactions.run_door import see_run_door

    frame = _resume_frame.get()
    if routing is None:
        return _resume_frame.set(frame._replace(routing=None, lineage=(), dispatcher=None))
    dispatcher = _Dispatcher(see_run_door(), holder_caller_ask_landing())
    return _resume_frame.set(frame._replace(routing=routing, dispatcher=dispatcher))


def reset_chained_resume(token: Token[_ResumeFrame]) -> None:
    """Restore the chain routing and its lineage to the values captured in ``token``."""
    _resume_frame.reset(token)


_drive_redelivery: ContextVar[bool] = ContextVar("tai42_drive_redelivery")


def drive_is_redelivered() -> bool:
    """Whether the platform itself delivers the outcome of the current resume, nobody waiting inline for it.

    ``True`` where it does: a drive that ends in a plain raise has its answer delivered again, and a driver that finds
    the step begun ends the run. ``False`` where a resumer waits for the resume's outcome and is given the raise.

    Raises:
        RuntimeError: Nothing declared it around the resume.
    """
    try:
        return _drive_redelivery.get()
    except LookupError:
        raise RuntimeError(
            "nothing declared whether the platform redelivers the resume it drives: a resume runs inside the "
            "platform's declaration"
        ) from None


def set_drive_redelivery(redelivered: bool) -> Token[bool]:
    """Declare whether the platform delivers the outcome of the resume it drives now; return the reset token.

    The platform calls this around a resume, and resets it with :func:`reset_drive_redelivery`.
    """
    return _drive_redelivery.set(redelivered)


def reset_drive_redelivery(token: Token[bool]) -> None:
    """Restore the declaration to the value captured in ``token``."""
    _drive_redelivery.reset(token)


# --- the platform delivery signals ------------------------------------------------------
#
# A resuming driver's continuation face RETURNS the outermost run's next outcome; the platform's
# delivery chokepoint reads that return and delivers it. Two exception signals cross that seam.


class RunTerminalFailed(Exception):  # noqa: N818 (a control-flow signal, not an *Error condition)
    """A run reached a TERMINAL that must be delivered FAILED — do NOT retry.

    A driver's run face RAISES this on every failed terminal — a first run and a resume alike —
    carrying the failed ``outcome`` as its payload. Each caller handles the one raise by what it
    owns: the platform (a conversation turn, a door, the delivery chokepoint) records and delivers
    the ``outcome`` WHOLE with a FAILED status, never reading a key inside it; a driver that nests
    another run catches it and reads the ``outcome`` its own engine wrote. Distinct from a PLAIN
    raise, which means "transient — retain the due record and redeliver".

    A RETURN from a run face is never a failure: it is a SUCCESS value, or a typed contract value
    that is no end (:class:`~tai42_contract.interactions.SuspendedInteraction` /
    :class:`~tai42_contract.interactions.ResumeBuffered` /
    :class:`~tai42_contract.interactions.ResumeHandedOff`). A failure is always this raise.

    ``outcome`` is an OPAQUE payload the platform never inspects: it is written by whichever driver
    raised the failure and read only by that driver (or a run of the same engine). It MUST be a
    plain, JSON-serializable mapping, since a driver whose nested-dispatch seam serializes the
    failure (a checkpointed graph) carries ``outcome`` across that seam and re-raises this type with
    the payload intact.

    ``reply`` is optional participant-facing text for a conversation door: the platform shows it
    to the participant in place of its fixed failure line, and never inspects or changes it. It is
    validated to the same bound as a route's ``reply_texts`` members (a non-blank string of at most
    :data:`~tai42_contract.interactions.REPLY_TEXT_MAX_CHARS` characters), so an invalid value
    raises :class:`pydantic.ValidationError` at the raise site. The target that sets it owns that
    it is safe for the participant and carries no internal detail; ``None`` means no reply, and
    the door keeps its fixed text. A seam that converts the SAME failure
    (:class:`~tai42_contract.interactions.RunFailed` to this type and back, or a re-raise with the
    payload intact) keeps the reply. A driver that reshapes a nested failure into a failure of its
    own sets its own reply, or none: a nested failure's reply is never forwarded on its own.

    ``run_delivery_id`` names the run that failed, where a resume ends a run other than the one whose
    question it was driven for: the platform delivers the failure under that run's id. ``None`` is the
    run whose question was answered. A seam that converts the same failure keeps it too; a failure of
    the driver's own names its own run, or none.
    """

    def __init__(self, outcome: Any, *, reply: str | None = None, run_delivery_id: str | None = None) -> None:
        """Carry the failed ``outcome`` the ladder delivers FAILED, its optional ``reply`` and the run it is of."""
        super().__init__("run reached a terminal to deliver FAILED")
        self.outcome = outcome
        self.run_delivery_id = run_delivery_id
        self.reply = validate_reply_text(reply) if reply is not None else None


class ParkResumeUnauthorizedError(Exception):
    """A driver continuation face was invoked outside its run's own resume drive.

    A driver's resume face and cross-driver chain-delivery tool are dispatchable by name at the
    run-tool door and the MCP edge, so the platform gates them: a face may produce a run's outcome
    ONLY inside the platform's resume of that run. Raised when the ambient run-authorization
    context does not name the resumed interaction, its run's delivery identity, or a chained call
    the resumed interaction is nested under.
    """

    # A refusal to authorize the caller, not a caller input error or a transient unavailability.
    __tai_error_kind__ = ErrorKind.UNAUTHORIZED


class ParkRunTakenDownError(Exception):
    """The run was taken down (cancelled, erased or expired) and nothing of it may run on.

    A resume face, a chain re-entry or a new park of the run is refused with it.
    """

    # A conflict with the run's state: the run is gone, the caller's input is not at fault.
    __tai_error_kind__ = ErrorKind.CONFLICT


class RunIdentityUnboundError(Exception):
    """A waiting run's own identity is refused as it is woken: the run cannot go on and is ended, never woken again.

    The text names the refusal by the role of the party refused, never by an id.
    """

    __tai_error_kind__ = ErrorKind.UNAUTHORIZED


class ParkDeliveryUnauthorizedError(Exception):
    """A door's delivery-address tool was invoked outside the platform's own delivery fire.

    A door's out-of-band delivery address is a registered tool, dispatchable by name at the
    run-tool door and the MCP edge; only the platform's delivery ladder may fire it. Raised when
    the ambient delivery-fire context is absent or names a different ``completion_id`` than the one
    the tool was asked to deliver.
    """

    # A refusal to authorize the caller, not a caller input error or a transient unavailability.
    __tai_error_kind__ = ErrorKind.UNAUTHORIZED


# The ``answer`` of the ``ask_result`` a continuation receives when its interaction expired
# unanswered — the generic marker a resuming consumer reads to run its expiry branch instead of a
# real answer.
EXPIRY_ANSWER: Final[dict[str, bool]] = {"tai42:interaction_expired": True}


# The shared terminal-status vocabulary a completion fire names its outcome with. The
# resuming driver (which owns the parked run's terminal), the platform's kill ladder (which
# takes a run down) and the delivery tool (which maps the outcome back to the caller) all key
# on these SAME strings, so neither side has to name the other to agree on the wire
# vocabulary — the contract is the single shared point.
#
# The generic completion-fire payload the platform dispatches the address's delivery tool with
# is the opaque bound context merged with the run's thread (its door context's) and the terminal
# outcome:
#
#     {**address.context, "thread_id": <str|None>, "result": <terminal outcome>,
#      "completion_id": <str>, "status": <status>[, "reply": <str>]}
#
# where ``address`` is the bound :class:`DeliveryAddress`, ``result`` is the run's terminal
# outcome value, ``completion_id`` is the stable idempotency id of the resolved terminal, and
# ``status`` is one of the three terminal constants below. ``reply`` is present ONLY on a
# ``PARK_COMPLETION_FAILED`` fire whose failure carries a target reply
# (:class:`RunTerminalFailed` / :class:`~tai42_contract.interactions.RunFailed` ``reply``) and
# absent otherwise; an address tool bound for a door that shows participant-facing text accepts
# an optional ``reply`` and shows it in place of its fixed failure line. Every fire key is
# reserved: a bound context may not carry one (:class:`DeliveryAddress` refuses it).
# ``PARK_COMPLETION_SUCCEEDED`` names a clean-success terminal whose ``result`` the delivery
# tool maps back to the caller. ``PARK_COMPLETION_FAILED`` names ANY non-success terminal
# (failed/stopped/aborted/errored/lapsed) the delivery tool surfaces as its uniform notice; a
# delivery tool treats ``FAILED`` as the fail-safe default, so an unstamped fire never pushes
# a non-success payload through the success mapping. ``PARK_COMPLETION_WITHDRAWN`` names a run
# the platform took down ON PURPOSE (a cancel, or its thread, route or person erased): there is
# no outcome and NOTHING to say to the person, so a delivery tool delivers nothing and
# announces nothing. Only the platform's kill ladder fires ``WITHDRAWN``; a driver's own
# terminal is always ``SUCCEEDED`` or ``FAILED``.
PARK_COMPLETION_SUCCEEDED: Final[str] = "succeeded"
PARK_COMPLETION_FAILED: Final[str] = "failed"
PARK_COMPLETION_WITHDRAWN: Final[str] = "withdrawn"


class NestedParkOwnershipError(RuntimeError):
    """Raised when a caller would ADOPT a park raised under a DIFFERENT resume binding.

    A park has exactly one resume owner: the driver whose continuation the platform
    stamped onto the parked interaction. Only that owner is ever resumed for it, so a
    caller that turns a returned park sentinel into its own suspended state — recording
    resume state of its own against the same interaction — would wait for a resume that
    is never fired at it, and its own run would hang forever.
    """

    # The park is already claimed by another driver: a state conflict, not a caller input
    # error and not a transient unavailability.
    __tai_error_kind__ = ErrorKind.CONFLICT


# --- chained parks ---------------------------------------------------------------------
#
# A CHAINED call is a nested dispatch a chain routing is bound around: the caller parks on the
# CALL rather than on whatever interaction the nested run parks on, and the nested run's terminal
# fires the routing's delivery tool, which re-enters the caller with that terminal. The shared
# vocabulary lives here because several parties touch it: the platform seam that binds the
# routing, the kit's adoption seam that converts a returned park sentinel onto the chain key, and
# the delivery tool that reads the fire back.

# Namespace prefix on every chained resume key, so a key naming a CALL is never mistaken for a
# platform interaction id (they share one key space wherever a driver indexes its parks).
CHAINED_PARK_KEY_PREFIX: Final[str] = "tai42:chained-park:"

# The chained resume key, carried under this key in every chain fire's payload: the key the
# CALLER's park is recorded under and the delivery tool reverses back to it.
CHAINED_PARK_TOKEN_KEY: Final[str] = "chain_token"  # noqa: S105 constant identifier, not a secret value


def get_resume_continuation_tool() -> str | None:
    """The tool that resumes the current driver if a tool async-suspends, or ``None`` if none bound.

    ``None`` is the default, and applies to any code outside a driver dispatch.
    """
    return _resume_frame.get().continuation_tool


def set_resume_continuation_tool(tool_name: str | None) -> Token[_ResumeFrame]:
    """Bind ``tool_name`` as the current driver's resume continuation and return the reset token.

    The driver calls this around a tool dispatch; pass the returned token to
    :func:`reset_resume_continuation_tool` to restore the previous binding. The binding is the
    run's face: under a bound chain routing it crosses that routing's key into
    :func:`chained_lineage` (once — a driver re-binding per step under one routing does not repeat
    it, and a caller woken inside the drive of the run it waited on goes back to its own key, nested
    under none of its own calls), so every park the run raises records the chained call it is nested under. Every bind
    mints a fresh run face (:func:`current_run_face`). The reset restores the lineage and the face
    with the binding.
    """
    frame = _resume_frame.get()
    lineage = frame.lineage
    if frame.routing is not None:
        key = frame.routing.chain_key
        lineage = lineage[: lineage.index(key) + 1] if key in lineage else (*lineage, key)
    return _resume_frame.set(_ResumeFrame(tool_name, frame.routing, lineage, object(), dispatcher=frame.dispatcher))


def current_run_face() -> object:
    """The token of the run the current context belongs to, compared by identity.

    Outside any driver it is the root face. A fresh face is minted by every
    :func:`set_resume_continuation_tool` bind and by :func:`open_nested_run_face`; binding a chain
    routing keeps the face.
    """
    return _resume_frame.get().face


def outer_run_face() -> object | None:
    """The run face the current nested run's face was opened in, or ``None`` for a run nested in none.

    Set by :func:`open_nested_run_face`. Binding a chain routing keeps it; a run that binds a
    continuation of its own (:func:`set_resume_continuation_tool`) or that the platform resumes
    (:func:`set_resumed_lineage`) has none.
    """
    return _resume_frame.get().outer_face


def open_nested_run_face() -> Token[_ResumeFrame]:
    """Mint a fresh run face under the current continuation, routing and lineage; return the reset token.

    For a driver that runs a nested run under its parent's continuation: the nested run gets a face
    of its own while it resumes through the parent, and knows the parent's (:func:`outer_run_face`).
    Nothing joins the lineage. Reset with
    :func:`reset_resume_continuation_tool`.
    """
    frame = _resume_frame.get()
    return _resume_frame.set(frame._replace(face=object(), outer_face=frame.face))


def reset_resume_continuation_tool(token: Token[_ResumeFrame]) -> None:
    """Restore the resume continuation, the chain routing and the lineage to the values captured in ``token``.

    ``token`` comes from the matching :func:`set_resume_continuation_tool` call.
    """
    _resume_frame.reset(token)


def get_park_completion() -> DeliveryAddress:
    """The :class:`DeliveryAddress` a driver fires with a resumed run's FINAL answer.

    An address naming no tool and no context when no completion delivery is bound
    (the default, and any code outside a bound run).
    """
    return _park_completion.get()


def set_park_completion(tool: str | None = None, context: Mapping[str, Any] | None = None) -> Token[DeliveryAddress]:
    """Bind the current run's completion address and return the reset token.

    ``context`` is an opaque value the delivery tool reads to route the answer. A driver calls
    this around a run whose deferred final answer must be delivered out of band; ``context`` is
    treated as fully opaque here and MUST be JSON-serializable. Pass the returned token to
    :func:`reset_park_completion` to restore the previous value.

    ``tool`` defaults to ``None``: a driver on a run-face that carries no out-of-band
    delivery still binds a completion (typically to reset a prior binding for the nested
    run), naming no delivery tool.

    ADDRESS-TOOL CONTRACT: a ``tool`` bound here is an out-of-band delivery ADDRESS that
    only the platform's delivery ladder may fire. Every such address tool asserts the
    platform's delivery-fire context at entry — its first statement is
    ``tai42_app.interactions.assert_delivery_authorized(completion_id)`` on the payload's
    ``completion_id`` — so a caller naming it directly at the run-tool door or the MCP edge
    is refused (:class:`ParkDeliveryUnauthorizedError`) before it delivers anything.

    The fire payload carries the fire's own keys beside ``context`` (``thread_id``, ``result``,
    ``completion_id``, ``status`` and, on a failed fire whose failure carries one, ``reply``);
    a ``context`` carrying any of them is refused. An address tool bound for a door that shows
    participant-facing text accepts an optional ``reply``.
    """
    address = DeliveryAddress(tool=tool, context=dict(context) if context is not None else None)
    return _park_completion.set(address)


def reset_park_completion(token: Token[DeliveryAddress]) -> None:
    """Restore the completion continuation to the value captured in ``token``.

    ``token`` comes from the matching :func:`set_park_completion` call.
    """
    _park_completion.reset(token)
