"""The states service: the feature gate, the declaration lifecycle, the attach-validator
seam (run BEFORE any write), subject validation, and the write-provenance chokepoint —
all against an in-memory fake store so the validate+apply logic is pinned without a live
Postgres (the store SQL is exercised in ``test_store_integration.py``)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from tai42_contract.states.errors import (
    DeclarationInUseError,
    SchemaNarrowsError,
    StatesNotConfiguredError,
    SubjectRefusedError,
    TemplateValidationError,
)
from tai42_contract.states.models import (
    AttachBody,
    ConsumerRow,
    StateContext,
    StateDeclaration,
    StateTemplateDocument,
    SubjectCandidates,
    WriteOrigin,
)

from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService, state_context

from .fake_service_store import _STATE, FakeStatesStore, _subject, serve_only_the_known_person


async def test_gate_refuses_501_when_unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: False)
    unbound_svc = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
    with pytest.raises(StatesNotConfiguredError):
        await unbound_svc.list_declarations()
    with pytest.raises(StatesNotConfiguredError):
        await unbound_svc.read("alerts", _subject())


async def test_declaration_lifecycle(unbound_svc: StatesService) -> None:
    await unbound_svc.put_declaration(_STATE)
    got = await unbound_svc.get_declaration("alerts")
    assert got is not None
    assert got.subject_kinds == ["thread"]
    # additive re-declare with records present is allowed
    store: FakeStatesStore = unbound_svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": 1}
    wider = StateDeclaration(
        name="alerts",
        schema={"type": "object", "properties": {"n": {"type": "integer"}, "m": {"type": "string"}}},
        subject_kinds=["thread", "session"],
        default_subject_kind="thread",
    )
    await unbound_svc.put_declaration(wider)


async def test_get_declaration_serves_the_composed_effective_schema(unbound_svc: StatesService) -> None:
    await unbound_svc.put_declaration(_STATE)
    got = await unbound_svc.get_declaration("alerts")
    assert got is not None
    assert got.effective_schema == {"type": "object", "properties": {"n": {"type": "integer"}}}


async def test_put_declaration_refuses_a_client_supplied_effective_schema(unbound_svc: StatesService) -> None:
    forged = StateDeclaration(
        name="alerts",
        schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        subject_kinds=["thread"],
        default_subject_kind="thread",
        effective_schema={"type": "object", "properties": {"forged": {"type": "string"}}},
    )
    with pytest.raises(ValueError, match="effective_schema is computed by the platform"):
        await unbound_svc.put_declaration(forged)


async def test_narrowing_redeclare_refused_with_records(unbound_svc: StatesService) -> None:
    await unbound_svc.put_declaration(_STATE)
    store: FakeStatesStore = unbound_svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": 1}
    narrower = StateDeclaration(
        name="alerts",
        schema={"type": "object", "properties": {"n": {"type": "string"}}},
        subject_kinds=["thread"],
        default_subject_kind="thread",
    )
    with pytest.raises(SchemaNarrowsError):
        await unbound_svc.put_declaration(narrower)


def _with_properties(properties: dict[str, Any], **root: Any) -> StateDeclaration:
    return _STATE.model_copy(update={"schema_": {"type": "object", "properties": properties, **root}})


async def test_a_compatible_redeclare_is_accepted_with_records(unbound_svc: StatesService) -> None:
    await unbound_svc.put_declaration(_with_properties({"level": {"enum": ["low", "high"], "description": "how loud"}}))
    store: FakeStatesStore = unbound_svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"level": "low"}
    wider = {"level": {"enum": ["low", "mid", "high"], "description": "how urgent"}, "note": {"type": "string"}}
    await unbound_svc.put_declaration(_with_properties(wider, title="Alerts"))
    got = await unbound_svc.get_declaration("alerts")
    assert got is not None
    assert got.schema_ == {"type": "object", "properties": wider, "title": "Alerts"}


async def test_a_narrowing_redeclare_names_every_place_it_narrows(unbound_svc: StatesService) -> None:
    await unbound_svc.put_declaration(_with_properties({"n": {"type": "integer"}, "level": {"enum": ["low", "high"]}}))
    store: FakeStatesStore = unbound_svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"level": "high"}
    with pytest.raises(SchemaNarrowsError) as refused:
        await unbound_svc.put_declaration(_with_properties({"level": {"enum": ["high"]}}))
    assert str(refused.value) == (
        "state 'alerts' has records and the re-declare narrows its schema ($.n: the field is removed; "
        '$.level: accepted value(s) ["low"] removed) — give a migration that rewrites them, or erase the records first'
    )


async def test_a_compatible_schema_a_stored_record_does_not_fit_is_refused(unbound_svc: StatesService) -> None:
    # The old schema left ``m`` open, so a record may already hold any value there.
    await unbound_svc.put_declaration(_STATE)
    store: FakeStatesStore = unbound_svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": 1, "m": "text"}
    store.records[("alerts", "agent", "a", "thread", "t2")] = {"n": 1, "m": 5}
    added = _with_properties({"n": {"type": "integer"}, "m": {"type": "string"}})
    with pytest.raises(SchemaNarrowsError, match=r"agent/a thread/t2: .* at \$\.m: 5 is not of type 'string'"):
        await unbound_svc.put_declaration(added)
    assert store.declarations["alerts"]["schema"] == _STATE.schema_
    store.records[("alerts", "agent", "a", "thread", "t2")] = {"n": 1, "m": "text"}
    await unbound_svc.put_declaration(added)


async def test_a_redeclare_that_leaves_the_schema_alone_reads_no_record(unbound_svc: StatesService) -> None:
    await unbound_svc.put_declaration(_STATE)
    store: FakeStatesStore = unbound_svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": "not an integer"}
    await unbound_svc.put_declaration(_STATE.model_copy(update={"retention_days": 7}))
    assert store.declarations["alerts"]["retention_days"] == 7


async def test_kind_removal_refused_with_records(unbound_svc: StatesService) -> None:
    two_kinds = StateDeclaration(
        name="alerts",
        schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        subject_kinds=["thread", "person"],
        default_subject_kind="thread",
    )
    await unbound_svc.put_declaration(two_kinds)
    store: FakeStatesStore = unbound_svc._store  # type: ignore[assignment]
    store.records[("alerts", "agent", "a", "person", "p1")] = {"n": 1}
    with pytest.raises(DeclarationInUseError):
        await unbound_svc.put_declaration(_STATE)  # drops the 'person' kind still holding a record


async def test_delete_refused_while_a_hook_binds_the_state(unbound_svc: StatesService) -> None:
    await unbound_svc.put_declaration(_STATE)

    async def hook_lister(_state: str):
        return [ConsumerRow(kind="hook", name="on-alert", detail="supplies kind thread")]

    unbound_svc.register_consumer_lister("hook", hook_lister)
    # A state referenced only by a hook (no record, no attach) is still in use — the
    # DeclarationInUseError guard reads the consumer union, so the hook blocks the delete.
    with pytest.raises(DeclarationInUseError, match="hook:on-alert"):
        await unbound_svc.delete_declaration("alerts")


async def test_delete_allowed_when_only_an_unavailable_family_is_listed(unbound_svc: StatesService) -> None:
    await unbound_svc.put_declaration(_STATE)

    async def unavailable_lister(_state: str):
        return [ConsumerRow(kind="schedule", unavailable="no scheduling backend")]

    unbound_svc.register_consumer_lister("schedule", unavailable_lister)
    # A muted, cannot-list family is not a binder — it never blocks a delete.
    await unbound_svc.delete_declaration("alerts")
    assert await unbound_svc.get_declaration("alerts") is None


async def test_attach_validator_runs_before_write(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    template_doc = StateTemplateDocument.model_validate(
        {
            "kind": "state-template",
            "name": "tpl",
            "schema": {"type": "object", "properties": {"y": {"type": "integer"}}},
        }
    )
    await svc.put_template(template_doc, replace=False)
    store: FakeStatesStore = svc._store  # type: ignore[assignment]

    async def refusing(state, path, doc, declarations, effective) -> None:
        raise TemplateValidationError("consumer says no")

    svc.register_attach_validator(refusing)
    before = store.upsert_attach_calls
    with pytest.raises(TemplateValidationError, match="consumer says no"):
        await svc.attach("alerts", "tpl", AttachBody(path=["sub"]))
    # the validator ran BEFORE the write — no attach row was stored
    assert store.upsert_attach_calls == before
    assert ("alerts", "tpl") not in store.attachments


async def test_each_attach_validator_door_passes_the_attachments_own_path(svc: StatesService) -> None:
    # An attach passes the path it places the template at; a declarations rewrite passes the
    # stored attachment's path; a replace passes each live attachment's own path.
    other = _STATE.model_copy(update={"name": "beacons"})
    await svc.put_declaration(_STATE)
    await svc.put_declaration(other)
    template_doc = StateTemplateDocument.model_validate(
        {
            "kind": "state-template",
            "name": "tpl",
            "schema": {"type": "object", "properties": {"y": {"type": "integer"}}},
        }
    )
    await svc.put_template(template_doc, replace=False)
    seen: list[tuple[str, list[str]]] = []

    async def recording(state, path, doc, declarations, effective) -> None:
        seen.append((state, path))

    svc.register_attach_validator(recording)
    await svc.attach("alerts", "tpl", AttachBody(path=["sub"]))
    await svc.attach("beacons", "tpl", AttachBody(path=["deep", "box"]))
    assert seen == [("alerts", ["sub"]), ("beacons", ["deep", "box"])]
    seen.clear()
    await svc.update_attachment_declarations("beacons", "tpl", {})
    assert seen == [("beacons", ["deep", "box"])]
    seen.clear()
    await svc.put_template(template_doc, replace=True)
    assert sorted(seen) == [("alerts", ["sub"]), ("beacons", ["deep", "box"])]


async def test_attach_and_detach_recompose_effective(svc: StatesService) -> None:
    await svc.put_declaration(_STATE)
    template_doc = StateTemplateDocument.model_validate(
        {
            "kind": "state-template",
            "name": "tpl",
            "schema": {"type": "object", "properties": {"y": {"type": "integer"}}},
        }
    )
    await svc.put_template(template_doc, replace=False)
    await svc.attach("alerts", "tpl", AttachBody(path=["sub"]))
    eff = await svc.effective_schema_for("alerts")
    assert "sub" in eff["properties"]
    await svc.detach("alerts", "tpl")
    eff2 = await svc.effective_schema_for("alerts")
    assert "sub" not in eff2["properties"]


async def test_validate_subject_undeclared_kind(unbound_svc: StatesService) -> None:
    await unbound_svc.put_declaration(_STATE)
    with pytest.raises(SubjectRefusedError, match="not declared"):
        await unbound_svc.read("alerts", _subject(kind="bogus"))


async def test_validate_subject_person_branch(unbound_svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
    decl = StateDeclaration(
        name="alerts",
        schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        subject_kinds=["person"],
        default_subject_kind="person",
    )
    await unbound_svc.put_declaration(decl)

    serve_only_the_known_person(monkeypatch)

    # unknown person → refusal
    with pytest.raises(SubjectRefusedError, match="no person"):
        await unbound_svc.read("alerts", _subject(kind="person", key="ghost"))
    # target mismatch → refusal
    with pytest.raises(SubjectRefusedError, match="belongs to target"):
        await unbound_svc.read("alerts", _subject(kind="person", key="known", tn="other"))
    # known person, matching target → resolves (no record ⇒ None, not a refusal)
    assert await unbound_svc.read("alerts", _subject(kind="person", key="known")) is None


async def test_validate_subject_person_store_is_lazy_and_single(
    unbound_svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person store is reached through the conversations manager ONLY on the ``person``
    branch and lazily: a non-person subject never consults the manager — so no other kind is
    gated on the redis conversations backend — and a person subject reads it exactly once."""

    class _PersonStore:
        async def get_by_id(self, person_id: str, *, include_erasing: bool = False) -> object:
            return SimpleNamespace(person_id=person_id, target_kind="agent", target_name="a")

        async def is_erasing(self, person_id: str) -> bool:
            return False

    lookups = 0
    backend_present = False
    manager = RedisConversationsManager(ConversationsSettings())
    manager.persons = _PersonStore()  # type: ignore[assignment]  # the accessor serves the double

    def _get_manager() -> RedisConversationsManager:
        nonlocal lookups
        lookups += 1
        if not backend_present:
            raise RuntimeError("the redis conversations backend is not configured")
        return manager

    monkeypatch.setattr(cache_module, "get_conversations_manager", _get_manager)

    # --- a non-person kind with the redis conversations backend ABSENT ---
    thread_decl = StateDeclaration(
        name="threads",
        schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        subject_kinds=["thread"],
        default_subject_kind="thread",
    )
    await unbound_svc.put_declaration(thread_decl)
    assert await unbound_svc.read("threads", _subject(kind="thread")) is None
    assert lookups == 0

    # --- the person kind with the backend present: the manager is consulted lazily, exactly once ---
    backend_present = True
    person_decl = StateDeclaration(
        name="people",
        schema={"type": "object", "properties": {"n": {"type": "integer"}}},
        subject_kinds=["person"],
        default_subject_kind="person",
    )
    await unbound_svc.put_declaration(person_decl)
    assert await unbound_svc.read("people", _subject(kind="person", key="known")) is None
    assert lookups == 1


def _door_ctx(door, actor, turn_id, inbound_id, *, thread: str | None = None) -> StateContext:
    by_kind = {} if thread is not None else {"thread": "t1"}
    return StateContext(
        door=door,
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind=by_kind),
        thread=thread,
        actor=actor,
        turn_id=turn_id,
        inbound_id=inbound_id,
    )


# A completed origin per door across the declared door contexts: a conversation turn's route door
# (its thread on the context), a record door, and an api door with its principal as actor. Each
# carries the door's actor/turn_id/inbound_id that the write ledger and, under a traced attach,
# the ``_trace`` stamp are built from.
_PROVENANCE_DOORS = [
    pytest.param(
        _door_ctx("api:conversations-messages", "user-7", "turn-9", "inb-3", thread="t1"),
        "api:conversations-messages",
        "user-7",
        "turn-9",
        "inb-3",
        id="conversation-turn",
    ),
    pytest.param(_door_ctx("hook", "hook-key", None, None), "hook", "hook-key", None, None, id="hook"),
    pytest.param(_door_ctx("schedule", None, None, None), "schedule", None, None, None, id="schedule"),
    pytest.param(
        _door_ctx("api:tools", "principal-1", None, None), "api:tools", "principal-1", None, None, id="api-tools"
    ),
]


async def _attach_traced(unbound_svc: StatesService, store: FakeStatesStore) -> None:
    """A traced attach on ``alerts`` so an ``apply`` also exercises the ``_trace`` stamp
    at the fake store, populated directly (the attach lifecycle is pinned elsewhere)."""
    await unbound_svc.put_declaration(_STATE)
    store.templates["traced_m"] = {
        "name": "traced_m",
        "body": {
            "kind": "state-template",
            "name": "traced_m",
            "schema": {"type": "object"},
            "trace": {"enabled": True},
        },
        "shipped_hash": None,
        "updated_at": 1,
    }
    store.attachments[("alerts", "traced_m")] = {
        "state": "alerts",
        "template": "traced_m",
        "path": ["a"],
        "parameters": {},
        "declarations": {},
        "updated_at": 1,
    }


@pytest.mark.parametrize(("ctx", "exp_door", "exp_actor", "exp_turn", "exp_inbound"), _PROVENANCE_DOORS)
async def test_write_provenance_completed_per_door(
    unbound_svc: StatesService,
    monkeypatch: pytest.MonkeyPatch,
    ctx: StateContext,
    exp_door: str,
    exp_actor: str | None,
    exp_turn: str | None,
    exp_inbound: str | None,
) -> None:
    store: FakeStatesStore = unbound_svc._store  # type: ignore[assignment]
    await _attach_traced(unbound_svc, store)
    ops = [{"op": "set", "path": ["a", "obj"], "value": {"k": 1}}]
    with state_context(ctx):
        result = await unbound_svc.apply(
            "alerts",
            _subject(),
            ops,
            op_id=None,
            origin=WriteOrigin(consumer="consumer-x", meta={"source": "source1"}, run_id="run2"),
        )
    # the completed origin the ledger records: the door's context stamps door/actor/turn_id,
    # the consumer's own fields (consumer/meta/run_id) survive every door.
    origin = store.applied_origins[-1]
    assert origin.door == exp_door
    assert origin.actor == exp_actor
    assert origin.turn_id == exp_turn
    assert origin.inbound_id == exp_inbound
    assert (origin.consumer, origin.meta, origin.run_id) == ("consumer-x", {"source": "source1"}, "run2")
    # a traced attach stamps ``_trace`` end to end carrying the SAME door's fields
    assert result.data is not None
    stamp = result.data["a"]["obj"]["_trace"]
    assert stamp["meta"] == {"source": "source1"}
    assert stamp["run"] == "run2"
    assert stamp["turn"] == exp_turn
    assert stamp["inbound"] == exp_inbound
    assert "at" in stamp


def test_consumer_supplied_door_refused_at_model() -> None:
    # ``door``/``actor``/``turn_id`` are absent from WriteOrigin (extra='forbid'), so a
    # consumer cannot forge them — the model itself refuses.
    with pytest.raises(ValidationError):
        WriteOrigin(consumer="x", door="api:tools")  # type: ignore[call-arg]
