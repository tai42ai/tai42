"""The ownership acts of a state and of a state template: the versions each draws and the eviction after it."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tai42_contract.ownership import OwnerRewrite, RecordOutOfReachError
from tai42_contract.states.models import StateDeclaration, StateTemplateDocument
from tai42_contract.states.ownership import STATE_KIND, STATE_TEMPLATE_KIND, StateOwnership, StateTemplateOwnership

from tai42_skeleton.jq_library import removal
from tai42_skeleton.jq_library.places import template_file_id
from tai42_skeleton.states import ownership
from tai42_skeleton.states.ownership import (
    rewrite_state_ownership,
    rewrite_state_template_ownership,
    state_registration,
    state_template_registration,
)
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.store.store import PostgresStatesStore

from .._fakes.removed_library_files import RemovedLibraryFiles
from .conftest import FakeStatesPg
from .guarded_writes import guarded, redeclare
from .owned_rows import STATE_OWNERSHIP, TEMPLATE_OWNERSHIP

_OPEN = {"type": "object"}


@pytest.fixture(autouse=True)
def _configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ownership, "states_store_configured", lambda: True)


@pytest.fixture
def removed_files(monkeypatch: pytest.MonkeyPatch) -> RemovedLibraryFiles:
    return RemovedLibraryFiles.install(monkeypatch, removal)


@pytest.fixture
async def attached(states_pg: FakeStatesPg, store: PostgresStatesStore) -> FakeStatesPg:
    """``user-a``'s states ``alpha``, ``beta`` and ``loose`` and template ``m``, attached on the first two."""
    for name in ("alpha", "beta", "loose"):
        await redeclare(store, name, _OPEN)
    await store.upsert_template(
        "m", {"name": "m"}, None, programs={}, jq_source="def f: 1;", ownership=TEMPLATE_OWNERSHIP
    )
    for name in ("beta", "alpha"):
        await guarded(store, store.upsert_attachment, name, "m", ["a"], {}, {}, template_id="m", effective_schema=_OPEN)
    states_pg.library_evictions = 0
    states_pg.locked.clear()
    return states_pg


def _versions(pg: FakeStatesPg) -> dict[str, int]:
    return {name: row["version"] for name, row in {**pg.declarations, **pg.templates}.items()}


def _raised(before: dict[str, int], after: dict[str, int]) -> set[str]:
    return {name for name, version in after.items() if version > before[name]}


async def test_the_reads_carry_the_ownership(attached: FakeStatesPg, store: PostgresStatesStore) -> None:
    await rewrite_state_ownership("alpha", StateOwnership(owner="user-b"))
    await rewrite_state_template_ownership("m", StateTemplateOwnership(owner="user-c", enabled=False))

    row = await store.get_declaration("alpha")
    template = await store.get_template("m")
    scalars = await store.declaration_scalars("alpha")
    _decl, attachments = await store.read_state_catalog_rows("alpha")
    program = (await store.list_attached_programs())[0]

    assert row is not None
    assert row["ownership"] == StateOwnership(owner="user-b")
    assert template is not None
    assert (template["ownership"], template["jq_source"]) == (
        StateTemplateOwnership(owner="user-c", enabled=False),
        "def f: 1;",
    )
    assert scalars is not None
    assert scalars.ownership.owner == "user-b"
    assert attachments[0]["template_ownership"].owner == "user-c"
    assert (program["state_ownership"].owner, program["template_ownership"].owner) == ("user-b", "user-c")


async def test_a_state_s_act_draws_its_own_version_alone_and_evicts_the_library(attached: FakeStatesPg) -> None:
    before = _versions(attached)
    await rewrite_state_ownership("alpha", StateOwnership(owner="user-a", enabled=False))

    assert _raised(before, _versions(attached)) == {"alpha"}
    assert attached.library_evictions == 1


async def test_a_template_s_act_draws_a_version_for_it_and_each_state_it_is_attached_on(attached: FakeStatesPg) -> None:
    before = _versions(attached)
    transactions = attached.transactions
    body = dict(attached.templates["m"]["body"])
    await rewrite_state_template_ownership("m", StateTemplateOwnership(owner="user-b"))

    assert _raised(before, _versions(attached)) == {"m", "alpha", "beta"}
    assert attached.transactions == transactions + 1
    assert sorted(attached.locked[0]) == ["alpha", "beta"]
    assert attached.library_evictions == 1
    assert (attached.templates["m"]["body"], attached.templates["m"]["jq_source"]) == (body, "def f: 1;")


async def test_an_act_on_a_name_that_does_not_stand_is_out_of_reach(attached: FakeStatesPg) -> None:
    with pytest.raises(RecordOutOfReachError):
        await rewrite_state_ownership("gone", STATE_OWNERSHIP)
    with pytest.raises(RecordOutOfReachError):
        await rewrite_state_template_ownership("gone", TEMPLATE_OWNERSHIP)


async def test_the_registrations_give_a_record_to_its_new_owner(attached: FakeStatesPg) -> None:
    for registration, name, record in (
        (state_registration(), "alpha", STATE_OWNERSHIP),
        (state_template_registration(), "m", TEMPLATE_OWNERSHIP),
    ):
        await registration.rewrite_owner(
            OwnerRewrite(name=name, owner="user-b", transferred_by="root", transferred_at=datetime.now(UTC)), record
        )
        assert [record.name for record in await registration.list_by_owner("user-b")] == [name]


def test_each_kind_goes_with_its_owner_and_is_shared_at_its_route() -> None:
    state, template = state_registration(), state_template_registration()

    assert (state.kind, state.share_route) == (STATE_KIND, "/api/states/{name}/share")
    assert (template.kind, template.share_route) == (STATE_TEMPLATE_KIND, "/api/state-templates/{name}/share")
    assert state.remove_with_owner is not None
    assert template.remove_with_owner is not None


async def test_an_owner_s_states_go_whatever_holds_them_and_another_s_stand(attached: FakeStatesPg) -> None:
    await rewrite_state_ownership("beta", StateOwnership(owner="user-b"))
    remove = state_registration().remove_with_owner
    assert remove is not None

    assert sorted(await remove("user-a", ["alpha", "beta", "never-stood"])) == ["alpha", "never-stood"]

    assert sorted(attached.declarations) == ["beta", "loose"]
    assert sorted(attached.attachments) == [("beta", "m")]
    # Run again after an interruption, it answers the same names gone.
    assert sorted(await remove("user-a", ["alpha"])) == ["alpha"]


async def test_an_owner_s_template_goes_with_its_jq_file_and_its_attachments_stay(
    attached: FakeStatesPg, store: PostgresStatesStore, removed_files: RemovedLibraryFiles
) -> None:
    before = _versions(attached)
    remove = state_template_registration().remove_with_owner
    assert remove is not None

    assert await remove("user-a", ["m"]) == ["m"]

    assert attached.templates == {}
    assert removed_files.removed == [template_file_id("m")]
    assert removed_files.locks == 1
    assert _raised(before, _versions(attached)) == {"alpha", "beta"}
    assert attached.library_evictions == 1
    _decl, rows = await store.read_state_catalog_rows("alpha")
    assert [(row["template"], row["body"], row["template_ownership"]) for row in rows] == [("m", None, None)]
    assert await store.list_attached_programs() == []


async def test_another_s_template_is_left_with_its_file(
    attached: FakeStatesPg, removed_files: RemovedLibraryFiles
) -> None:
    remove = state_template_registration().remove_with_owner
    assert remove is not None

    assert await remove("user-b", ["m"]) == []
    assert (sorted(attached.templates), removed_files.removed) == (["m"], [])


async def test_a_deployment_with_no_states_store_holds_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ownership, "states_store_configured", lambda: False)
    for registration in (state_registration(), state_template_registration()):
        assert registration.remove_with_owner is not None
        assert await registration.list_by_owner("user-a") == []
        assert await registration.remove_with_owner("user-a", ["x"]) == ["x"]


async def test_a_create_is_its_maker_s_and_a_replace_keeps_the_owner(
    pg_svc: StatesService, states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    decl = StateDeclaration(name="alerts", schema=_OPEN, subject_kinds=["thread"], default_subject_kind="thread")
    template = StateTemplateDocument.model_validate({"kind": "state-template", "name": "tpl", "schema": _OPEN})
    await pg_svc.put_declaration(decl)
    await pg_svc.put_template(template, replace=False)
    assert await store.list_declaration_ownership() == [("alerts", StateOwnership(owner="deployment"))]
    assert await store.list_template_ownership() == [("tpl", StateTemplateOwnership(owner="deployment"))]

    await rewrite_state_ownership("alerts", STATE_OWNERSHIP)
    await rewrite_state_template_ownership("tpl", TEMPLATE_OWNERSHIP)
    await pg_svc.put_declaration(decl.model_copy(update={"description": "again"}))
    await pg_svc.put_template(template.model_copy(update={"description": "again"}), replace=True)

    assert await store.list_declaration_ownership() == [("alerts", STATE_OWNERSHIP)]
    assert await store.list_template_ownership() == [("tpl", TEMPLATE_OWNERSHIP)]


async def test_a_shipped_template_is_the_deployment_s_shared_with_everyone(
    pg_svc: StatesService, store: PostgresStatesStore
) -> None:
    pg_svc.register_template_seed(StateTemplateDocument.model_validate({"name": "seeded", "schema": _OPEN}))
    await pg_svc.apply_template_seeds()

    ((name, seeded),) = await store.list_template_ownership()
    assert (name, seeded.owner, seeded.visibility, seeded.shared_with) == ("seeded", "deployment", "shared", "*")
