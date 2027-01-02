"""Errors a mid-form reaction raises through the ``react`` facet.

One family so a consumer catches :class:`FormReactionError` and reaches every reaction failure.
Each error's ``reason`` is what the person is told of it; a handler's failure has none.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# The most characters a reaction error's ``reason`` holds. The reason can carry handler-supplied
# text (field names, a handler's error map), so this is an abuse ceiling: a real reason is far shorter.
FORM_REACTION_REASON_MAX_CHARS = 500


class FormReactionError(Exception):
    """A mid-form reaction that could not complete.

    ``reason`` is the sentence that tells the person why, at most
    :data:`FORM_REACTION_REASON_MAX_CHARS` characters. A longer sentence is kept whole
    as the exception message and shortened in ``reason`` to the bound with a trailing ellipsis; a WARNING
    tells its length and none of its text, which can repeat what a person typed.
    """

    def __init__(self, reason: str) -> None:
        """Carry ``reason`` (bounded), and use the whole sentence as the exception message."""
        if len(reason) > FORM_REACTION_REASON_MAX_CHARS:
            logger.warning(
                "%s reason is %d characters, over the %d-character bound; the person sees it shortened",
                type(self).__name__,
                len(reason),
                FORM_REACTION_REASON_MAX_CHARS,
            )
            self.reason = reason[: FORM_REACTION_REASON_MAX_CHARS - 1] + "…"
        else:
            self.reason = reason
        super().__init__(reason)


class FormReactionClosedError(FormReactionError):
    """The interaction is not an OPEN reacting form (missing, answered, or not reacting)."""


class FormReactionRequestError(FormReactionError):
    """The caller's reaction request is malformed (an undeclared event trigger, bad partial values)."""


class FormReactionHandlerError(FormReactionError):
    """The reaction handler raised, missed its deadline, or returned an invalid form update.

    How it failed is the exception's message, which repeats no value; the handler's own error, its cause, can.
    The reaction logs every such failure itself, so the surface that catches one does not log it again. It
    tells the person nothing, so ``reason`` is empty: a surface says that the form could not update, or was
    not submitted.
    """

    def __init__(self, failure: str) -> None:
        """Use ``failure`` as the exception message alone."""
        super().__init__("")
        self.args = (failure,)
