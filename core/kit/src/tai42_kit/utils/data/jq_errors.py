"""The errors of an author's jq program, raised on both sides of the jq seam.

Each program error is the author's input failing, never the platform's transport: they are stamped
``BAD_INPUT`` and carry no transport marker. A failure of the compute pool that runs the
program is the pool's own error and never one of these. A program heavier than
``JQ_COMPILED_CACHE_BYTES`` raises :class:`JqCacheBoundError`: the program is over a configured deployment
limit, as with the budget.

A message says what failed and where and quotes no line of the program: who runs a program may not be who may
read it.
"""

from tai42_contract.errors import ErrorKind


class JqProgramError(ValueError):
    """The author's jq program failed.

    It does not compile, it raised while it ran, it ran past its budget, it is larger than the compiled cache's
    bound, or it emitted nothing where a value is required.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class JqCompileError(JqProgramError):
    """The program does not compile: jq's compile error located in the author's lines, or the seam's refusal."""


class JqLibraryError(JqCompileError):
    """A jq library is refused: a file or a def of it, named in the message."""


class JqLibraryFileError(JqLibraryError):
    """One file of a jq library is refused.

    ``file`` is its id and ``reason`` what the message says after naming it.
    """

    def __init__(self, file: str, reason: str) -> None:
        """Refuse ``file`` for ``reason``, which opens with its own punctuation or space."""
        super().__init__(file, reason)
        self.file = file
        self.reason = reason

    def __str__(self) -> str:
        """The refusal, naming the file by its id."""
        return f"jq library file {self.file!r}{self.reason}"


class LibraryNeeded(Exception):  # noqa: N818 - a worker's answer, on which the job is sent again with the library
    """A compute worker's answer to a job named with a jq library it does not hold."""

    def __init__(self, digest: str) -> None:
        """``digest`` is the :attr:`~tai42_kit.utils.data.jq_library.JqLibrary.digest` of the library to hand over."""
        super().__init__(digest)
        self.digest = digest


class JqEvaluationError(JqProgramError):
    """The compiled program raised while it ran, or gave a value that cannot be read.

    The message is jq's runtime message verbatim, or names why the value cannot be read.
    """


class JqBudgetExceededError(JqProgramError):
    """The program ran past ``JQ_TIMEOUT_SECONDS`` and its worker was killed; the message names the budget."""


class JqNoOutputError(JqProgramError):
    """The program emitted nothing where one value is required."""


class JqCacheBoundError(JqProgramError):
    """A program is heavier than ``JQ_COMPILED_CACHE_BYTES``, the most memory a compiled cache holds.

    The program is over a configured deployment limit, as with the budget. The message names the program's weight
    and the bound.
    """

    @classmethod
    def over_bound(cls, weight: int, bound: int) -> "JqCacheBoundError":
        """The error for a program of ``weight`` bytes over ``bound``."""
        return cls(
            f"jq program takes about {weight} bytes of memory compiled, over JQ_COMPILED_CACHE_BYTES={bound}; "
            "raise the bound or shrink the program"
        )


__all__ = [
    "JqBudgetExceededError",
    "JqCacheBoundError",
    "JqCompileError",
    "JqEvaluationError",
    "JqLibraryError",
    "JqLibraryFileError",
    "JqNoOutputError",
    "JqProgramError",
    "LibraryNeeded",
]
