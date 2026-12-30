"""Every write to a declaration or template row draws a new ``version`` in the statement that changes it.

Every version comes from one sequence, so it only rises and never repeats for a name, even across
a delete and a re-create.

Store writers are driven against the in-memory fake Postgres; the service-level writers (seed,
backup restore, template replace) run the real :class:`StatesService` over the same fake.
"""

from __future__ import annotations

import pytest
from tai42_contract.states.errors import TemplateInUseError
from tai42_contract.states.models import AttachBody, StateDeclaration, StateTemplateDocument

from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.store import PostgresStatesStore

from .conftest import FakeStatesPg
from .guarded_writes import guarded, redeclare
from .owned_rows import STATE_OWNERSHIP, TEMPLATE_OWNERSHIP

_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
_EFF = {"type": "object"}


def _version(pg: FakeStatesPg, state: str = "alerts") -> int:
    return pg.declarations[state]["version"]


async def _declare(store: PostgresStatesStore) -> None:
    await redeclare(store, "alerts", _SCHEMA)


async def test_each_declaration_write_rises_the_version(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    await _declare(store)
    first = _version(states_pg)
    await _declare(store)
    second = _version(states_pg)
    await store.upsert_declaration("alerts", "", _SCHEMA, ["thread"], "thread", None, ownership=STATE_OWNERSHIP)
    assert first < second < _version(states_pg)


async def test_each_change_of_a_states_schema_bumps_the_declaration(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    await _declare(store)
    await store.upsert_template("m", {"name": "m"}, None, programs={}, jq_source=None, ownership=TEMPLATE_OWNERSHIP)
    seen = [_version(states_pg)]
    await guarded(store, store.upsert_attachment, "alerts", "m", [], {}, {}, template_id="m", effective_schema=_EFF)
    seen.append(_version(states_pg))
    await guarded(store, store.update_attachment_declarations, "alerts", "m", {"x": 1}, effective_schema=_EFF)
    seen.append(_version(states_pg))
    await guarded(store, None, "alerts", effective_schema=_EFF)
    seen.append(_version(states_pg))
    await guarded(store, store.delete_attachment, "alerts", "m", effective_schema=_EFF)
    seen.append(_version(states_pg))
    assert seen == sorted(set(seen))


async def test_template_put_rises_the_template_version(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    await store.upsert_template("m", {"name": "m"}, None, programs={}, jq_source=None, ownership=TEMPLATE_OWNERSHIP)
    first = states_pg.templates["m"]["version"]
    await store.upsert_template(
        "m", {"name": "m", "description": "x"}, None, programs={}, jq_source=None, ownership=TEMPLATE_OWNERSHIP
    )
    assert states_pg.templates["m"]["version"] > first
    assert await store.template_version("m") == states_pg.templates["m"]["version"]
    assert await store.template_version("absent") is None


async def test_a_recreated_declaration_never_repeats_a_version(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    await _declare(store)
    first = _version(states_pg)
    assert await store.delete_declaration("alerts")
    await _declare(store)
    assert _version(states_pg) > first
    await store.upsert_declaration("other", "", _SCHEMA, ["thread"], "thread", None, ownership=STATE_OWNERSHIP)
    assert await store.delete_declaration("other")
    await store.upsert_declaration("other", "", _SCHEMA, ["thread"], "thread", None, ownership=STATE_OWNERSHIP)
    assert _version(states_pg, "other") > _version(states_pg)


async def test_a_recreated_template_never_repeats_a_version(
    states_pg: FakeStatesPg, store: PostgresStatesStore
) -> None:
    await store.upsert_template("m", {"name": "m"}, None, programs={}, jq_source=None, ownership=TEMPLATE_OWNERSHIP)
    first = states_pg.templates["m"]["version"]
    await store.remove_templates(["m"])
    await store.upsert_template("m", {"name": "m"}, None, programs={}, jq_source=None, ownership=TEMPLATE_OWNERSHIP)
    assert states_pg.templates["m"]["version"] > first
    assert await store.template_version("m") == states_pg.templates["m"]["version"]


async def test_version_probes_and_scalars(states_pg: FakeStatesPg, store: PostgresStatesStore) -> None:
    await _declare(store)
    assert await store.declaration_version("alerts") == _version(states_pg)
    assert await store.declaration_version("absent") is None
    assert await store.declaration_scalars("alerts") == (
        _version(states_pg),
        ["thread"],
        "thread",
        STATE_OWNERSHIP,
    )
    assert await store.declaration_scalars("absent") is None
    assert await store.declaration_versions(["absent", "alerts"]) == {"alerts": _version(states_pg)}
    assert await store.declaration_versions([]) == {}


def _template(name: str = "tpl", **extra) -> StateTemplateDocument:
    return StateTemplateDocument.model_validate(
        {"kind": "state-template", "name": name, "schema": {"type": "object", "properties": {"y": {}}}, **extra}
    )


_DECL = StateDeclaration(name="alerts", schema=_SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")


async def test_a_seed_is_stored_with_a_version(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    pg_svc.register_template_seed(_template("seeded"))
    await pg_svc.apply_template_seeds()
    assert await pg_svc._store.template_version("seeded") == states_pg.templates["seeded"]["version"]


async def test_a_backup_restore_of_a_template_bumps_its_version(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    # A backup restore writes a template through ``put_template(replace=True)``.
    await pg_svc.put_template(_template(), replace=False)
    first = states_pg.templates["tpl"]["version"]
    await pg_svc.put_template(_template(description="restored"), replace=True)
    assert states_pg.templates["tpl"]["version"] > first


async def test_template_replace_bumps_every_attached_declaration_in_one_transaction(
    pg_svc: StatesService, states_pg: FakeStatesPg
) -> None:
    for name in ("beta", "alpha"):
        await pg_svc.put_declaration(_DECL.model_copy(update={"name": name}))
    await pg_svc.put_template(_template(), replace=False)
    await pg_svc.attach("beta", "tpl", AttachBody(path=["b"]))
    await pg_svc.attach("alpha", "tpl", AttachBody(path=["a"]))
    before = {name: states_pg.declarations[name]["version"] for name in ("alpha", "beta")}
    template_before = states_pg.templates["tpl"]["version"]
    states_pg.locked.clear()
    await pg_svc.put_template(_template(description="v2"), replace=True)
    assert states_pg.templates["tpl"]["version"] > template_before
    assert all(states_pg.declarations[name]["version"] > v for name, v in before.items())
    # The attached declarations are locked, in sorted order, before the template row changes.
    assert states_pg.locked == [["alpha", "beta"]]
    template_write = max(
        i for i, (sql, _) in enumerate(states_pg.executed) if sql.startswith("INSERT INTO state_templates")
    )
    lock = max(i for i, (sql, _) in enumerate(states_pg.executed) if "name = ANY" in sql)
    assert lock < template_write


async def test_a_failed_attachment_rewrite_rolls_the_template_back(
    pg_svc: StatesService, states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    await pg_svc.put_declaration(_DECL)
    await pg_svc.put_template(_template(), replace=False)
    await pg_svc.attach("alerts", "tpl", AttachBody(path=["b"]))
    template_before = dict(states_pg.templates["tpl"])
    version_before = states_pg.declarations["alerts"]["version"]

    async def failing(*args, **kwargs):
        raise RuntimeError("attachment rewrite failed")

    monkeypatch.setattr(pg_svc._store, "change_declaration_guarded", failing)
    with pytest.raises(RuntimeError, match="attachment rewrite failed"):
        await pg_svc.put_template(_template(description="v2"), replace=True)
    # One transaction: the template body and version are back as they were.
    assert states_pg.templates["tpl"] == template_before
    assert states_pg.declarations["alerts"]["version"] == version_before


async def test_a_refused_replace_writes_nothing(pg_svc: StatesService, states_pg: FakeStatesPg) -> None:
    await pg_svc.put_declaration(_DECL)
    await pg_svc.put_template(_template(), replace=False)
    await pg_svc.attach("alerts", "tpl", AttachBody(path=["b"]))

    async def refusing(state, path, doc, declarations, effective) -> None:
        from tai42_contract.states.errors import TemplateValidationError

        raise TemplateValidationError(f"refused for {state}")

    pg_svc.register_attach_validator(refusing)
    template_before = dict(states_pg.templates["tpl"])
    with pytest.raises(TemplateInUseError, match="refused for alerts"):
        await pg_svc.put_template(_template(description="v2"), replace=True)
    assert states_pg.templates["tpl"] == template_before
