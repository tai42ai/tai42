"""The ``_trace`` widening of a tracing attachment's effective schema: every subschema that can
validate an object admits the stamped ``_trace`` field, so a traced write validates under the
composed schema — driven through the store's ``apply_ops`` against the in-memory fake Postgres
(the ``states_pg``/``store``/``catalog`` fixtures in ``conftest``) — and nothing else is widened."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states.errors import ValueValidationError
from tai42_contract.states.models import CompletedOrigin, StateSubject

from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.store import PostgresStatesStore
from tai42_skeleton.states.templates import compose_effective_schema, validate_template
from tai42_skeleton.states.templates.trace import inject_trace

from .conftest import FakeStatesPg

_ORIGIN = CompletedOrigin(consumer="state_apply", meta={"source": "s1"}, run_id="r1", door="api:tools")
_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
_X_ONLY: dict[str, Any] = {"additionalProperties": False, "properties": {"x": {"type": "integer"}}}


async def _seed_traced(states_pg: FakeStatesPg, fragment: dict[str, Any]) -> None:
    """Declare ``alerts`` with a tracing template holding ``fragment`` attached at ``["a"]``.

    The stored effective schema is the one the platform composes for that attachment.
    """
    body = {"kind": "state-template", "name": "m", "schema": fragment, "trace": {"enabled": True}}
    base = {"type": "object", "properties": {"n": {"type": "integer"}}}
    effective = compose_effective_schema(base, [(await validate_template(body), ["a"], {})])
    states_pg.seed_declaration("alerts", schema=base, effective_schema=effective)
    states_pg.templates["m"] = {
        "name": "m",
        "body": body,
        "shipped_hash": None,
        "updated_at": states_pg.tick(),
        "version": 1,
    }
    states_pg.attachments[("alerts", "m")] = {
        "state": "alerts",
        "template": "m",
        "path": ["a"],
        "parameters": {},
        "declarations": {},
        "updated_at": states_pg.tick(),
    }


async def _apply(store: PostgresStatesStore, catalog: CatalogSnapshot, ops: list[dict[str, Any]]) -> Any:
    async def admit(subject_kinds, canonical):
        return None

    _applied, data, _seq, _skipped = await store.apply_ops(
        "alerts", _SUBJECT, ops, op_id=None, origin=_ORIGIN, catalog=catalog, validate_subject_in_txn=admit
    )
    return data


def _record(schema: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": {"record": schema}}


@pytest.mark.parametrize(
    ("fragment", "path"),
    [
        pytest.param(_record({"type": ["object", "null"], **_X_ONLY}), ["a", "record"], id="nullable-object"),
        pytest.param(_record(_X_ONLY), ["a", "record"], id="untyped-object"),
        pytest.param(
            _record({"if": {"type": "object"}, "then": {"type": "object", **_X_ONLY}}), ["a", "record"], id="then"
        ),
        pytest.param(
            _record({"type": "object", "dependentSchemas": {"x": {"type": "object", **_X_ONLY}}}),
            ["a", "record"],
            id="dependent-schemas",
        ),
        pytest.param(
            _record({"type": "object", "unevaluatedProperties": {"type": "object", **_X_ONLY}}),
            ["a", "record", "k"],
            id="unevaluated-properties",
        ),
        pytest.param(
            {"type": "object", "properties": {"record": {"$ref": "#/x-lib/R"}}, "x-lib": {"R": _X_ONLY}},
            ["a", "record"],
            id="ref-target-under-unknown-keyword",
        ),
        pytest.param(
            _record({"type": "object", "propertyNames": {"enum": ["x"]}}), ["a", "record"], id="property-names"
        ),
        pytest.param(_record({"type": "object", "maxProperties": 1}), ["a", "record"], id="max-properties"),
        pytest.param(_record({"type": "object", "maxProperties": 1.0}), ["a", "record"], id="max-properties-decimal"),
    ],
)
async def test_traced_object_write_validates_under_the_composed_schema(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot, fragment: dict, path: list
) -> None:
    await _seed_traced(states_pg, fragment)
    data = await _apply(store, catalog, [{"op": "set", "path": path, "value": {"x": 1}}])
    node = data
    for seg in path:
        node = node[seg]
    assert node["x"] == 1
    assert node["_trace"]["meta"] == {"source": "s1"}


async def test_nullable_record_still_refuses_an_undeclared_property_and_admits_null(
    states_pg: FakeStatesPg, store: PostgresStatesStore, catalog: CatalogSnapshot
) -> None:
    await _seed_traced(states_pg, _record({"type": ["object", "null"], **_X_ONLY}))
    with pytest.raises(ValueValidationError, match="'y' was unexpected"):
        await _apply(store, catalog, [{"op": "set", "path": ["a", "record"], "value": {"x": 1, "y": 2}}])
    data = await _apply(store, catalog, [{"op": "set", "path": ["a", "record"], "value": None}])
    assert data["a"]["record"] is None


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"type": ["string", "null"]},
        {"enum": [1, 2]},
        {"type": "array", "items": {"type": "integer"}},
    ],
)
def test_inject_trace_leaves_schemas_that_validate_no_object_untouched(schema: dict) -> None:
    assert inject_trace(schema) == schema


def test_inject_trace_widens_an_object_type_list_and_an_untyped_property_constraint() -> None:
    widened = inject_trace(
        {"type": ["object", "null"], "properties": {"inner": {"additionalProperties": False}}},
    )
    assert "_trace" in widened["properties"]
    assert "_trace" in widened["properties"]["inner"]["properties"]
    assert "_trace" not in widened["properties"]["_trace"]["properties"]
