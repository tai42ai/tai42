"""The names map: what each program reads by field path, read once per text and library in a worker."""

import pytest

from tai42_kit.states.template_jq import attachment_functions
from tai42_kit.utils.data import jq_names
from tai42_kit.utils.data.jq_errors import JqBudgetExceededError
from tai42_kit.utils.data.jq_library import build_library
from tai42_kit.utils.data.jq_library_provider import pinned
from tai42_kit.utils.data.jq_names import read_names, read_names_job
from tai42_kit.utils.data.jq_reads import ReadSet, SourceReads, handed_variables, tokens
from tai42_kit.utils.data.jq_util import run_with_library, undefined_calls

pytestmark = pytest.mark.usefixtures("empty_jq_library")

_WHOLE = SourceReads(frozenset(), whole=True)


@pytest.fixture(autouse=True)
def _empty_map():
    jq_names._names.clear()
    yield
    jq_names._names.clear()


@pytest.fixture
def jobs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The texts each names job is handed."""
    handed: list[list[str]] = []

    async def counted(job, texts, *rest, timeout):
        handed.append(list(texts))
        return await run_with_library(job, texts, *rest, timeout=timeout)

    monkeypatch.setattr(jq_names, "run_with_library", counted)
    return handed


async def test_a_program_reads_the_paths_it_names_by_source() -> None:
    (reads,) = await read_names([".left.a.b, $table.rows.first"], fields=("left", "right"), variables=("table",))
    assert reads.fields == {
        "left": SourceReads.of({"a": SourceReads.of({"b": _WHOLE})}),
        "right": SourceReads.of({}),
    }
    assert reads.variables == {"table": SourceReads.of({"rows": SourceReads.of({"first": _WHOLE})})}
    assert (reads.document, reads.fallback_reason) == (None, None)


async def test_the_input_is_one_document_when_no_fields_are_named() -> None:
    (reads,) = await read_names([".left.a"], fields=None, variables=())
    assert reads.document == SourceReads.of({"left": SourceReads.of({"a": _WHOLE})})
    assert reads.fields == {}


async def test_the_texts_the_map_lacks_are_read_in_one_job(jobs: list[list[str]]) -> None:
    first = await read_names([".a", ".b", ".a"], fields=None, variables=())
    second = await read_names([".b", ".c"], fields=None, variables=())
    assert jobs == [[".a", ".b"], [".c"]]
    assert first[0] == first[2]
    assert second[0] == first[1]


async def test_a_program_is_read_with_the_library_functions_it_reaches_and_anew_under_another_library(
    jobs: list[list[str]],
) -> None:
    text = "tail(.row)"
    with pinned(build_library({"one.jq": "def tail(f): f | last_of; def last_of: .end.x;"})):
        (one,) = await read_names([text], fields=None, variables=())
    with pinned(build_library({"one.jq": "def tail(f): f | .start;"})):
        (other,) = await read_names([text], fields=None, variables=())
    assert one.document == SourceReads.of({"row": SourceReads.of({"end": SourceReads.of({"x": _WHOLE})})})
    assert other.document == SourceReads.of({"row": SourceReads.of({"start": _WHOLE})})
    assert jobs == [[text], [text]]


async def test_a_program_reading_a_functions_values_reads_its_states_and_is_handed_nothing_for_them() -> None:
    functions = attachment_functions(
        state="t",
        template="one",
        path=["part"],
        declarations={"d": 1},
        parameters={},
        programs={"n": ".n + $declarations.d"},
    )
    states = {"t": {"part": {"n": 1, "m": 2}}, "u": 3}
    with pinned(build_library({}, functions)):
        (reads,) = await read_names(["tjq_t__one__n({})"], fields=None, variables=("states",))
    assert reads.fallback_reason is None
    assert "tjq__t__one__declarations" in reads.variables
    assert handed_variables({"states": states}, reads) == {"states": {"t": {"part": {"n": 1}}}}


async def test_a_call_nothing_defines_reads_every_source_whole_and_names_the_function() -> None:
    (reads,) = await read_names([".left.a | gone(1)"], fields=("left",), variables=())
    reason = "calls gone/1, which no library or template defines"
    assert reads == ReadSet(document=None, fields={"left": _WHOLE}, variables={}, fallback_reason=reason)


async def test_the_functions_a_read_names_are_the_ones_the_check_names() -> None:
    texts = [".a | gone(1) + lost", "known | keys", "def own: 1; own"]
    with pinned(build_library({"one.jq": "def known: .b;"})):
        reads = await read_names(texts, fields=None, variables=())
        undefined = await undefined_calls(texts)
    assert undefined == [{"gone/1", "lost/0"}, frozenset(), frozenset()]
    assert [read.fallback_reason for read in reads] == [
        "calls gone/1, lost/0, which no library or template defines",
        None,
        None,
    ]


async def test_a_text_that_cannot_be_read_reads_every_source_whole_and_the_others_are_read() -> None:
    broken, sound = await read_names([".a |", ".b"], fields=None, variables=())
    assert broken == ReadSet.whole("a truncated program (expected an expression)")
    assert sound.document == SourceReads.of({"b": _WHOLE})


async def test_a_call_of_a_library_def_that_cannot_be_read_reads_every_source_whole_and_the_others_are_read() -> None:
    with pinned(build_library({"one.jq": "def odd: other::f;"})):
        calling, sound = await read_names([".a | odd", ".b"], fields=None, variables=())
    assert calling == ReadSet.whole(
        "calls odd/0 of jq library file 'one.jq', which cannot be read: a module reference '::'"
    )
    assert sound.document == SourceReads.of({"b": _WHOLE})


async def test_reading_past_the_timeout_raises() -> None:
    text = ", ".join(f".k{i} | [.[] | select(.x == {i})]" for i in range(3000))
    with pytest.raises(JqBudgetExceededError, match=r"read_names_job exceeded 0\.05s"):
        await read_names([text], fields=None, variables=(), timeout=0.05)


def test_a_library_def_many_programs_reach_is_read_once_and_held_once(monkeypatch: pytest.MonkeyPatch) -> None:
    scanned: list[str] = []
    scan = tokens._scan

    def counted(text: str, i: int, *, in_interpolation: bool):
        scanned.append(text)
        return scan(text, i, in_interpolation=in_interpolation)

    programs = 10
    library = build_library(
        {"one.jq": "def shared: .s; " + " ".join(f"def f{n}: shared | .k{n};" for n in range(programs))}
    )
    monkeypatch.setattr(tokens, "_scan", counted)
    reads = read_names_job(library, [f".x | f{n}" for n in range(programs)], None)

    assert [one.document for one in reads] == [
        SourceReads.of({"x": SourceReads.of({"s": SourceReads.of({f"k{n}": _WHOLE})})}) for n in range(programs)
    ]
    assert sum("def shared" in text for text in scanned) == 1
    (shared,) = library.by_name["shared"]
    assert all(library.compose(f"f{n}", "").defs[0].read is shared.read for n in range(programs))
