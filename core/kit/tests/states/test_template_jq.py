"""The ``template_jq`` program semantics: selection, the call checks, the subtree, the evaluation and the op shaping."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import pytest
from tai42_contract.states import StateTemplateJq
from tai42_contract.states.errors import StateNotFoundError, ValueValidationError

from tai42_kit.compute import ComputeWorkerLostError
from tai42_kit.states import template_jq as template_jq_mod
from tai42_kit.states.apply import partition_guarded
from tai42_kit.states.template_jq import (
    BoundProgram,
    TemplateJqCompileError,
    compile_template_jq,
    derive_update_ops,
    evaluate_input_program,
    input_order,
    select_template_jq,
    sibling_prelude,
)
from tai42_kit.utils.data.jq_errors import JqLibraryError, JqProgramError
from tai42_kit.utils.data.jq_library import JqLibrary, bind_library_provider, build_library, compose_prelude, pinned

_STATE = "status"


def _program(purpose: str, jq: str = ".", params: list[str] | None = None) -> StateTemplateJq:
    return StateTemplateJq.model_validate({"purpose": purpose, "jq": {"content": jq}, "params": params or []})


def _bound(
    body: str, *, params: list[str] | None = None, prelude: str = "", path: list[str] | None = None
) -> BoundProgram:
    return BoundProgram(
        template="probe",
        name="peek",
        params=params or [],
        body=body,
        prelude=prelude,
        path=["probe"] if path is None else path,
        parameters={"limit": 3},
        declarations={"allowed": ["a"]},
    )


def _prelude(inputs: Mapping[str, str]) -> str:
    return sibling_prelude(inputs, input_order(inputs))


class _Record:
    """The subject's record document, counting each read."""

    def __init__(self, data: Mapping[str, Any] | None) -> None:
        self.data = data
        self.reads = 0

    async def __call__(self) -> Mapping[str, Any] | None:
        self.reads += 1
        return self.data


_CANDIDATES = [
    ("alpha", {"count": _program("input"), "add": _program("update")}),
    ("beta", {"count": _program("input"), "peek": _program("input")}),
]


# --------------------------------------------------------------------------- #
# selection                                                                    #
# --------------------------------------------------------------------------- #
def test_a_qualified_name_on_a_template_not_among_the_candidates_is_not_found() -> None:
    with pytest.raises(StateNotFoundError) as excinfo:
        select_template_jq(_STATE, "gamma.count", "input", _CANDIDATES)
    assert str(excinfo.value) == "template 'gamma' is not attached on state 'status'"


def test_a_qualified_name_the_template_does_not_declare_is_not_found() -> None:
    with pytest.raises(StateNotFoundError) as excinfo:
        select_template_jq(_STATE, "alpha.peek", "input", _CANDIDATES)
    assert str(excinfo.value) == "template 'alpha' attached on state 'status' declares no template_jq 'peek'"
    assert select_template_jq(_STATE, "beta.count", "input", _CANDIDATES) == (1, "count")


def test_an_unqualified_name_no_candidate_declares_is_not_found() -> None:
    with pytest.raises(StateNotFoundError) as excinfo:
        select_template_jq(_STATE, "total", "input", _CANDIDATES)
    assert str(excinfo.value) == "no template_jq 'total' on any template attached on state 'status'"
    assert select_template_jq(_STATE, "peek", "input", _CANDIDATES) == (1, "peek")


def test_an_unqualified_name_two_candidates_declare_must_be_qualified() -> None:
    with pytest.raises(ValueValidationError) as excinfo:
        select_template_jq(_STATE, "count", "input", list(reversed(_CANDIDATES)))
    assert str(excinfo.value) == (
        "template_jq 'count' is declared by more than one template attached on state 'status' "
        "(alpha, beta); qualify it as <template>.count"
    )


def test_a_program_of_the_other_purpose_is_refused() -> None:
    with pytest.raises(ValueValidationError) as excinfo:
        select_template_jq(_STATE, "alpha.add", "input", _CANDIDATES)
    assert str(excinfo.value) == "template_jq 'add' on template 'alpha' has purpose 'update', needs 'input'"
    with pytest.raises(ValueValidationError) as excinfo:
        select_template_jq(_STATE, "peek", "update", _CANDIDATES)
    assert str(excinfo.value) == "template_jq 'peek' on template 'beta' has purpose 'input', needs 'update'"


# --------------------------------------------------------------------------- #
# input programs                                                               #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({}, "template_jq 'peek' on template 'probe' takes params ['x'], missing ['x']"),
        ({"x": 1, "y": 2}, "template_jq 'peek' on template 'probe' takes params ['x'], got unknown ['y']"),
        ({"y": 1}, "template_jq 'peek' on template 'probe' takes params ['x'], missing ['x'], got unknown ['y']"),
    ],
)
async def test_an_input_program_called_with_a_missing_or_undeclared_param_is_refused_before_the_record_is_read(
    args: dict[str, Any], message: str
) -> None:
    record = _Record({"probe": {"n": 1}})
    with pytest.raises(ValueValidationError) as excinfo:
        await evaluate_input_program(_bound("$params", params=["x"]), args, record)
    assert str(excinfo.value) == message
    assert record.reads == 0


async def test_an_input_program_runs_over_the_attachment_subtree_with_the_member_variables_and_the_sibling_prelude():
    record = _Record({"probe": {"n": 1}, "other": {"n": 9}})
    program = _bound(
        "{dot: ., parameters: $parameters, declarations: $declarations, params: $params, sibling: tjq_twice({n: .n})}",
        params=["x"],
        prelude=_prelude({"twice": "$params.n * 2"}),
    )
    value = await evaluate_input_program(program, {"x": None}, record)
    assert value == {
        "dot": {"n": 1},
        "parameters": {"limit": 3},
        "declarations": {"allowed": ["a"]},
        "params": {"x": None},
        "sibling": 2,
    }
    assert record.reads == 1


@pytest.mark.parametrize(
    ("data", "path"),
    [
        (None, ["probe"]),
        (None, []),
        ({}, ["probe"]),
        ({"probe": 5}, ["probe"]),
        ({"probe": [1]}, ["probe"]),
        ({"probe": 5}, ["probe", "deeper"]),
    ],
)
async def test_a_missing_record_or_a_non_object_node_reads_as_an_empty_object(
    data: Mapping[str, Any] | None, path: list[str]
) -> None:
    assert await evaluate_input_program(_bound(".", path=path), {}, _Record(data)) == {}


async def test_a_sibling_call_resolves_within_the_programs_own_template_only() -> None:
    prelude = _prelude({"a": "1"})
    assert await evaluate_input_program(_bound("tjq_a({}) + 1", prelude=prelude), {}, _Record(None)) == 2
    for body in ("tjq_probe__a({})", "$states", "$attachments", "tjq_b({})"):
        with pytest.raises(ValueValidationError) as excinfo:
            await evaluate_input_program(_bound(body, prelude=prelude), {}, _Record(None))
        assert str(excinfo.value).startswith("template_jq 'peek' on template 'probe' failed to evaluate: ")
        assert "is not defined" in str(excinfo.value)


async def test_a_program_that_fails_to_evaluate_is_the_authors_refusal_naming_the_program() -> None:
    with pytest.raises(ValueValidationError) as excinfo:
        await evaluate_input_program(_bound('error("kaboom")'), {}, _Record(None))
    assert str(excinfo.value).startswith("template_jq 'peek' on template 'probe' failed to evaluate: ")
    assert "kaboom" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, JqProgramError)
    with pytest.raises(ValueValidationError, match=r"^template_jq 'peek' on template 'probe' failed to evaluate: "):
        await evaluate_input_program(_bound("this is (not valid"), {}, _Record(None))


async def test_a_program_that_emits_nothing_is_the_authors_refusal() -> None:
    with pytest.raises(ValueValidationError) as excinfo:
        await evaluate_input_program(_bound("empty"), {}, _Record(None))
    assert str(excinfo.value) == (
        "template_jq 'peek' on template 'probe' failed to evaluate: "
        "jq expression produced no output (empty pipeline): 'empty'"
    )


async def test_a_pool_fault_is_not_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _worker_lost(*_args: object, **_kwargs: object) -> object:
        raise ComputeWorkerLostError("the compute worker ended before it returned a result")

    monkeypatch.setattr(template_jq_mod, "run_jq_first", _worker_lost)
    with pytest.raises(ComputeWorkerLostError):
        await evaluate_input_program(_bound("."), {}, _Record(None))
    with pytest.raises(ComputeWorkerLostError):
        await derive_update_ops(_bound("[]"), None, _Record(None))


class _HandedRun:
    """The real jq run, keeping what each run is handed."""

    def __init__(self) -> None:
        self.handed: list[tuple[Any, dict[str, Any]]] = []

    async def __call__(self, program: str, data: Any, **kwargs: Any) -> Any:
        self.handed.append((data, dict(kwargs["variables"])))
        return await _REAL_RUN_JQ_FIRST(program, data, **kwargs)


_REAL_RUN_JQ_FIRST = template_jq_mod.run_jq_first


@pytest.fixture
def handed_run(monkeypatch: pytest.MonkeyPatch) -> _HandedRun:
    run = _HandedRun()
    monkeypatch.setattr(template_jq_mod, "run_jq_first", run)
    return run


async def test_a_program_is_handed_only_the_top_level_keys_of_the_subtree_it_reads(handed_run: _HandedRun) -> None:
    record = _Record({"probe": {"a": {"deep": 1}, "b": "x" * 64, "c": [1, 2]}})
    program = replace(_bound(".a.deep + $parameters.limit"), parameters={"limit": 3, "other": 4})
    assert await evaluate_input_program(program, {}, record) == 4
    assert handed_run.handed == [
        ({"a": {"deep": 1}}, {"parameters": {"limit": 3}, "declarations": None, "params": None})
    ]


async def test_a_program_calling_a_sibling_is_handed_what_the_sibling_reads_too(handed_run: _HandedRun) -> None:
    record = _Record({"probe": {"n": 2, "c": 1, "unread": True}})
    prelude = _prelude({"twice": ".n * $params.by", "unused": ".unread"})
    program = _bound("tjq_twice({by: $params.f}) + .c", params=["f"], prelude=prelude)
    assert await evaluate_input_program(program, {"f": 3}, record) == 7
    assert handed_run.handed == [
        ({"n": 2, "c": 1}, {"parameters": None, "declarations": None, "params": {"f": 3}}),
    ]


async def test_an_update_program_is_handed_null_for_a_variable_it_never_names(handed_run: _HandedRun) -> None:
    record = _Record({"probe": {"n": 1}})
    ops = await derive_update_ops(_bound('[{op: "set", path: ["n"], value: $input.by}]'), {"by": 2, "x": 0}, record)
    assert ops == [{"op": "set", "path": ["probe", "n"], "value": 2}]
    assert handed_run.handed == [({}, {"parameters": None, "declarations": None, "input": {"by": 2}})]


async def test_a_program_the_analysis_cannot_read_is_handed_the_subtree_whole(handed_run: _HandedRun) -> None:
    record = _Record({"probe": {"a": 1, "b": 2}})
    program = _bound("label $out | .a + $parameters.limit")
    assert await evaluate_input_program(program, {}, record) == 4
    assert handed_run.handed == [
        ({"a": 1, "b": 2}, {"parameters": {"limit": 3}, "declarations": {"allowed": ["a"]}, "params": {}}),
    ]


async def test_a_program_too_costly_to_analyse_runs_over_the_subtree_whole_with_jqs_own_result(
    handed_run: _HandedRun,
) -> None:
    # A short body whose analysed alternatives double at each stage: past the analysis budget, read whole.
    body = " | ".join(f"(if .k{i} then .k{i} else . end)" for i in range(60))
    subtree = {"k0": {"k1": {"x": 1}}, "other": 2}
    record = _Record({"probe": subtree})
    expected = await _REAL_RUN_JQ_FIRST(body, subtree)
    assert expected == {"x": 1}
    assert await evaluate_input_program(_bound(body), {}, record) == expected
    assert handed_run.handed == [
        (subtree, {"parameters": {"limit": 3}, "declarations": {"allowed": ["a"]}, "params": {}}),
    ]


# --------------------------------------------------------------------------- #
# update programs                                                              #
# --------------------------------------------------------------------------- #
async def test_an_update_program_with_params_refuses_a_non_object_input_before_the_record_is_read() -> None:
    record = _Record({"probe": {"n": 1}})
    with pytest.raises(ValueValidationError) as excinfo:
        await derive_update_ops(replace(_bound("[]", params=["x"]), name="write"), 7, record)
    assert str(excinfo.value) == (
        "template_jq 'write' on template 'probe' declares params ['x'], so its input must be an object, got int"
    )
    assert record.reads == 0


@pytest.mark.parametrize(
    ("input_", "message"),
    [
        ({}, "template_jq 'write' on template 'probe' declares params ['x'], input missing ['x']"),
        ({"x": 1, "y": 2}, "template_jq 'write' on template 'probe' declares params ['x'], input has undeclared ['y']"),
        (
            {"y": 1},
            "template_jq 'write' on template 'probe' declares params ['x'], "
            "input missing ['x'], input has undeclared ['y']",
        ),
    ],
)
async def test_an_update_program_with_params_refuses_missing_or_undeclared_input_keys(
    input_: dict[str, Any], message: str
) -> None:
    record = _Record({"probe": {"n": 1}})
    with pytest.raises(ValueValidationError) as excinfo:
        await derive_update_ops(replace(_bound("[]", params=["x"]), name="write"), input_, record)
    assert str(excinfo.value) == message
    assert record.reads == 0


async def test_an_update_program_without_params_takes_any_input() -> None:
    body = '[{op: "set", path: ["n"], value: $input}]'
    for input_ in (7, "text", None, [1], {"any": "key"}):
        ops = await derive_update_ops(_bound(body), input_, _Record(None))
        assert ops == [{"op": "set", "path": ["probe", "n"], "value": input_}]


async def test_an_update_program_that_returns_no_list_is_refused() -> None:
    program = replace(_bound('{op: "set", path: ["n"], value: 1}'), name="write")
    with pytest.raises(ValueValidationError) as excinfo:
        await derive_update_ops(program, None, _Record(None))
    assert str(excinfo.value) == (
        "template_jq 'write' on template 'probe' is an update program, so its jq must return an op batch "
        "(a list of ops), got dict"
    )


@pytest.mark.parametrize(
    ("body", "shown"),
    [
        ('[{op: "set", path: "n", value: 1}]', "{'op': 'set', 'path': 'n', 'value': 1}"),
        ('[{op: "set", value: 1}]', "{'op': 'set', 'value': 1}"),
        ("[1]", "1"),
    ],
)
async def test_an_op_that_is_not_an_object_with_a_list_path_is_refused(body: str, shown: str) -> None:
    with pytest.raises(ValueValidationError) as excinfo:
        await derive_update_ops(_bound(body), None, _Record(None))
    assert str(excinfo.value) == f"a template op must be an object carrying a list path, got {shown}"


async def test_update_ops_are_rebased_under_the_attachment_path() -> None:
    body = (
        '[{op: "set", path: ["n"], value: (.n + $input.by)}, '
        '{op: "set", path: [], value: {limit: $parameters.limit, allowed: $declarations.allowed}, note: "kept"}]'
    )
    record = _Record({"outer": {"probe": {"n": 1}}})
    ops = await derive_update_ops(_bound(body, path=["outer", "probe"]), {"by": 2}, record)
    assert ops == [
        {"op": "set", "path": ["outer", "probe", "n"], "value": 3},
        {"op": "set", "path": ["outer", "probe"], "value": {"limit": 3, "allowed": ["a"]}, "note": "kept"},
    ]
    assert record.reads == 1


async def test_an_update_program_runs_with_its_templates_sibling_prelude_and_its_three_variables() -> None:
    prelude = _prelude({"seed": ".n + 10"})
    body = (
        '[{op: "set", path: ["n"], value: (tjq_seed({}) + $input.by)}, '
        '{op: "set", path: ["meta"], value: {limit: $parameters.limit, allowed: $declarations.allowed}}]'
    )
    record = _Record({"probe": {"n": 1}})
    ops = await derive_update_ops(_bound(body, prelude=prelude), {"by": 2}, record)
    assert ops == [
        {"op": "set", "path": ["probe", "n"], "value": 13},
        {"op": "set", "path": ["probe", "meta"], "value": {"limit": 3, "allowed": ["a"]}},
    ]


async def test_params_is_not_defined_in_an_update_program() -> None:
    program = replace(_bound('[{op: "set", path: ["n"], value: $params}]'), name="write")
    with pytest.raises(ValueValidationError) as excinfo:
        await derive_update_ops(program, {}, _Record(None))
    assert str(excinfo.value).startswith("template_jq 'write' on template 'probe' failed to evaluate: ")
    assert "$params is not defined" in str(excinfo.value)


async def test_an_update_program_that_fails_to_evaluate_is_the_authors_refusal_naming_the_program() -> None:
    program = replace(_bound('error("kaboom")'), name="write")
    with pytest.raises(ValueValidationError) as excinfo:
        await derive_update_ops(program, None, _Record(None))
    assert str(excinfo.value).startswith("template_jq 'write' on template 'probe' failed to evaluate: ")
    assert "kaboom" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, JqProgramError)


# --------------------------------------------------------------------------- #
# compile                                                                      #
# --------------------------------------------------------------------------- #


async def test_a_section_whose_programs_compile_over_their_sibling_prelude_passes() -> None:
    programs = {
        "base": _program("input", "$params.n + 1", params=["n"]),
        "twice": _program("input", "tjq_base($params) * 2", params=["n"]),
        "add": _program("update", '[{op: "set", path: ["n"], value: $input}]'),
    }

    await compile_template_jq(programs, {name: p.jq.content or "" for name, p in programs.items()})


async def test_a_program_that_does_not_compile_is_refused_naming_it() -> None:
    programs = {"base": _program("input", "."), "broken": _program("input", "tjq_missing({})")}

    with pytest.raises(TemplateJqCompileError) as raised:
        await compile_template_jq(programs, {name: p.jq.content or "" for name, p in programs.items()})

    assert raised.value.program == "broken"
    assert isinstance(raised.value.__cause__, JqProgramError)


async def test_each_program_compiles_with_its_purposes_variables() -> None:
    programs = {"add": _program("update", "$params")}

    with pytest.raises(TemplateJqCompileError) as raised:
        await compile_template_jq(programs, {"add": "$params"})

    assert raised.value.program == "add"


async def test_the_compile_reads_the_rendered_bodies_given() -> None:
    programs = {"peek": _program("input", ".")}

    with pytest.raises(TemplateJqCompileError):
        await compile_template_jq(programs, {"peek": "{"})


async def test_an_input_program_with_an_empty_body_is_refused_naming_it_with_jqs_own_message() -> None:
    programs = {"a": _program("input", "."), "b": _program("input", "")}

    with pytest.raises(TemplateJqCompileError) as raised:
        await compile_template_jq(programs, {"a": ".", "b": ""})

    assert raised.value.program == "b"
    assert str(raised.value) == 'jq: the expression is empty (try ".")'


@pytest.mark.parametrize("empty", ["", "   "])
def test_an_input_program_with_an_empty_body_declares_no_sibling_def(empty: str) -> None:
    assert _prelude({"a": ".", "b": empty}) == _prelude({"a": "."})


async def test_a_sibling_evaluates_beside_an_input_program_with_an_empty_body() -> None:
    program = _bound("tjq_a({}) + 1", prelude=_prelude({"a": ".n", "b": ""}))

    assert await evaluate_input_program(program, {}, _Record({"probe": {"n": 1}})) == 2


async def test_a_template_program_composes_only_the_siblings_it_calls() -> None:
    prelude = _prelude({"a": ".n", "b": "tjq_a($params) + 1", "c": "tjq_b($params)", "d": ".tjq_c"})

    composition = await compose_prelude("tjq_b({}), .tjq_c", prelude)

    assert [definition.key for definition in composition.own] == ["tjq_a/1", "tjq_b/1"]


async def test_an_input_program_ending_in_a_comment_leaves_its_siblings_defs_intact() -> None:
    programs = {"a": _program("input", ". # the whole subtree"), "b": _program("input", "tjq_a({})")}

    await compile_template_jq(programs, {"a": ". # the whole subtree", "b": "tjq_a({})"})


# A comment that ends in an odd run of backslashes, or in a backslash before a carriage return,
# carries on to the next line in jq; each body compiles alone.
_CONTINUED_COMMENT_BODIES = [". # ends \\", ". # ends \\\\\\", ". # ends \\\r", ". # one \\\n# two \\"]


@pytest.mark.parametrize("body", _CONTINUED_COMMENT_BODIES)
async def test_an_input_program_ending_in_a_continued_comment_compiles_with_its_siblings(body: str) -> None:
    programs = {"a": _program("input", body), "b": _program("input", "tjq_a({})")}

    await compile_template_jq(programs, {"a": body, "b": "tjq_a({})"})


@pytest.mark.parametrize("body", _CONTINUED_COMMENT_BODIES)
async def test_an_input_program_ending_in_a_continued_comment_leaves_the_next_sibling_def_intact(body: str) -> None:
    program = _bound("tjq_b({})", prelude=_prelude({"a": f".n {body[2:]}", "b": "tjq_a({}) + 1"}))

    assert await evaluate_input_program(program, {}, _Record({"probe": {"n": 1}})) == 2


@pytest.mark.parametrize("faulty", ["(", "# x"])
async def test_an_input_program_whose_body_does_not_compile_is_refused_naming_it_not_a_sibling(faulty: str) -> None:
    programs = {"a": _program("input", "."), "b": _program("input", faulty)}

    with pytest.raises(TemplateJqCompileError) as raised:
        await compile_template_jq(programs, {"a": ".", "b": faulty})

    assert raised.value.program == "b"
    assert "syntax error" in str(raised.value)


async def test_an_update_program_is_not_refused_for_a_faulty_input_sibling() -> None:
    programs = {"add": _program("update", "[]"), "b": _program("input", "(")}

    with pytest.raises(TemplateJqCompileError) as raised:
        await compile_template_jq(programs, {"add": "[]", "b": "("})

    assert raised.value.program == "b"


async def test_a_program_calling_a_library_def_runs_it_and_is_handed_what_the_def_reads(
    handed_run: _HandedRun,
) -> None:
    library = build_library({"lib/scale.jq": "def scaled($parameters): .n * $parameters.limit;"})
    record = _Record({"probe": {"n": 2, "unread": True}})
    with pinned(library):
        assert await evaluate_input_program(_bound("scaled($parameters) + 1"), {}, record) == 7
    assert handed_run.handed == [({"n": 2}, {"parameters": {"limit": 3}, "declarations": None, "params": None})]


async def test_a_library_that_fails_to_load_is_the_programs_refusal() -> None:
    class _Broken:
        async def current(self) -> JqLibrary:
            raise JqLibraryError("jq library file 'lib/x.jq' is not a run of top-level defs: refused")

        def note_reads(self, files: object) -> None:
            raise AssertionError(files)

    replaced = bind_library_provider(_Broken())
    try:
        with pytest.raises(ValueValidationError, match=r"failed to evaluate: jq library file 'lib/x.jq'"):
            await evaluate_input_program(_bound("."), {}, _Record({"probe": {}}))
    finally:
        bind_library_provider(replaced)


async def test_an_ops_guard_is_read_at_the_attachments_place() -> None:
    body = (
        '[{op: "set", path: ["owner"], value: $input, guard: {path: ["owner"], expected: null}}, '
        '{op: "remove", path: ["note"]}]'
    )
    record = {"probe": {"owner": "a"}}
    ops = await derive_update_ops(_bound(body), "b", _Record(record))
    assert ops == [
        {
            "op": "set",
            "path": ["probe", "owner"],
            "value": "b",
            "guard": {"path": ["probe", "owner"], "expected": None},
        },
        {"op": "remove", "path": ["probe", "note"]},
    ]
    applied, skipped = partition_guarded(record, ops)
    assert ([op["op"] for op in applied], [op["op"] for op in skipped]) == (["remove"], ["set"])
