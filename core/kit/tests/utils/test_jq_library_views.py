"""A principal's view of the jq library: what its programs may call, and what the defs they reach may call."""

from __future__ import annotations

import pickle
from typing import Any

import pytest
from tai42_contract.jq_library import FunctionText

from tai42_kit.compute.testing import one_compute_worker
from tai42_kit.states.template_jq import STATES_VARIABLE_NAME, attachment_functions
from tai42_kit.utils.data import jq_util, jq_worker
from tai42_kit.utils.data.jq_errors import JqCompileError, JqLibraryError, JqLibraryFileError
from tai42_kit.utils.data.jq_library import NO_LIBRARY, JqLibrary, build_library, spelled_files
from tai42_kit.utils.data.jq_library_provider import pinned
from tai42_kit.utils.data.jq_names import read_names
from tai42_kit.utils.data.jq_util import (
    compile_check,
    library_callers,
    library_refusals,
    run_jq_first,
    undefined_calls,
)
from tai42_kit.utils.data.jq_worker import library_job

_FILES = {
    "alice/private.jq": "def helper: 20;",
    "alice/shared.jq": "def shared: helper + 1;",
    "bob/own.jq": "def of_bob: shared * 2;",
    "bob/reaching.jq": "def reaching: helper;",
    "platform.jq": "def common: 1;",
}
_OWNERS = {file: file.partition("/")[0] for file in _FILES}
_READERS: dict[str, frozenset[str] | None] = {
    "alice/private.jq": frozenset({"alice"}),
    "alice/shared.jq": frozenset({"alice", "bob"}),
    "bob/own.jq": frozenset({"bob"}),
    "bob/reaching.jq": frozenset({"bob"}),
    "platform.jq": None,
}


def _library(readers: dict[str, frozenset[str] | None] = _READERS) -> JqLibrary:
    return build_library(_FILES, owners=_OWNERS, readers=readers)


async def _run_as(principal: str, program: str, library: JqLibrary | None = None, **run: Any) -> object:
    with pinned((library or _library()).view_of(principal)):
        return await run_jq_first(program, None, **run)


async def test_a_program_calls_the_defs_of_its_view() -> None:
    assert await _run_as("alice", "helper + shared + common") == 42
    assert await _run_as("bob", "of_bob + common") == 43
    assert await _run_as("carol", "common") == 1


async def test_a_shared_def_carries_the_private_def_it_calls() -> None:
    assert await _run_as("bob", "shared") == 21


@pytest.mark.parametrize("program", ["helper", "shared + helper", "def own: helper; own"])
async def test_a_call_to_a_def_outside_the_view_is_refused_carried_or_not(program: str) -> None:
    with pytest.raises(JqCompileError, match=r"^helper/0 is not defined$"):
        await _run_as("bob", program)


async def test_a_call_of_the_prelude_is_read_in_the_view_and_one_the_prelude_answers_is_not() -> None:
    with pytest.raises(JqCompileError, match=r"^helper/0 is not defined$"):
        await _run_as("bob", "own", prelude="def own: helper;")
    assert await _run_as("bob", "helper + shared", prelude="def helper: 1;") == 22


async def test_a_def_calls_what_its_owner_sees_whoever_composes_it() -> None:
    refusal = r"^helper/0 is not defined at jq library file 'bob/reaching\.jq', def reaching/0$"
    for principal, readers in (("bob", _READERS), ("alice", {**_READERS, "bob/reaching.jq": None})):
        with pytest.raises(JqCompileError, match=refusal):
            await _run_as(principal, "reaching", _library(readers))


async def test_a_def_whose_callee_left_its_owners_view_fails_at_its_next_composition() -> None:
    assert await _run_as("bob", "of_bob") == 42
    unshared = _library({**_READERS, "alice/shared.jq": frozenset({"alice"})})
    with pytest.raises(JqCompileError, match=r"^shared/0 is not defined at jq library file 'bob/own\.jq'"):
        await _run_as("bob", "of_bob", unshared)


async def test_a_source_in_no_view_is_called_by_nobody_and_holds_its_names() -> None:
    disabled = {**_READERS, "platform.jq": frozenset[str]()}
    for principal in ("alice", "platform"):
        with pytest.raises(JqCompileError, match=r"^common/0 is not defined$"):
            await _run_as(principal, "common", _library(disabled))
    with pytest.raises(JqLibraryError, match=r"common/0 is defined twice"):
        build_library(
            {**_FILES, "z.jq": "def common: 2;"}, owners={**_OWNERS, "z.jq": "z"}, readers=_READERS | {"z.jq": None}
        )


async def test_a_program_the_reader_cannot_read_is_refused_for_a_carried_def_outside_its_view_it_names() -> None:
    bob = _library().view_of("bob")
    assert bob.compose("shared # continued \\\n", "").files == {"alice/shared.jq", "alice/private.jq"}
    assert bob.compose("helper # continued \\\n", "").files == frozenset()
    with pytest.raises(JqCompileError, match=r"^helper/0 is not defined$"):
        bob.compose("shared, helper # continued \\\n", "")


async def test_the_undefined_calls_and_the_reads_of_a_program_are_those_of_its_view() -> None:
    with pinned(_library().view_of("bob")):
        assert await undefined_calls(["shared", "helper + shared"]) == [frozenset(), {"helper/0"}]
        reads = await read_names([".a | shared", ".a | helper", ".a | reaching"], fields=None, variables=())
    assert [one.fallback_reason for one in reads] == [
        None,
        "calls helper/0, which no library or template defines",
        "helper/0 is not defined at jq library file 'bob/reaching.jq', def reaching/0",
    ]


async def test_the_files_of_a_view_are_refused_for_a_call_outside_it() -> None:
    refusals = await library_refusals(_library().view_of("bob"), {"bob/own.jq", "bob/reaching.jq"})
    assert [str(one) for one in refusals] == ["jq library file 'bob/reaching.jq': helper/0 is not defined"]


class TestTheDigest:
    def test_two_views_share_none_and_one_view_is_one(self) -> None:
        library = _library()
        views = [library.view_of(principal) for principal in ("alice", "bob", "carol")]
        assert len({library.digest, *(view.digest for view in views)}) == 4
        assert _library().view_of("bob").digest == views[1].digest
        assert views[0].view_of("bob").digest == views[1].digest

    def test_it_covers_who_owns_a_text_and_in_whose_view_it_is(self) -> None:
        unshared = {**_READERS, "alice/shared.jq": frozenset({"alice"})}
        transferred = {**_OWNERS, "platform.jq": "alice"}
        function = [FunctionText("f", 1, "def f($x): $x;", "a text", owner) for owner in ("alice", "bob")]
        digests = {
            _library().digest,
            _library(unshared).digest,
            build_library(_FILES, owners=transferred, readers=_READERS).digest,
            build_library(_FILES).digest,
            *(build_library({}, [one]).digest for one in function),
        }
        assert len(digests) == 6

    def test_a_library_of_one_view_is_its_own_view(self) -> None:
        library = build_library(_FILES)
        assert library.view_of("alice") is library
        assert NO_LIBRARY.view_of("alice") is NO_LIBRARY


def test_a_source_with_no_owner_or_no_readers_given_is_refused() -> None:
    with pytest.raises(ValueError, match="takes owners and readers together"):
        build_library(_FILES, owners=_OWNERS)
    with pytest.raises(KeyError, match="platform"):
        build_library(_FILES, owners=_OWNERS, readers={k: v for k, v in _READERS.items() if k != "platform.jq"})


# The template is alice's and the state bob's: carol uses neither.
_SOURCE = "template 'one' on state 't'"
_STATES = {STATES_VARIABLE_NAME: {"t": {"one": {"n": 4}}}}


def _attached(programs: dict[str, str], owner: str = "alice") -> list[FunctionText]:
    return attachment_functions(
        state="t", template="one", path=["one"], declarations={}, parameters={}, programs=programs, owner=owner
    )


def _with_attached(functions: list[FunctionText]) -> JqLibrary:
    return build_library(_FILES, functions, owners=_OWNERS, readers={**_READERS, _SOURCE: frozenset({"bob"})})


class TestAnAttachmentsFunctions:
    async def test_they_call_each_other_whoever_owns_the_template_and_what_its_owner_sees(self) -> None:
        library = _with_attached(_attached({"top": "tjq_base({}) + helper", "base": ".n"}))
        assert await _run_as("bob", "tjq_t__one__top({})", library, variables=_STATES) == 24
        for principal in ("alice", "carol"):
            with pytest.raises(JqCompileError, match=r"^tjq_t__one__top/1 is not defined$"):
                await _run_as(principal, "tjq_t__one__top({})", library, variables=_STATES)

    async def test_a_call_outside_the_view_of_the_templates_owner_is_refused(self) -> None:
        library = _with_attached(_attached({"top": "helper"}, owner="bob"))
        with pytest.raises(JqCompileError, match=r"^helper/0 is not defined at template 'one' on state 't', def tjq__"):
            await _run_as("bob", "tjq_t__one__top({})", library, variables=_STATES)

    async def test_given_with_a_call_they_are_in_its_view_and_call_what_the_templates_owner_sees(self) -> None:
        with one_compute_worker(), pinned(_library().view_of("carol")):
            given = _attached({"top": "helper"})
            await compile_check("tjq_t__one__top({}) + common", variables=_STATES, functions=given)
            with pytest.raises(JqCompileError, match=r"^helper/0 is not defined$"):
                await compile_check("tjq_t__one__top({}) + helper", variables=_STATES, functions=given)
            assert await undefined_calls(["tjq_t__one__top({}) + helper"], given) == [{"helper/0"}]

    async def test_a_function_given_with_no_owner_calls_what_the_view_it_is_given_in_sees(self) -> None:
        given = [FunctionText("f", 1, "def f($x): helper;", "a text")]
        for principal, refused in (("alice", False), ("bob", True)):
            with pinned(_library().view_of(principal)):
                check = compile_check("f(1)", functions=given)
                if not refused:
                    await check
                    continue
                with pytest.raises(JqCompileError, match=r"^helper/0 is not defined at a text, def f/1$"):
                    await check


async def test_the_views_of_one_library_are_handed_to_a_worker_once(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[object] = []

    class _Here:
        async def run(self, job, library, *args, timeout):
            sent.append(library)
            return job(library, *args)

    monkeypatch.setattr(jq_worker, "_library", None)
    monkeypatch.setattr(jq_util, "compute_pool", _Here)
    library = _library()
    for principal, undefined in (("alice", frozenset()), ("bob", {"helper/0"}), ("alice", frozenset())):
        with pinned(library.view_of(principal)):
            assert await undefined_calls(["helper"]) == [undefined]
    assert sent == [library.digest, library, library.digest, library.digest]


async def test_a_functions_values_travel_once_with_the_library_and_are_bound_in_each_view_it_is_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[object] = []

    class _Here:
        async def run(self, job, *args, timeout):
            if job is library_job:
                sent.append(args[0])
            return pickle.loads(pickle.dumps(job))(*pickle.loads(pickle.dumps(args)))  # noqa: S301 - its own bytes

    monkeypatch.setattr(jq_worker, "_library", None)
    monkeypatch.setattr(jq_util, "compute_pool", _Here)
    function = FunctionText("held", 0, "def held: $held_value;", _SOURCE, "alice", {"held_value": {"n": 5}})
    library = build_library(
        _FILES, [function], owners=_OWNERS, readers={**_READERS, _SOURCE: frozenset({"alice", "bob"})}
    )
    for principal in ("alice", "bob"):
        assert await _run_as(principal, "held.n", library) == 5
    with pytest.raises(JqCompileError, match=r"^held/0 is not defined$"):
        await _run_as("carol", "held.n", library)
    assert sent == [library.digest, library, library.digest, library.digest]


async def test_a_warm_worker_serves_no_view_the_program_of_another() -> None:
    with one_compute_worker():
        assert await _run_as("alice", "helper") == 20
        with pytest.raises(JqCompileError, match=r"^helper/0 is not defined$"):
            await _run_as("bob", "helper")


async def test_a_file_whose_owner_is_not_known_calls_what_the_view_composing_it_holds() -> None:
    files = {"alice.jq": "def helper: 20;", "open.jq": "def doubled: helper * 2;"}
    library = build_library(
        files,
        owners={"alice.jq": "alice", "open.jq": None},
        readers={"alice.jq": frozenset({"alice"}), "open.jq": None},
    )

    assert await _run_as("alice", "doubled", library) == 40
    with pytest.raises(JqCompileError, match="helper/0"):
        await _run_as("bob", "doubled", library)


async def test_the_callers_of_a_file_are_each_other_file_and_the_def_it_calls() -> None:
    files = {
        "a.jq": "def base: 1; def more($n): base + $n;",
        "b.jq": "def b: base + more(1); def again: base;",
        "c.jq": "def c: def base: 9; base;",
        "d.jq": "def d: b;",
    }

    callers = await library_callers(build_library(files), {"a.jq", "b.jq", "d.jq"})

    assert callers == {"a.jq": [("b.jq", "base/0"), ("b.jq", "more/1")], "b.jq": [("d.jq", "b/0")]}


def test_a_spelled_file_is_the_typed_text_from_its_first_def_without_comments_and_spells_as_itself() -> None:
    typed = {"a.jq": "# noted\ndef a($x):\n  $x + 1; # more\ndef b: a(2);"}

    spelled = spelled_files(typed)

    assert spelled == {"a.jq": "def a($x):\n  $x + 1; \ndef b: a(2);"}
    assert spelled_files(spelled) == spelled
    assert [one.key for one in build_library(spelled).defs] == ["a/1", "b/0"]


_LISTED = """# The names over a limit.
def ok: 1;

def over($limit):
  .rows
  | map(select(.count > $limit))
  | map(.name)
  | sort_by(TAIL);
"""


async def test_a_fault_in_a_file_s_def_is_told_at_the_line_and_column_typed() -> None:
    library = build_library(spelled_files({"a.jq": _LISTED.replace("TAIL", "$order")}))

    (refusal,) = await library_refusals(library, {"a.jq"})

    assert refusal.reason == (
        ", def over/1 does not compile: jq: error: $order is not defined at jq library file 'a.jq', def over/1, "
        "line 5, column 13\njq: 1 compile error"
    )


async def test_a_use_of_a_def_whose_callee_is_gone_is_told_at_the_line_and_column_typed() -> None:
    library = build_library(spelled_files({"a.jq": _LISTED.replace("TAIL", "base")}))

    with pinned(library), pytest.raises(JqCompileError) as raised:
        await compile_check("over(1)")

    assert str(raised.value) == (
        "jq: error: base/0 is not defined at jq library file 'a.jq', def over/1, line 5, column 13\njq: 1 compile error"
    )


def test_the_refusal_of_a_file_crosses_the_worker_whole() -> None:
    crossed = pickle.loads(pickle.dumps(JqLibraryFileError("b.jq", ": gone/0 is not defined")))  # noqa: S301 - the refusal pickled on this line
    assert (crossed.file, crossed.reason) == ("b.jq", ": gone/0 is not defined")
    assert str(crossed) == "jq library file 'b.jq': gone/0 is not defined"


def test_a_text_that_is_no_run_of_defs_is_not_spelled_and_is_named() -> None:
    with pytest.raises(JqLibraryError, match=r"^jq library file 'b\.jq' is not a run of top-level defs: "):
        spelled_files({"a.jq": "def a: 1;", "b.jq": ".x"})
