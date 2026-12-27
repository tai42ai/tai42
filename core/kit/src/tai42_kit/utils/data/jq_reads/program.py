"""The entry of the read analysis: parse a jq program with the prelude defs it reaches, then read what it reads.

A program that cannot be read (its text or its prelude cannot be tokenized or parsed, it nests too deep, or its
analysis takes too many steps) reads every source whole and names why (:attr:`ReadSet.fallback_reason`); it is never
cut short silently.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from tai42_kit.utils.data.jq_reads.errors import UnboundedProgramError
from tai42_kit.utils.data.jq_reads.evaluator import TOO_DEEP, evaluate
from tai42_kit.utils.data.jq_reads.facts import ReadSet
from tai42_kit.utils.data.jq_reads.prelude_defs import reached_prelude_defs
from tai42_kit.utils.data.jq_reads.syntax import JqParser
from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode
from tai42_kit.utils.data.jq_reads.tokens import tokenize

__all__ = ["Program", "parse"]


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
    try:
        definitions = reached_prelude_defs(text, prelude or "")
        tokens = [token for definition in definitions for token in definition.definition]
        tokens.extend(tokenize(text))
        return Program(JqParser(tokens).parse_program())
    except UnboundedProgramError as exc:
        return Program(exc)
    except RecursionError:
        return Program(UnboundedProgramError(TOO_DEEP))
