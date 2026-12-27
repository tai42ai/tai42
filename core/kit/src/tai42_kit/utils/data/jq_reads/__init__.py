"""What a jq program reads: a static analysis of a program's reads of its input and its variables.

:func:`parse` a program with its prelude, :meth:`Program.analyse` it, and hand it each source :func:`narrowed` to its
:class:`ReadSet` (:func:`handed_variables` for its variables).
"""

from tai42_kit.utils.data.jq_reads.facts import ReadSet, SourceReads
from tai42_kit.utils.data.jq_reads.free_calls import free_calls
from tai42_kit.utils.data.jq_reads.hand import handed_variables, narrowed, narrowed_first
from tai42_kit.utils.data.jq_reads.program import Program, parse

__all__ = [
    "Program",
    "ReadSet",
    "SourceReads",
    "free_calls",
    "handed_variables",
    "narrowed",
    "narrowed_first",
    "parse",
]
