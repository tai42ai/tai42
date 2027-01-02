"""The refusal of a submitted form its own ``submitted`` check declined, and what a log says of it."""

from __future__ import annotations

from traceback import TracebackException
from typing import Any

from tai42_contract.interactions import FormReactionError
from tai42_kit.utils.error_text import error_text

__all__ = ["SubmittedCheckRejectedError", "declined_submit_text"]


class SubmittedCheckRejectedError(FormReactionError):
    """The form's ``submitted`` reaction returned per-field errors: the answer is refused and the form stays open.

    Carries the form's ``interaction_id`` and the handler's ``errors`` map (field name -> message) so the door can
    surface it. Distinct from :class:`~tai42_contract.interactions.FormReactionHandlerError` (a handler that
    raised/timed out) — here the handler ran cleanly and DECLINED the submission.
    """

    def __init__(self, interaction_id: str, errors: dict[str, Any]) -> None:
        """Carry the handler's per-field ``errors`` (field name -> message) so the door can surface them."""
        self.interaction_id = interaction_id
        self.errors = errors
        super().__init__(f"submission rejected by the form's submitted check: {errors}")


def declined_submit_text(failure: BaseException) -> str | None:
    """What a log says of ``failure`` where a declined submit is in its traceback; ``None`` for any other.

    The refusal, and an error raised from it, is told by its type, the form and the refused fields. The handler's
    messages can repeat what a person typed, and they stand in the refusal's text, its traceback and its causes'
    texts: a log takes none of these. An error met while the refusal was handled is told by its own text and its own
    traceback, the refusal behind it named in those words.
    """
    own: list[BaseException] = []
    shown: BaseException | None = failure
    while shown is not None and shown not in own:
        refusal = _declined_submit_under(shown)
        if refusal is not None:
            told = (
                f"{type(shown).__name__}: the submitted check of form {refusal.interaction_id} declined "
                f"fields {sorted(refusal.errors)}"
            )
            return f"{_own_text(own)}\nraised while this was handled: {told}" if own else told
        own.append(shown)
        shown = shown.__cause__ or (None if shown.__suppress_context__ else shown.__context__)
    return None


def _declined_submit_under(error: BaseException) -> SubmittedCheckRejectedError | None:
    """The declined submit ``error`` is, or is raised from."""
    causes: list[BaseException] = []
    cause: BaseException | None = error
    while cause is not None and cause not in causes:
        if isinstance(cause, SubmittedCheckRejectedError):
            return cause
        causes.append(cause)
        cause = cause.__cause__
    return None


def _own_text(own: list[BaseException]) -> str:
    """The text and the traceback of ``own``, an error and those under it in turn, and of nothing under the last."""
    rendered = last = TracebackException.from_exception(own[0])
    for _ in own[1:]:
        under = last.__cause__ or last.__context__
        if under is None:
            break
        last = under
    last.__cause__ = last.__context__ = None
    return f"{type(own[0]).__name__}: {error_text(own[0])}\n{''.join(rendered.format()).rstrip()}"
