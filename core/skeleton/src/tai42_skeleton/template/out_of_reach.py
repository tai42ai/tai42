"""Whether a refusal was met at a stored text out of the acting principal's reach.

A text out of reach answers as one not stored, so the two are one answer. A stored-text write, a
library write and a restore compile bodies as the principal who makes them; a refusal with that
answer is left to the body's use, where it renders as its user and its failure is loud, so no write
and no restore row is lost to its maker's reach.
"""

from __future__ import annotations

from tai42_contract.states.errors import TemplateValidationError
from tai42_contract.template import TemplateNotFoundError
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.render import SchemaBodyError


def judged_at_use(exc: TemplateValidationError | SchemaBodyError | JqLibraryError) -> bool:
    """Whether the refusal ``exc`` met a stored text out of the acting principal's reach.

    ``exc`` is a program body's compile refusal, a by-id ``schema`` fragment's resolution refusal or the jq
    library's refusal of a file that does not render. It met one when the not-stored answer is any link of its
    ``__cause__`` chain, whichever layers raised over it.
    """
    seen: set[int] = set()
    cause = exc.__cause__
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, TemplateNotFoundError):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


__all__ = ["judged_at_use"]
