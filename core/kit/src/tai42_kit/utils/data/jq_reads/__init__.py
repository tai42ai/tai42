"""What a jq program reads: a static analysis of a program's reads of its input and its variables.

:func:`parse` a program with its prelude, :meth:`Program.analyse` it under a :class:`Typing` (:class:`DocumentTyping`
for a program over one JSON document), and hand it each source :func:`narrowed` to its :class:`ReadSet`
(:func:`handed_variables` for its variables).
"""

from tai42_kit.utils.data.jq_reads.facts import Analysis, ConstantComparison, IndexFailure, ReadSet, SourceReads
from tai42_kit.utils.data.jq_reads.free_calls import free_calls
from tai42_kit.utils.data.jq_reads.hand import handed_variables, narrowed
from tai42_kit.utils.data.jq_reads.listener import ReadListener
from tai42_kit.utils.data.jq_reads.program import Program, parse
from tai42_kit.utils.data.jq_reads.typing import DocumentTyping, FunctionModel, SourceType, Typing

__all__ = [
    "Analysis",
    "ConstantComparison",
    "DocumentTyping",
    "FunctionModel",
    "IndexFailure",
    "Program",
    "ReadListener",
    "ReadSet",
    "SourceReads",
    "SourceType",
    "Typing",
    "free_calls",
    "handed_variables",
    "narrowed",
    "parse",
]
