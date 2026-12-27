"""The entry of the read analysis: parse a jq program with the prelude defs it reaches, then read what it reads.

A program that cannot be read (its text or its prelude cannot be tokenized or parsed, it nests too deep, or its
analysis takes too many steps) reads every source whole and names why (:attr:`ReadSet.fallback_reason`); it is never
cut short silently.
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.evaluator import TOO_DEEP, evaluate
from tai42_kit.utils.data.jq_reads.facts import ReadSet
from tai42_kit.utils.data.jq_reads.prelude_defs import ReadDefs, reached_prelude_defs
from tai42_kit.utils.data.jq_reads.syntax import JqParser
from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode
from tai42_kit.utils.data.jq_reads.tokens import Token, tokenize

__all__ = ["Program", "parse", "parse_with_defs"]


@dataclass(frozen=True)
class Program:
    """A parsed jq program, or why it cannot be read."""

    parsed: SyntaxNode | UnboundedProgramError
    """The program, the prelude defs it reaches first; or the refusal naming the first construct it cannot read."""

    def analyse(self, fields: Sequence[str] | None = None) -> ReadSet:
        """What the program reads of its variables and of the ``fields`` of its ``.``, or of the ``.`` for ``None``.

        A program that cannot be read reads every source whole.
        """
        try:
            if isinstance(self.parsed, UnboundedProgramError):
                raise self.parsed
            return evaluate(self.parsed, fields)
        except UnboundedProgramError as exc:
            return ReadSet.whole(exc.reason, fields=fields)


def parse(text: str, prelude: str | None = None) -> Program:
    """The jq program ``text``, with the defs of ``prelude`` it reaches, as one program; never raises.

    The reached defs come first, in prelude order, so a call of one is followed as a call of a def of the program and
    a def's own parameters are read in the def's scope.
    """
    return _parsed(
        text,
        lambda: (token for one in reached_prelude_defs(text, prelude or "") for token in one.definition),
    )


def parse_with_defs(text: str, defs: Sequence[ReadDefs]) -> Program:
    """As :func:`parse`, with ``defs``, already read, all of them in front in the order given."""
    refusal = next((one.refusal for one in defs if one.refusal is not None), None)
    if refusal is not None:
        return Program(UnboundedProgramError(refusal))
    return _parsed(text, lambda: (token for one in defs for token in one.tokens))


def _parsed(text: str, front: Callable[[], Iterable[Token]]) -> Program:
    """The program ``text`` behind the tokens of the defs ``front`` gives; what either cannot be read for is kept."""
    try:
        return Program(JqParser([*front(), *tokenize(text)]).parse_program())
    except UnboundedProgramError as exc:
        return Program(exc)
    except RecursionError:
        return Program(UnboundedProgramError(TOO_DEEP))
