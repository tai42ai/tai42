"""The stored attachments' jq library functions: when a write drops the held library, and one name's one owner."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from tai42_contract.jq_library import FunctionText
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states.errors import AttachConflictError, TemplateValidationError
from tai42_contract.states.models import AttachBody, StateDeclaration, StateTemplateDocument
from tai42_contract.template import TemplateEviction
from tai42_kit.utils.data.jq_library import NO_LIBRARY
from tai42_kit.utils.data.jq_library_provider import bound_view, pinned
from tai42_kit.utils.data.jq_library_testing import provider_bound
from tai42_kit.utils.data.jq_util import run_jq_first, undefined_calls

from tai42_skeleton.app.facets import StatesFacet
from tai42_skeleton.jq_library import evictions
from tai42_skeleton.jq_library.evictions import LIBRARY_EVICTION
from tai42_skeleton.jq_library.holder import StoredJqLibrary, build_held_library
from tai42_skeleton.jq_library.sources import LibrarySources
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.store.store import PostgresStatesStore

from .conftest import FakeStatesPg
from .fake_service_store import states_facet_over
from .owned_rows import TEMPLATE_OWNERSHIP

if TYPE_CHECKING:
    from tai42_skeleton.template.resource_manager import ResourceManager

_STATE = StateDeclaration(
    name="alerts", schema={"type": "object"}, subject_kinds=["thread"], default_subject_kind="thread"
)


def _template(name: str, *programs: str, **over: Any) -> StateTemplateDocument:
    return StateTemplateDocument.model_validate(
        {
            "name": name,
            "schema": {"type": "object", "properties": {"n": {"type": "integer"}}},
            "template_jq": {program: {"purpose": "input", "jq": {"content": ".n"}} for program in programs},
            **over,
        }
    )


async def test_a_committed_write_of_a_template_with_a_jq_file_evicts_the_library(states_pg: FakeStatesPg) -> None:
    store = PostgresStatesStore()
    written: dict[str, Any] = {"programs": {}, "ownership": TEMPLATE_OWNERSHIP}
    await store.upsert_template("plain", {"name": "plain"}, None, jq_source=None, **written)
    assert states_pg.library_evictions == 0
    await store.upsert_template("t", {"name": "t"}, None, jq_source="def t_one: 1;", **written)
    assert states_pg.library_evictions == 1


async def test_every_committed_attachment_write_evicts_the_library_once(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    await pg_svc.put_declaration(_STATE)
    await pg_svc.put_template(_template("t", "count"), replace=False)
    assert states_pg.library_evictions == 0
    await pg_svc.attach("alerts", "t", AttachBody(path=["a"]))
    assert states_pg.library_evictions == 1
    await pg_svc.put_template(_template("t", "total"), replace=True)
    assert states_pg.library_evictions == 2
    await pg_svc.detach("alerts", "t")
    assert states_pg.library_evictions == 3
    await pg_svc.attach("alerts", "t", AttachBody(path=["a"]))
    await pg_svc.delete_declaration("alerts")
    assert states_pg.library_evictions == 5


async def test_an_attachment_write_that_rolls_back_evicts_nothing(
    pg_svc: StatesService, states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    await pg_svc.put_declaration(_STATE)
    await pg_svc.put_template(_template("t", "count"), replace=False)

    upsert = pg_svc._store.upsert_attachment

    async def written_then_failing(*args: Any, **kwargs: Any) -> None:
        await upsert(*args, **kwargs)
        raise RuntimeError("the write failed")

    monkeypatch.setattr(pg_svc._store, "upsert_attachment", written_then_failing)
    with pytest.raises(RuntimeError, match="the write failed"):
        await pg_svc.attach("alerts", "t", AttachBody(path=["a"]))
    assert states_pg.attachments == {}
    assert states_pg.library_evictions == 0


async def test_an_attach_making_another_attachment_s_function_is_refused_naming_both(svc: StatesService) -> None:
    await svc.put_template(_template("t", "count"), replace=False)
    for state in ("a-b", "a_b"):
        await svc.put_declaration(_STATE.model_copy(update={"name": state}))
    await svc.attach("a-b", "t", AttachBody(path=["a"]))
    with pytest.raises(AttachConflictError, match=r"template 't' on state 'a-b' .*template 't' on state 'a_b'"):
        await svc.attach("a_b", "t", AttachBody(path=["a"]))
    assert await svc.list_attachments(state="a_b") == []


async def test_a_template_write_making_another_attachment_s_function_is_refused_naming_both(
    svc: StatesService,
) -> None:
    for state, template, program in (("a", "t", "count"), ("a__t", "x", "count")):
        await svc.put_declaration(_STATE.model_copy(update={"name": state}))
        await svc.put_template(_template(template, program), replace=False)
        await svc.attach(state, template, AttachBody(path=["a"]))
    with pytest.raises(TemplateValidationError, match=r"template 'x' on state 'a__t' .*template 't' on state 'a'"):
        await svc.put_template(_template("t", "x__count"), replace=True)
    stored = await svc.get_template("t")
    assert stored is not None
    assert set(stored.template_jq or {}) == {"count"}


def _facet(svc: StatesService) -> StatesFacet:
    return states_facet_over(svc)


async def _held(svc: StatesService) -> list[FunctionText]:
    """The functions of the library the stored attachments make."""
    library = await build_held_library({}, {}, await svc.attached_programs())
    return [FunctionText(one.name, one.arity, one.text, one.source, one.owner, one.values) for one in library.defs]


async def test_the_functions_of_an_attach_are_known_before_it_and_are_the_ones_it_makes(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("t", "count"), replace=False)
    body = AttachBody(path=["a", "b"])
    program = "tjq_alerts__t__count({})"
    with pinned(NO_LIBRARY):
        assert await undefined_calls([program]) == [{"tjq_alerts__t__count/1"}]
        functions = await _facet(svc).functions_of_attach("alerts", "t", body)
        assert await undefined_calls([program], functions) == [frozenset()]
        assert await undefined_calls([program]) == [{"tjq_alerts__t__count/1"}]
    assert await svc.list_attachments("alerts") == []

    await svc.attach("alerts", "t", body)

    assert functions == await _held(svc)
    assert '["alerts"]["a"]["b"]' in next(one.text for one in functions if one.name == "tjq_alerts__t__count")


async def test_the_functions_of_an_attach_carry_the_values_the_attach_stores(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    parameters = {name: {"schema": {"type": "integer"}, "default": 1} for name in ("limit", "step")}
    declarations = {"schema": {"type": "object", "properties": {"label": {"type": "string"}}}}
    template = _template("t", "count", parameters=parameters, declarations=declarations)
    await svc.put_template(template, replace=False)
    body = AttachBody(path=["a"], parameters={"limit": 8}, declarations={"label": "x"})
    functions = await svc.functions_of_attach("alerts", "t", body)
    await svc.attach("alerts", "t", body)
    assert functions == await _held(svc)
    program = next(one for one in functions if one.name == "tjq__alerts__t__program__count")
    assert program.values == {
        "tjq__alerts__t__declarations": {"label": "x"},
        "tjq__alerts__t__parameters": {"limit": 8, "step": 1},
    }
    assert not any('"label"' in one.text or '"limit"' in one.text for one in functions)


async def test_a_handle_reads_the_declarations_written_last(
    pg_svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def sources() -> LibrarySources:
        return LibrarySources({}, {}, await pg_svc.attached_programs())

    manager = cast("ResourceManager", SimpleNamespace(has_provider=False))
    holder = StoredJqLibrary(lambda: manager, sources)

    async def evict() -> None:
        holder.evicted(TemplateEviction(LIBRARY_EVICTION.path, LIBRARY_EVICTION.prefix))

    async def handled() -> object:
        async with bound_view("deployment"):
            return await run_jq_first("tjq_alerts__t__label({})", None, variables={"states": {}})

    monkeypatch.setattr(evictions, "evict_library", evict)
    await pg_svc.put_declaration(_STATE)
    declarations = {"schema": {"type": "object", "properties": {"label": {"type": "string"}}}}
    programs = {"label": {"purpose": "input", "jq": {"content": "$declarations.label"}}}
    await pg_svc.put_template(_template("t", declarations=declarations, template_jq=programs), replace=False)
    await pg_svc.attach("alerts", "t", AttachBody(path=["a"], declarations={"label": "x"}))
    with provider_bound(holder):
        assert await handled() == "x"
        await pg_svc.update_attachment_declarations("alerts", "t", {"label": "y"})
        assert await handled() == "y"


async def test_an_attach_of_a_template_with_no_input_program_makes_no_function(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("t"), replace=False)
    assert await svc.functions_of_attach("alerts", "t", AttachBody(path=["a"])) == []


async def test_the_functions_of_an_attach_are_refused_as_the_attach_is(svc: StatesService) -> None:
    await svc.put_template(_template("t", "count"), replace=False)
    await svc.put_template(_template("other", "count"), replace=False)
    for state in ("a-b", "a_b"):
        await svc.put_declaration(_STATE.model_copy(update={"name": state}))
    await svc.attach("a-b", "t", AttachBody(path=["a"]))
    for state, template, body, refusal in (
        ("absent", "t", AttachBody(path=["a"]), RecordOutOfReachError),
        ("a-b", "absent", AttachBody(path=["a"]), RecordOutOfReachError),
        ("a-b", "t", AttachBody(path=["c"]), AttachConflictError),
        ("a_b", "t", AttachBody(path=["a"]), AttachConflictError),
        ("a_b", "other", AttachBody(path=["a", ""]), AttachConflictError),
        ("a_b", "other", AttachBody(path=["a"], parameters={"unknown": 1}), TemplateValidationError),
    ):
        with pytest.raises(refusal) as asked:
            await svc.functions_of_attach(state, template, body)
        with pytest.raises(refusal) as attached:
            await svc.attach(state, template, body)
        assert str(asked.value) == str(attached.value)
