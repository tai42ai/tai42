"""A program run over the real jq on what its analysis says it reads, against the run on the whole data."""

from tai42_kit.utils.data.jq_reads import ReadSet, handed_variables, narrowed
from tai42_kit.utils.data.jq_util import run_jq_bounded

_DATA = {
    "meta": {"p": "text", "n": 4},
    "info": {"a": {"p": 10}, "b": "y"},
    "left": {
        "a": [{"p": 1, "q": "x"}, {"p": 2}],
        "b": [{"p": 2, "q": ["y", "z"]}],
        "c": ["text"],
        "d": [3],
        "e": [None],
    },
    "right": {"a": {"p": 5}, "b": [1, 2, 3], "c": False, "f": {"q": "w"}},
    "end": None,
}
_VARIABLES = {"x": {"p": 7, "q": [1]}, "y": {"s": {"f": 1}, "r": {"f": [2]}}}
VARIABLE_NAMES = ("x", "y")
# More values than any generated program emits, so a comparison of two runs sees every value.
_EMIT_LIMIT = 10_000


def keeps_a_source_bounded(reads: ReadSet) -> bool:
    sources = (*reads.variables.values(), *filter(None, (reads.document,)))
    return reads.fallback_reason is None and not all(source.whole for source in sources)


async def _run(program: str, data: object, prelude: str, variables: dict) -> tuple[str, object]:
    try:
        return "ok", await run_jq_bounded(program, data, _EMIT_LIMIT, prelude=prelude, variables=variables)
    except ValueError as exc:
        return "error", str(exc)


async def same_on_the_cut(program: str, prelude: str, reads: ReadSet) -> bool:
    """The program's results and errors on what it is handed equal those on the whole data and variables."""
    cut = await _run(program, narrowed(_DATA, reads.document), prelude, handed_variables(_VARIABLES, reads))
    return cut == await _run(program, _DATA, prelude, _VARIABLES)


async def same_on_the_field_cut(program: str, reads: ReadSet) -> bool:
    """As :func:`same_on_the_cut`, with each field the reads name a source of its own, cut to what is read of it."""
    data = {
        name: narrowed(value, reads.fields[name]) if name in reads.fields else value for name, value in _DATA.items()
    }
    cut = await _run(program, data, "", handed_variables(_VARIABLES, reads))
    return cut == await _run(program, _DATA, "", _VARIABLES)
