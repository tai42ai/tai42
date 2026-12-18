"""The errors of an author's jq program, raised on both sides of the jq seam, and of the jq library's proof.

Each program error is the author's input failing, never the platform's transport: they are stamped
``BAD_INPUT`` and carry no transport marker. A failure of the compute pool that runs the
program is the pool's own error and never one of these. The compile that proves a chunk of the jq library ran
past ``JQ_TIMEOUT_SECONDS`` and its worker was killed raises :class:`JqLibraryProofTimeoutError`, ``UNAVAILABLE``:
the library is not refused, it is unproven, and the next proof may pass. A program larger than
``JQ_COMPILED_CACHE_SOURCE_BYTES`` raises :class:`JqCacheBoundError`: the program is over a configured deployment
limit, as with the budget.
"""

from tai42_contract.errors import ErrorKind, UnavailableError


class JqProgramError(ValueError):
    """The author's jq program failed.

    It does not compile, it raised while it ran, it ran past its budget, it is larger than the compiled cache's
    bound, or it emitted nothing where a value is required.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class JqCompileError(JqProgramError):
    """The program does not compile: jq's compile error located in the author's lines, or the seam's refusal."""


class JqLibraryError(JqCompileError):
    """The jq library does not build: a library file or def is refused, named in the message.

    Every program that composes the library raises it until the library changes.
    """


class JqLibraryProofTimeoutError(UnavailableError):
    """The compile that proves a chunk of the jq library ran past ``JQ_TIMEOUT_SECONDS`` and its worker was killed.

    The library is not refused: it is unproven, and the next proof may pass.
    """


class JqEvaluationError(JqProgramError):
    """The compiled program raised while it ran, or gave a value that cannot be read.

    The message is jq's runtime message verbatim, or names why the value cannot be read.
    """


class JqBudgetExceededError(JqProgramError):
    """The program ran past ``JQ_TIMEOUT_SECONDS`` and its worker was killed.

    The message names the budget and the program.
    """


class JqNoOutputError(JqProgramError):
    """The program emitted nothing where one value is required."""


class JqCacheBoundError(JqProgramError):
    """A program is larger than ``JQ_COMPILED_CACHE_SOURCE_BYTES``, the most program source a compiled cache holds.

    The program is over a configured deployment limit, as with the budget. The message names the program's size
    and the bound.
    """

    @classmethod
    def over_bound(cls, what: str, size: int, bound: int) -> "JqCacheBoundError":
        """The error for ``what`` (the jq text a cache would hold) of ``size`` bytes over ``bound``."""
        return cls(
            f"jq {what} is {size} bytes, over JQ_COMPILED_CACHE_SOURCE_BYTES={bound}; "
            "raise the bound or shrink the program"
        )


__all__ = [
    "JqBudgetExceededError",
    "JqCacheBoundError",
    "JqCompileError",
    "JqEvaluationError",
    "JqLibraryError",
    "JqLibraryProofTimeoutError",
    "JqNoOutputError",
    "JqProgramError",
]
