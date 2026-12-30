"""Whom each door of the states service answers, over the in-memory store with access control on.

A state's act is asked of whoever acts, its templates' use of the state's owner. A platform read asks nobody.
"""

from __future__ import annotations

import traceback
from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.ownership import HeldNameGoneError, RecordDisabledError, RecordOutOfReachError
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.states.attachments import StateAttachmentRow
from tai42_contract.states.errors import AttachConflictError, TemplateInUseError, TemplateValidationError
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import AttachBody, StateBatchWrite, TemplateJqCall, WriteOrigin
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.service import gate as gate_module

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import every_role_reads_every_feature
from .fake_service_store import _STATE, FakeStatesStore, _subject, _template_doc

_ORIGIN = WriteOrigin(consumer="c")
_S = _STATE.name
_OPS = [{"op": "set", "path": ["n"], "value": 2}]
_PROGRAMS = {
    "size": {"purpose": "input", "jq": {"content": ". | length"}},
    "mark": {"purpose": "update", "jq": {"content": '[{"op": "set", "path": ["y"], "value": 7}]'}, "writes": [["y"]]},
}

type Door = Callable[[StatesService], Awaitable[Any]]

_READS: dict[str, Door] = {
    "get": lambda svc: svc.get_declaration(_S),
    "stats": lambda svc: svc.stats(_S),
    "migrations": lambda svc: svc.list_migrations(_S),
    "attachments": lambda svc: svc.served_attachments(_S),
    "consumers": lambda svc: svc.consumers(_S),
}
_EDITS: dict[str, Door] = {
    "declare": lambda svc: svc.put_declaration(_STATE),
    "delete": lambda svc: svc.delete_declaration(_S),
    "attach": lambda svc: svc.attach(_S, "t", AttachBody(path=["b"])),
    "check_attach": lambda svc: svc.check_attach(_S, "t", AttachBody(path=["b"])),
    "functions_of_attach": lambda svc: svc.functions_of_attach(_S, "t", AttachBody(path=["b"])),
    "update_declarations": lambda svc: svc.update_attachment_declarations(_S, "t", {}),
    "detach": lambda svc: svc.detach(_S, "t"),
}
# A use that touches no template.
_RECORD_READS: dict[str, Door] = {
    "list_subjects": lambda svc: svc.list_subjects(_S),
    "search": lambda svc: svc.search(_S, {"n": 1}),
    "writes": lambda svc: svc.writes(_S, _subject()),
    "read": lambda svc: svc.read(_S, _subject()),
    "resolve_subject": lambda svc: svc.resolve_subject(_S, "k"),
}
# A use of the state's templates too.
_RECORD_ACTS: dict[str, Door] = {
    "validate_record": lambda svc: svc.validate_record(_S, {"n": 1}),
    "check_records": lambda svc: svc.check_records(_S),
    "replace": lambda svc: svc.replace(_S, _subject(), {"n": 1}, origin=_ORIGIN),
    "merge": lambda svc: svc.merge(_S, _subject(), {"n": 1}, origin=_ORIGIN),
    "apply": lambda svc: svc.apply(_S, _subject(), _OPS, op_id=None, origin=_ORIGIN),
    "erase": lambda svc: svc.erase(_S, _subject(), origin=_ORIGIN),
    "fold": lambda svc: svc.fold(_S, _subject(), _subject(key="t2"), "merge", origin=_ORIGIN),
    "eval": lambda svc: svc.eval_template_jq(_S, _subject(), "size", {}),
    "apply_program": lambda svc: svc.apply_template_jq(_S, _subject(), "mark", None, op_id=None, origin=_ORIGIN),
}


def _each(*doors: dict[str, Door]) -> pytest.MarkDecorator:
    named = {name: door for group in doors for name, door in group.items()}
    return pytest.mark.parametrize("door", named.values(), ids=named.keys())


@pytest.fixture(autouse=True)
def _one_principal_and_no_library(monkeypatch: pytest.MonkeyPatch, empty_jq_library: None) -> None:
    """Every principal is its own, live, its role reading every feature; no program calls a library function."""
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)


@pytest.fixture
def owned(svc: StatesService) -> Iterator[StatesService]:
    """The service, ``a`` acting at a door of the target ``agent/a``."""
    candidates = SubjectCandidates(target_kind="agent", target_name="a", by_kind={})
    door = StateContext(door=API_TOOLS_DOOR.name, candidates=candidates, thread=None)
    with bound_caller_identity("a"), state_context(door):
        yield svc


def _store(svc: StatesService) -> FakeStatesStore:
    return svc._store  # type: ignore[return-value]


def _shared(owner: str, *people: str, enabled: bool = True) -> dict[str, Any]:
    if not people:
        return {"owner": owner, "enabled": enabled}
    return {"owner": owner, "enabled": enabled, "visibility": "shared", "shared_with": list(people)}


def _set_state(svc: StatesService, name: str, owner: str, *people: str, enabled: bool = True) -> None:
    _store(svc).own_state(name, StateOwnership(**_shared(owner, *people, enabled=enabled)))


def _set_template(svc: StatesService, name: str, owner: str, *people: str, enabled: bool = True) -> None:
    _store(svc).own_template(name, StateTemplateOwnership(**_shared(owner, *people, enabled=enabled)))


async def _attached(svc: StatesService) -> None:
    """``a``'s state with ``a``'s template ``t`` attached and one record."""
    await svc.put_declaration(_STATE)
    await svc.put_template(_template_doc("t", template_jq=_PROGRAMS), replace=False)
    await svc.attach(_S, "t", AttachBody(path=["sub"]))
    await svc.replace(_S, _subject(), {"n": 1}, origin=_ORIGIN)


# -- the state's own act --------------------------------------------------------------------------


@_each(_READS, _EDITS, _RECORD_READS, _RECORD_ACTS)
async def test_another_s_private_state_answers_as_one_that_does_not_exist(owned: StatesService, door: Door) -> None:
    await _attached(owned)
    _set_template(owned, "t", "a", "b")
    with bound_caller_identity("b"), pytest.raises(RecordOutOfReachError) as private:
        await door(owned)
    del _store(owned).declarations[_S]
    owned._catalog.drop_state(_S)
    with bound_caller_identity("b"):
        if door is _EDITS["declare"]:
            await door(owned)
            return
        with pytest.raises(RecordOutOfReachError) as absent:
            await door(owned)
    assert str(private.value) == str(absent.value) == f"state {_S} is not yours or does not exist"


@_each(_READS, _RECORD_READS, _RECORD_ACTS)
async def test_a_sharee_reads_and_uses_a_state_by_its_owner_s_private_template(
    owned: StatesService, door: Door
) -> None:
    await _attached(owned)
    _set_state(owned, _S, "a", "b")
    with bound_caller_identity("b"):
        await door(owned)


@_each(_EDITS)
async def test_a_sharee_edits_nothing(owned: StatesService, door: Door) -> None:
    await _attached(owned)
    _set_state(owned, _S, "a", "b")
    before = (dict(_store(owned).declarations), dict(_store(owned).attachments))
    with bound_caller_identity("b"), pytest.raises(RecordOutOfReachError, match=f"^state {_S} "):
        await door(owned)
    assert (_store(owned).declarations, _store(owned).attachments) == before


@_each(_RECORD_READS, _RECORD_ACTS)
async def test_a_disabled_state_is_used_by_nobody(owned: StatesService, door: Door) -> None:
    await _attached(owned)
    _set_state(owned, _S, "a", enabled=False)
    with pytest.raises(RecordDisabledError, match=f"state {_S} is disabled"):
        await door(owned)


@_each(_READS)
async def test_its_owner_reads_a_disabled_state(owned: StatesService, door: Door) -> None:
    await _attached(owned)
    _set_state(owned, _S, "a", enabled=False)
    await door(owned)


# -- the state's templates, its owner's use -------------------------------------------------------


@_each(_RECORD_ACTS)
async def test_a_record_act_is_refused_while_the_state_s_owner_may_not_use_its_template(
    owned: StatesService, door: Door
) -> None:
    await _attached(owned)
    _set_template(owned, "t", "c")
    _set_state(owned, _S, "a", "c")
    # ``c`` owns the template and may use the state: the state's owner is who is asked.
    for caller in ("a", "c"):
        with bound_caller_identity(caller), pytest.raises(RecordOutOfReachError, match=r"^state template t "):
            await door(owned)


@_each(_RECORD_ACTS)
async def test_a_record_act_is_refused_while_its_template_is_disabled(owned: StatesService, door: Door) -> None:
    await _attached(owned)
    _set_template(owned, "t", "a", enabled=False)
    with pytest.raises(RecordDisabledError, match="state template t is disabled"):
        await door(owned)


@_each(_RECORD_ACTS)
async def test_a_record_act_under_a_template_that_is_gone_says_so(owned: StatesService, door: Door) -> None:
    await _attached(owned)
    del _store(owned).templates["t"]
    _store(owned)._bump(_S)
    with pytest.raises(HeldNameGoneError, match=r"^state template t does not exist \(deleted\)$"):
        await door(owned)


@_each(_READS, _RECORD_READS)
async def test_a_read_asks_nothing_of_a_state_s_templates(owned: StatesService, door: Door) -> None:
    await _attached(owned)
    _set_template(owned, "t", "c")
    await door(owned)
    del _store(owned).templates["t"]
    _store(owned)._bump(_S)
    await door(owned)


async def test_an_attachment_whose_template_is_out_of_reach_or_gone_is_detached(owned: StatesService) -> None:
    await _attached(owned)
    await owned.erase(_S, _subject(), origin=_ORIGIN)
    _set_template(owned, "t", "c")
    await owned.detach(_S, "t")
    _set_template(owned, "t", "a")
    await owned.attach(_S, "t", AttachBody(path=["sub"]))
    del _store(owned).templates["t"]
    _store(owned)._bump(_S)
    await owned.detach(_S, "t")
    assert _store(owned).attachments == {}


@_each({name: _EDITS[name] for name in ("attach", "check_attach", "functions_of_attach")})
async def test_an_attach_asks_the_template_s_use_of_who_attaches(owned: StatesService, door: Door) -> None:
    await owned.put_declaration(_STATE)
    with bound_caller_identity("c"):
        await owned.put_template(_template_doc("t"), replace=False)
    with pytest.raises(RecordOutOfReachError, match=r"^state template t "):
        await door(owned)
    _set_template(owned, "t", "c", "a")
    await door(owned)


# -- templates ------------------------------------------------------------------------------------


async def test_a_template_is_read_by_its_sharee_and_written_by_its_owner_alone(owned: StatesService) -> None:
    await owned.put_template(_template_doc("t"), replace=False)
    with bound_caller_identity("b"):
        with pytest.raises(RecordOutOfReachError, match=r"^state template t is not yours or does not exist$"):
            await owned.get_template("t")
        await _refused_writes(owned)
        _set_template(owned, "t", "a", "b")
        assert (await owned.get_template("t")).name == "t"
        await _refused_writes(owned)
    async with owned.template_write_held("t"), owned.template_delete_held("t"):
        pass


async def _refused_writes(svc: StatesService) -> None:
    for held in (svc.template_write_held, svc.template_delete_held):
        with pytest.raises(RecordOutOfReachError, match=r"^state template t is not yours or does not exist$"):
            async with held("t"):
                pytest.fail("held for one who may not write it")


async def test_the_facet_refuses_another_s_template_write_before_it_begins(owned: StatesService) -> None:
    await owned.put_template(_template_doc("t"), replace=False)
    facet = StatesFacet(SimpleNamespace(_states_service=owned))  # type: ignore[arg-type]
    before = dict(_store(owned).templates)
    with bound_caller_identity("b"):
        with pytest.raises(RecordOutOfReachError):
            await facet.put_template(_template_doc("t", description="b's"), replace=True)
        with pytest.raises(RecordOutOfReachError):
            await facet.delete_template("t")
        assert await facet.list_templates() == []
    assert _store(owned).templates == before


async def test_the_lists_hold_what_the_caller_reaches(owned: StatesService) -> None:
    for owner in ("a", "b", "c"):
        with bound_caller_identity(owner):
            await owned.put_declaration(_STATE.model_copy(update={"name": f"s-{owner}"}))
            await owned.put_template(_template_doc(f"t-{owner}"), replace=False)
    _set_state(owned, "s-b", "b", "a")
    _set_template(owned, "t-b", "b", "a")

    assert [one.name for one in await owned.declarations_in_reach()] == ["s-a", "s-b"]
    assert [one.name for one in await owned.templates_in_reach()] == ["t-a", "t-b"]
    assert [one["name"] for one in await owned.list_templates_catalog()] == ["t-a", "t-b"]
    # The platform's own reads list every one.
    assert len(await owned.list_declarations()) == len(await owned.list_templates()) == 3


async def _attached_by(svc: StatesService, *owners: str) -> None:
    """``a``'s template ``t`` shared with everyone, attached at ``sub`` on a state of each of ``owners``."""
    await svc.put_template(_template_doc("t"), replace=False)
    _set_template(svc, "t", "a", *sorted({"b", "c", *owners} - {"a"}))
    for owner in owners:
        with bound_caller_identity(owner):
            await svc.put_declaration(_STATE.model_copy(update={"name": f"s-{owner}"}))
            await svc.attach(f"s-{owner}", "t", AttachBody(path=["sub"]))
            await svc.replace(f"s-{owner}", _subject(), {"sub": {"y": 1}}, origin=_ORIGIN)


_NARROWED = {"type": "object", "properties": {"y": {"type": "string"}}}


async def test_a_replace_the_states_of_others_refuse_names_how_many(owned: StatesService) -> None:
    await _attached_by(owned, "b", "c")
    with pytest.raises(TemplateInUseError) as refused:
        await owned.put_template(_template_doc("t", schema=_NARROWED), replace=True)
    assert str(refused.value) == "state template t cannot be replaced: 2 state(s) of others refuse it"
    assert _store(owned).templates["t"]["body"]["schema"] != _NARROWED


async def test_a_replace_the_caller_s_own_state_refuses_names_it(owned: StatesService) -> None:
    await _attached_by(owned, "a", "b")
    with pytest.raises(Exception, match="s-a") as refused:
        await owned.put_template(_template_doc("t", schema=_NARROWED), replace=True)
    assert "s-b" not in str(refused.value)


_SIZE = {"size": _PROGRAMS["size"]}


def _carries_no_cause(refusal: BaseException, *names: str) -> None:
    """``refusal`` was raised from nothing, and its traceback as kept names none of ``names``."""
    assert refusal.__cause__ is None
    assert refusal.__suppress_context__
    kept = "".join(traceback.format_exception(refusal))
    assert [name for name in names if name in kept] == []


async def _same_function(svc: StatesService, first: str, second: str) -> None:
    """``a``'s template ``t``, with no program yet, on a state of ``first`` and one of ``second`` spelled alike."""
    await svc.put_template(_template_doc("t"), replace=False)
    _set_template(svc, "t", "a", "b", "c")
    for owner, state in ((first, "x-y"), (second, "x_y")):
        with bound_caller_identity(owner):
            await svc.put_declaration(_STATE.model_copy(update={"name": state}))
            await svc.attach(state, "t", AttachBody(path=["sub"]))


@pytest.mark.parametrize(("first", "second", "others"), [("b", "c", 2), ("b", "b", 2), ("a", "b", 1), ("b", "a", 1)])
async def test_a_replace_whose_program_two_states_make_one_function_of_counts_those_of_others(
    owned: StatesService, first: str, second: str, others: int
) -> None:
    await _same_function(owned, first, second)
    with pytest.raises(TemplateInUseError) as refused:
        await owned.put_template(_template_doc("t", template_jq=_SIZE), replace=True)
    assert str(refused.value) == f"state template t cannot be replaced: {others} state(s) of others refuse it"
    _carries_no_cause(refused.value, *(state for owner, state in ((first, "x-y"), (second, "x_y")) if owner != "a"))
    assert "template_jq" not in _store(owned).templates["t"]["body"]


async def test_a_replace_whose_program_two_of_the_caller_s_states_make_one_function_of_names_both(
    owned: StatesService,
) -> None:
    await _same_function(owned, "a", "a")
    with pytest.raises(TemplateValidationError, match=r"template 't' on state 'x-y' .*template 't' on state 'x_y'"):
        await owned.put_template(_template_doc("t", template_jq=_SIZE), replace=True)


async def test_a_replace_that_makes_a_function_another_s_template_makes_on_their_state_counts_that_state(
    owned: StatesService,
) -> None:
    await _attached_by(owned)
    await owned.put_declaration(_STATE.model_copy(update={"name": "k"}))
    await owned.attach("k", "t", AttachBody(path=["sub"]))
    with bound_caller_identity("b"):
        await owned.put_declaration(_STATE.model_copy(update={"name": "k__t"}))
        await owned.put_template(_template_doc("x", template_jq=_SIZE), replace=False)
        await owned.attach("k__t", "x", AttachBody(path=["sub"]))
    with pytest.raises(TemplateInUseError) as refused:
        await owned.put_template(_template_doc("t", template_jq={"x__size": _PROGRAMS["size"]}), replace=True)
    assert str(refused.value) == "state template t cannot be replaced: 1 state(s) of others refuse it"
    _carries_no_cause(refused.value, "k__t")


@pytest.mark.parametrize(
    ("owners", "text"),
    [
        (("a",), "on your state(s) s-a — detach yours"),
        (("b", "c"), "on 2 state(s) of others — their owners detach theirs"),
        (("a", "b"), "on your state(s) s-a and on 1 state(s) of others — detach yours; their owners detach theirs"),
    ],
    ids=["own", "others", "both"],
)
async def test_a_delete_of_an_attached_template_names_the_caller_s_states_and_counts_the_rest(
    owned: StatesService, owners: tuple[str, ...], text: str
) -> None:
    await _attached_by(owned, *owners)
    with pytest.raises(TemplateInUseError) as refused:
        await owned.delete_template("t")
    assert str(refused.value) == f"state template t is attached {text}"


_DETACH_FIRST = (
    "is attached on your state(s) s-a and on 2 state(s) of others — detach yours; their owners detach theirs"
)
_NOT_YOURS = "is not yours or does not exist"


@pytest.mark.parametrize(
    ("reader", "own", "others", "attached", "free"),
    [("a", 1, 2, _DETACH_FIRST, None), ("b", 2, 1, _NOT_YOURS, _NOT_YOURS), ("c", 0, 3, _NOT_YOURS, _NOT_YOURS)],
    ids=["its-owner", "a-sharee-with-states", "a-sharee-with-none"],
)
async def test_the_catalog_counts_the_reader_s_states_and_those_of_others_and_says_what_their_delete_answers(
    owned: StatesService, reader: str, own: int, others: int, attached: str, free: str | None
) -> None:
    await _attached_by(owned, "a", "b")
    await owned.put_template(_template_doc("free"), replace=False)
    _set_template(owned, "free", "a", "b", "c")
    with bound_caller_identity("b"):
        await owned.put_declaration(_STATE.model_copy(update={"name": "s-b2"}))
        await owned.attach("s-b2", "t", AttachBody(path=["sub"]))
    with bound_caller_identity(reader):
        catalog = {row["name"]: row for row in await owned.list_templates_catalog()}
        answers = {name: await _delete_answer(owned, name) for name in ("t", "free")}
    columns = {name: (row["attached_to_own"], row["attached_to_others"]) for name, row in catalog.items()}
    assert columns == {"t": (own, others), "free": (0, 0)}
    assert answers == {
        "t": f"state template t {attached}",
        "free": None if free is None else f"state template free {free}",
    }
    assert {name: row["delete_refusal"] for name, row in catalog.items()} == answers


async def _delete_answer(svc: StatesService, name: str) -> str | None:
    """What the delete of the template ``name``, held as its door holds it, refuses the caller with, else ``None``."""
    try:
        async with svc.template_delete_held(name):
            await svc.delete_template(name)
    except (RecordOutOfReachError, TemplateInUseError) as refused:
        return str(refused)
    return None


@pytest.mark.parametrize("own", [False, True], ids=["another-s", "the-caller-s"])
@_each({name: _EDITS[name] for name in ("attach", "check_attach", "functions_of_attach")})
async def test_an_attach_that_makes_the_function_of_another_state_counts_the_states_of_others(
    owned: StatesService, door: Door, own: bool
) -> None:
    await owned.put_template(_template_doc("t", template_jq=_SIZE), replace=False)
    _set_template(owned, "t", "a", "b")
    with bound_caller_identity("a" if own else "b"):
        await owned.put_declaration(_STATE.model_copy(update={"name": "x_y"}))
        await owned.attach("x_y", "t", AttachBody(path=["sub"]))
    await owned.put_declaration(_STATE.model_copy(update={"name": "x-y"}))
    asked = {
        "attach": owned.attach,
        "check_attach": owned.check_attach,
        "functions_of_attach": owned.functions_of_attach,
    }
    act = next(asked[name] for name in asked if _EDITS[name] is door)
    with pytest.raises(AttachConflictError) as refused:
        await act("x-y", "t", AttachBody(path=["sub"]))
    if own:
        twice = "is defined twice: in template 't' on state 'x_y' and in template 't' on state 'x-y'"
        assert str(refused.value).endswith(twice)
        _carries_no_cause(refused.value)
    else:
        text = "state template t cannot be attached on state x-y: 1 state(s) of others refuse it"
        assert str(refused.value) == text
        _carries_no_cause(refused.value, "x_y")
    assert ("x-y", "t") not in _store(owned).attachments


# -- a template re-made under the name of one that is gone -----------------------------------------


async def _remade(svc: StatesService, schema: dict[str, Any], migration: StateMigration | None = None) -> Any:
    """``b``'s state ``s-b`` attached to ``a``'s template ``t``, which goes; then ``c`` creates ``t`` as ``schema``."""
    await _attached_by(svc, "b")
    await _store(svc).remove_templates(["t"])
    with bound_caller_identity("c"):
        return await svc.put_template(_template_doc("t", schema=schema), replace=False, migration=migration)


_WIDER = {"type": "object", "properties": {"y": {"type": "integer"}, "z": {"type": "string"}}}
_TO_SIX = StateMigration(program=".y = 6")


def _of_b(svc: StatesService) -> tuple[Any, ...]:
    store = _store(svc)
    return store.declarations["s-b"]["effective_schema"], dict(store.records), dict(store.migrations)


@pytest.mark.parametrize(
    ("schema", "migration"),
    [(_WIDER, None), (_WIDER, _TO_SIX), (_NARROWED, None)],
    ids=["wider", "migrated", "narrower"],
)
async def test_a_template_created_under_the_name_of_a_gone_one_reaches_no_attachment_made_to_that_one(
    owned: StatesService, schema: dict[str, Any], migration: StateMigration | None
) -> None:
    await _attached_by(owned, "b")
    held = _of_b(owned)
    await _store(owned).remove_templates(["t"])
    stamped = _store(owned).declarations["s-b"]["version"]
    with bound_caller_identity("c"):
        saved = await owned.put_template(_template_doc("t", schema=schema), replace=False, migration=migration)
    assert saved.migrated == (None if migration is None else 0)
    assert _of_b(owned) == held
    assert _store(owned).declarations["s-b"]["version"] > stamped


async def test_a_replace_reaches_the_attachments_made_to_its_own_record_alone(owned: StatesService) -> None:
    await _remade(owned, _WIDER)
    with bound_caller_identity("c"):
        await owned.put_declaration(_STATE.model_copy(update={"name": "s-c"}))
        await owned.attach("s-c", "t", AttachBody(path=["sub"]))
        await owned.replace("s-c", _subject(), {"sub": {"y": 1}}, origin=_ORIGIN)
        held, stamped = _of_b(owned), _store(owned).declarations["s-b"]["version"]
        saved = await owned.put_template(_template_doc("t", schema=_WIDER), replace=True, migration=_TO_SIX)
        (listed,) = await owned.list_templates_catalog()
    assert saved.migrated == 1
    assert _of_b(owned)[0] == held[0]
    assert {key[0]: data for key, data in _store(owned).records.items()} == {
        "s-b": {"sub": {"y": 1}},
        "s-c": {"sub": {"y": 6}},
    }
    assert "s-b" not in _store(owned).migrations
    assert _store(owned).declarations["s-b"]["version"] > stamped
    assert (listed["attached_to_own"], listed["attached_to_others"]) == (1, 0)


async def test_a_replace_keeps_the_record_its_attachments_were_made_to(owned: StatesService) -> None:
    await _attached_by(owned, "a")
    made_to = _store(owned).templates["t"]["id"]
    await owned.put_template(_template_doc("t", schema=_WIDER), replace=True)
    _set_template(owned, "t", "b")
    assert _store(owned).templates["t"]["id"] == made_to == _store(owned).attachments["s-a", "t"]["template_id"]


async def test_an_attachment_made_to_a_gone_template_does_not_hold_the_one_re_made(owned: StatesService) -> None:
    await _remade(owned, _WIDER)
    with bound_caller_identity("b"):
        (row,) = await owned.served_attachments("s-b")
    assert row["attached"]["owner"] == "c"
    with bound_caller_identity("c"):
        await owned.delete_template("t")
    with bound_caller_identity("b"):
        (row,) = await owned.served_attachments("s-b")
        assert row["attached"] is None
        with pytest.raises(HeldNameGoneError, match=r"^state template t does not exist \(deleted\)$"):
            await owned.merge("s-b", _subject(), {"n": 1}, origin=_ORIGIN)


async def test_a_state_reads_the_template_re_made_under_the_name_it_holds_as_its_owner_may(
    owned: StatesService,
) -> None:
    await _remade(owned, _WIDER)
    with bound_caller_identity("b"):
        with pytest.raises(RecordOutOfReachError, match=r"^state template t is not yours or does not exist$"):
            await owned.merge("s-b", _subject(), {"n": 1}, origin=_ORIGIN)
        _set_template(owned, "t", "c", "b")
        await owned.merge("s-b", _subject(), {"n": 1}, origin=_ORIGIN)
        with pytest.raises(AttachConflictError, match="already attached on state 's-b'"):
            await owned.attach("s-b", "t", AttachBody(path=["sub"]))
        await owned.erase("s-b", _subject(), origin=_ORIGIN)
        await owned.detach("s-b", "t")
        await owned.attach("s-b", "t", AttachBody(path=["sub"]))
    assert _store(owned).attachments["s-b", "t"]["template_id"] == _store(owned).templates["t"]["id"]


async def test_a_template_re_made_with_a_program_two_states_make_one_function_of_counts_them(
    owned: StatesService,
) -> None:
    await _same_function(owned, "a", "b")
    await _store(owned).remove_templates(["t"])
    with bound_caller_identity("c"), pytest.raises(TemplateInUseError, match=r" 2 state\(s\) of others refuse it$"):
        await owned.put_template(_template_doc("t", template_jq=_SIZE), replace=False)
    assert "t" not in _store(owned).templates


# -- a name held by a principal's record ----------------------------------------------------------


async def test_a_read_for_a_principal_asks_that_principal(owned: StatesService) -> None:
    await _attached(owned)
    with bound_caller_identity("b"):
        record = await owned.read(_S, _subject(), principal="a")
        assert record is not None
        assert record.data == {"n": 1}
        assert (await owned.resolve_subject(_S, "k", principal="a")).key == "k"
    with pytest.raises(RecordOutOfReachError):
        await owned.read(_S, _subject(), principal="b")
    with pytest.raises(HeldNameGoneError, match=r"^state ghost does not exist \(deleted\)$"):
        await owned.read("ghost", _subject(), principal="a")


async def test_a_batch_asks_each_of_its_principals_once(owned: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
    await _attached(owned)
    asked: list[str | None] = []
    ask = gate_module.ask_state

    async def counting(name: str, ownership: StateOwnership, act: Any, *, principal: str | None = None) -> None:
        asked.append(principal)
        await ask(name, ownership, act, principal=principal)

    monkeypatch.setattr(gate_module, "ask_state", counting)
    _set_state(owned, _S, "a", "b")
    calls = [TemplateJqCall(name="size", args={}, principal=who) for who in ("a", "b", "a", "b")]
    assert len(await owned.eval_template_jq_batch(_S, _subject(), calls)) == 4
    assert asked == ["a", "b"]
    with pytest.raises(RecordOutOfReachError):
        await owned.eval_template_jq_batch(
            _S, _subject(), [*calls, TemplateJqCall(name="size", args={}, principal="c")]
        )


async def test_a_set_of_writes_asks_each_state_and_principal_once(
    owned: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _attached(owned)
    _set_state(owned, _S, "a", "b")
    asked: list[str | None] = []
    ask = gate_module.ask_state

    async def counting(name: str, ownership: StateOwnership, act: Any, *, principal: str | None = None) -> None:
        asked.append(principal)
        await ask(name, ownership, act, principal=principal)

    monkeypatch.setattr(gate_module, "ask_state", counting)

    def write(principal: str | None, key: str) -> StateBatchWrite:
        return StateBatchWrite(state=_S, subject=_subject(key=key), ops=_OPS, origin=_ORIGIN, principal=principal)

    await owned.apply_batch([write("a", "1"), write("b", "2"), write("a", "3")])
    assert asked == ["a", "b"]
    held = [key[4] for key in _store(owned).records]
    with pytest.raises(RecordOutOfReachError):
        await owned.apply_batch([write("a", "4"), write("c", "5")])
    assert [key[4] for key in _store(owned).records] == held


# -- the platform's reads -------------------------------------------------------------------------


async def test_a_platform_read_asks_nobody(owned: StatesService) -> None:
    await _attached(owned)
    with bound_caller_identity("b"):
        (row,) = await owned.list_attachments(_S)
        attached = StateAttachmentRow.model_validate(row).attached
        assert attached is not None
        assert (attached.owner, attached.enabled) == ("a", True)
        assert [one.template.name for one in await owned.rendered_attachments(_S)] == ["t"]
        assert await owned.get_rendered_template("t") is not None
        assert (await owned.resolve_template_jq(_S, "size", purpose="input")).path == ["sub"]


async def test_an_attachment_row_carries_no_program_text(owned: StatesService) -> None:
    await _attached(owned)
    (row,) = await owned.served_attachments(_S)
    assert [one["name"] for one in row["attached"]["programs"]] == ["size", "mark"]
    assert "length" not in str(row)
