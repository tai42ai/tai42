"""The caller-ask landing fact — whether a caller ask may land where the run stands.

Two kinds of run declare it, around the run they wait for. A door that starts a run which can host
a caller ask declares whether such an ask has a path back: an answer mapped to the caller AND a
resume of the parked run. A run that holds another run and takes that run's caller questions itself
declares, around the held run, that a caller ask lands with it; a holder that lets the question go
up declares nothing, and its door's declaration reaches the held run. The declaration in force is
that of whoever waits for the run's outcome: a resumer that waits inline is judged by its own, as a
holder where it holds the run, else its door's; a run nobody receives inline goes on under the one
its holder made as it started to wait, else its own door's. A declaration of ``None`` makes no claim
and nothing is refused on its account.

The ask park seam judges a caller ask by the declaration in force — a caller ask about to park where
landing is declared ABSENT would park nowhere, so the seam fails the run loudly with
:class:`CallerAskNoLanding` instead of persisting a question nothing can resolve. A park stores the
door's declaration alone, never a holder's: whoever waits for the parked run keeps its own beside it.

Door-agnostic by construction: the value carries only whether a caller ask can land and a label for
the refusal message; it names no route field, no tool, and no engine.
"""

from __future__ import annotations

from collections.abc import Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from pydantic import BaseModel

from tai42_contract.interactions.continuation import RunTerminalFailed

#: The builtin tool an agent or composed tool lists to ask its CALLER mid-run — a caller ask IS the ``ask`` tool
#: with ``to="caller"``. Named here so the landing rule, the seam's refusal and each door's fail-fast
#: all agree on the one tool the landing governs.
CALLER_ASK_TOOL = "ask"


def binds_caller_ask(tool_names: object) -> bool:
    """Whether a statically-known ``tool_names`` value names the caller-ask tool.

    A non-iterable (``None`` — an unresolved run-time tool set) or a string/bytes is treated as not
    binding it — the truthful answer, never a guess.
    """
    if not isinstance(tool_names, Iterable) or isinstance(tool_names, str | bytes):
        return False
    return CALLER_ASK_TOOL in tool_names


def caller_ask_no_landing_outcome(label: str) -> dict[str, Any]:
    """The opaque FAILED outcome for a caller ask with no landing on the door ``label``.

    Carried on :class:`CallerAskNoLanding` and recorded WHOLE by whichever
    door surfaces the failure; no key is read out of it. It names the door and the caller-ask tool so
    the recorded detail says where the ask had nowhere to land.
    """
    return {
        "tai42:caller_ask_no_landing": True,
        "route": label,
        "tool": CALLER_ASK_TOOL,
        "message": (
            f"a caller ask (the {CALLER_ASK_TOOL!r} tool) cannot land on {label!r}: "
            "it declares no reply/resume path for the caller's answer"
        ),
    }


class CallerAskLanding(BaseModel):
    """Whether a caller ask may land on the door that declared it.

    ``can_land`` is the declared fact (both a reply path and a resume path exist); ``label`` is the
    door's own name for itself (a route name, say), carried only so the seam's refusal names where
    the ask had nowhere to land. JSON-serializable, so a park carries it across to its resume.
    """

    can_land: bool
    label: str


class CallerAskNoLanding(RunTerminalFailed):
    """The ask park seam's refusal of a caller ask the declaration in force says cannot land.

    A :class:`~tai42_contract.interactions.RunTerminalFailed` carrying
    :func:`caller_ask_no_landing_outcome` of the declaring ``label`` as its ``outcome``, and that
    outcome's ``message`` as its own text. A run that dispatches other tools passes it through raw,
    never as a tool's error or a slot of its result. The driver whose own step met it ends its own
    run on it with that text and raises its own failed end, never this signal; a run holding that
    driver reads the end as a nested run's failure.

    ``label`` is the declaring door's or holder's name; a pickle or copy rebuilds the signal from it.
    """

    label: str

    def __init__(self, label: str) -> None:
        """Carry the no-landing ``outcome`` for the door or holder ``label``, its message as the text."""
        outcome = caller_ask_no_landing_outcome(label)
        super().__init__(outcome)
        self.args = (outcome["message"],)
        self.label = label

    def __reduce__(self) -> tuple[Any, ...]:
        """Rebuild from ``label``, never from the text ``args`` holds, then restore the instance's attributes."""
        return (type(self), (self.label,), self.__dict__)


_door_caller_ask_landing: ContextVar[CallerAskLanding | None] = ContextVar("tai42_caller_ask_landing", default=None)

# ``None`` while no holder stands; else a one-tuple of the holder's declaration, which may itself be ``None``.
_holder_caller_ask_landing: ContextVar[tuple[CallerAskLanding | None] | None] = ContextVar(
    "tai42_holder_caller_ask_landing", default=None
)


@contextmanager
def declare_caller_ask_landing(landing: CallerAskLanding | None) -> Generator[None]:
    """Declare the door's caller-ask landing for the duration of a run the door starts.

    ``None`` declares nothing — the door makes no claim. The previous value is restored on exit.
    """
    token = _door_caller_ask_landing.set(landing)
    try:
        yield
    finally:
        _door_caller_ask_landing.reset(token)


@contextmanager
def declare_holder_caller_ask_landing(landing: CallerAskLanding | None) -> Generator[None]:
    """Declare, around a held run, the caller-ask landing of the run that waits for its outcome.

    A run that takes the caller questions of a run it holds declares that they land with it
    (``can_land=True``); a resumer that waits for a resumed run's outcome hands on the declaration
    it stands under, ``None`` making no claim. It stands for this scope alone and outranks the
    door's, which stays readable under it through :func:`door_caller_ask_landing`. The previous
    holder's is restored on exit.
    """
    token = _holder_caller_ask_landing.set((landing,))
    try:
        yield
    finally:
        _holder_caller_ask_landing.reset(token)


@contextmanager
def restore_caller_ask_landing(landing: CallerAskLanding | None) -> Generator[None]:
    """Put a stored run's own door's landing back in force where the run goes on, no holder standing around it.

    For whoever wakes a run inside another run's drive: a holder around that drive waits for the other run, never for
    this one. The door's and the holder's declarations of the surrounding context are restored on exit.
    """
    holder = _holder_caller_ask_landing.set(None)
    try:
        with declare_caller_ask_landing(landing):
            yield
    finally:
        _holder_caller_ask_landing.reset(holder)


def door_caller_ask_landing() -> CallerAskLanding | None:
    """The door's caller-ask landing around the current run, whatever a holder declared, or ``None``."""
    return _door_caller_ask_landing.get()


def holder_caller_ask_landing() -> CallerAskLanding | None:
    """The declaration of the holder that stands around the current run, or ``None`` where none makes one."""
    holder = _holder_caller_ask_landing.get()
    return None if holder is None else holder[0]


def current_caller_ask_landing() -> CallerAskLanding | None:
    """The caller-ask landing in force: the holder's where one stands, else the door's, else ``None``."""
    holder = _holder_caller_ask_landing.get()
    if holder is not None:
        return holder[0]
    return _door_caller_ask_landing.get()
