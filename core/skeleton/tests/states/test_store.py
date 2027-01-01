"""The store's pure helpers — the trace-stamping rule, the composing-shape refusal, the
regime/traced-path derivation from attach rows, and the retention-window
validation. The SQL behaviors (subject-keyed read/apply/fold/alias/search and the
``state_writes`` ledger) run against an in-memory fake Postgres in ``test_store_sql.py``
and against a real Postgres in ``test_store_integration.py``."""

from __future__ import annotations

import copy
from datetime import datetime

import pytest
from jsonschema import Draft202012Validator
from tai42_contract.states.errors import RegimeViolationError, StatesError
from tai42_contract.states.models import CompletedOrigin
from tai42_kit.states.templates.trace import inject_trace
from tai42_kit.utils.keyset_paging import MalformedCursorError

from tai42_skeleton.states.store import (
    make_cursor,
    stamp_trace,
    store_settings_default_retention,
    store_settings_retention,
)
from tai42_skeleton.states.store import retention as retention_mod
from tai42_skeleton.states.store.cursors import _split_cursor
from tai42_skeleton.states.store.trace import (
    _abs_regime_paths,
    _refuse_composing_shape,
    _traced_paths,
    trace_stamp,
)

_STAMP = {"meta": {"source": "s1"}, "run": "r1", "turn": "t1", "inbound": "i1", "at": "2026-09-06T00:00:00+00:00"}


def _attachments() -> list[dict]:
    return [
        {
            "template": "traced",
            "path": ["a"],
            "body": {
                "regimes": [{"path": ["items"], "regime": "composing"}],
                "trace": {"enabled": True},
                "name": "traced",
            },
        },
        {"template": "plain", "path": ["b"], "body": {"name": "plain"}},
    ]


def test_abs_regime_paths_from_attachments() -> None:
    paths = _abs_regime_paths(_attachments())
    assert (["a", "items"], "composing", "traced") in paths


def test_traced_paths_only_tracing_attachments() -> None:
    assert _traced_paths(_attachments()) == (("a",),)


def test_composing_shape_refuses_whole_path_set() -> None:
    regime_paths = _abs_regime_paths(_attachments())
    with pytest.raises(RegimeViolationError, match="composing path"):
        _refuse_composing_shape([{"op": "set", "path": ["a", "items"], "value": []}], regime_paths)
    with pytest.raises(RegimeViolationError):
        _refuse_composing_shape([{"op": "remove", "path": ["a", "items"]}], regime_paths)


def test_composing_shape_allows_keyed_and_append() -> None:
    regime_paths = _abs_regime_paths(_attachments())
    # a keyed op and an append set are the legitimate composing writers — no refusal
    _refuse_composing_shape(
        [{"op": "set_by_key", "path": ["a", "items"], "key_field": "id", "value": {"id": 1}}], regime_paths
    )
    _refuse_composing_shape([{"op": "set", "path": ["a", "items", "-"], "value": {}}], regime_paths)
    # a write outside any composing path is fine
    _refuse_composing_shape([{"op": "set", "path": ["b", "x"], "value": 1}], regime_paths)


def test_the_most_specific_rule_governs_a_plain_write() -> None:
    rules = [(["a"], "composing", "m"), (["a", "*", "note"], "free", "m"), (["a", "*", "note", "log"], "single", "m")]
    _refuse_composing_shape([{"op": "set", "path": ["a", "x", "note"], "value": "hi"}], rules)
    _refuse_composing_shape([{"op": "remove", "path": ["a", "x", "note", "log"]}], rules)
    with pytest.raises(RegimeViolationError, match="composing path"):
        _refuse_composing_shape([{"op": "set", "path": ["a", "x"], "value": {}}], rules)


def test_a_composing_path_below_a_free_one_still_refuses_a_plain_write_over_it() -> None:
    rules = [(["a"], "free", "m"), (["a", "items"], "composing", "m")]
    with pytest.raises(RegimeViolationError, match="composing path"):
        _refuse_composing_shape([{"op": "set", "path": ["a"], "value": {}}], rules)
    _refuse_composing_shape([{"op": "set", "path": ["a", "n"], "value": 1}], rules)


def test_composing_shape_ignores_non_mutating_and_pathless_ops() -> None:
    regime_paths = _abs_regime_paths(_attachments())
    # an op with no list path is skipped (nothing to refuse) …
    _refuse_composing_shape([{"op": "set", "path": None, "value": 1}], regime_paths)
    # … and an op whose kind is neither a keyed op nor a whole-path set/remove is skipped,
    # even squarely over the composing path (only whole-path set/remove is the hazard)
    _refuse_composing_shape([{"op": "increment", "path": ["a", "items"], "value": 1}], regime_paths)


def test_stamp_trace_object_set_and_keyed_items() -> None:
    traced = (("a",),)
    ops = [
        {"op": "set", "path": ["a", "obj"], "value": {"k": 1}},
        {"op": "set_by_key", "path": ["a", "items"], "key_field": "id", "value": {"id": 1}},
        {"op": "merge_by_key", "path": ["a", "items"], "key_field": "id", "value": [{"id": 2}]},
        {"op": "set_by_key_each", "path": ["a", "fan"], "key_field": "id", "value": {"g": [{"id": 3}]}},
    ]
    ops = stamp_trace(ops, traced, _STAMP)
    assert ops[0]["value"]["_trace"] == _STAMP  # object-valued set stamped
    assert ops[1]["value"]["_trace"] == _STAMP  # keyed item object stamped
    assert ops[2]["value"][0]["_trace"] == _STAMP  # keyed item in a list stamped
    assert ops[3]["value"]["g"][0]["_trace"] == _STAMP  # fanned item stamped


def test_stamp_trace_stamps_each_object_of_a_list_saved_whole() -> None:
    ops = [{"op": "set", "path": ["a", "items"], "value": [{"id": 1}, "plain", {"id": 2}]}]
    stamped = stamp_trace(ops, (("a",),), _STAMP)
    assert stamped[0]["value"] == [{"id": 1, "_trace": _STAMP}, "plain", {"id": 2, "_trace": _STAMP}]


@pytest.mark.parametrize(
    "op",
    [
        {"op": "set", "path": ["a", "obj"], "value": {"k": 1}},
        {"op": "set", "path": ["a", "items"], "value": [{"id": 1}]},
        {"op": "set_by_key", "path": ["a", "items"], "key_field": "id", "value": {"id": 1}},
        {"op": "merge_by_key", "path": ["a", "items"], "key_field": "id", "value": [{"id": 2}]},
        {"op": "set_by_key_each", "path": ["a", "fan"], "key_field": "id", "value": {"g": [{"id": 3}]}},
    ],
)
def test_stamp_trace_leaves_the_callers_ops_as_they_were(op: dict) -> None:
    given = copy.deepcopy(op)
    stamp_trace([op], (("a",),), _STAMP)
    assert op == given


def test_stamp_trace_leaves_scalars_and_untraced_untouched() -> None:
    traced = (("a",),)
    ops = [
        {"op": "set", "path": ["a", "n"], "value": 5},  # scalar under a traced attach — untouched
        {"op": "set", "path": ["b", "obj"], "value": {"k": 1}},  # object under an UNTRACED attach — untouched
        {"op": "remove", "path": ["a", "gone"]},  # remove carries no value
    ]
    ops = stamp_trace(ops, traced, _STAMP)
    assert ops[0]["value"] == 5
    assert "_trace" not in ops[1]["value"]
    assert "value" not in ops[2]


def test_stamp_trace_noop_without_traced_paths() -> None:
    ops = [{"op": "set", "path": ["a", "obj"], "value": {"k": 1}}]
    ops = stamp_trace(ops, (), _STAMP)
    assert "_trace" not in ops[0]["value"]


@pytest.mark.parametrize(
    "origin",
    [
        CompletedOrigin(
            consumer="probe",
            meta={"source": "s1"},
            run_id="r1",
            door="api:conversations-messages",
            turn_id="t1",
            inbound_id="i1",
        ),
        CompletedOrigin(consumer="probe", door="api:tools"),
    ],
)
def test_trace_stamp_carries_the_origin_in_the_traced_shape(origin: CompletedOrigin) -> None:
    stamp = trace_stamp(origin)
    # The ``_trace`` schema a tracing attachment's effective schema admits on every object.
    trace_schema = inject_trace({"type": "object"})["properties"]["_trace"]
    assert set(stamp) == set(trace_schema["properties"])
    Draft202012Validator(trace_schema).validate(stamp)
    assert (stamp["meta"], stamp["run"], stamp["turn"], stamp["inbound"]) == (
        origin.meta,
        origin.run_id,
        origin.turn_id,
        origin.inbound_id,
    )
    assert datetime.fromisoformat(stamp["at"]).tzinfo is not None


def test_store_settings_retention_validates(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(retention_mod, "states_settings", lambda: SimpleNamespace(op_retention_days=30))
    assert store_settings_retention() == 30
    monkeypatch.setattr(retention_mod, "states_settings", lambda: SimpleNamespace(op_retention_days=0))
    with pytest.raises(StatesError, match="OP_RETENTION_DAYS"):
        store_settings_retention()


def test_store_settings_default_retention_reads_fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(retention_mod, "states_settings", lambda: SimpleNamespace(default_retention_days=None))
    assert store_settings_default_retention() is None
    monkeypatch.setattr(retention_mod, "states_settings", lambda: SimpleNamespace(default_retention_days=45))
    assert store_settings_default_retention() == 45


def test_split_cursor_round_trips_a_packed_identity() -> None:
    packed = make_cursor("agent", "a", "person", "p-1")
    assert _split_cursor(packed) == ("agent", "a", "person", "p-1")


def test_split_cursor_refuses_a_malformed_cursor() -> None:
    # A client-supplied cursor that is not a packed four-part identity is the codec's bad input,
    # never a 500 from unpacking deep in the subjects/search query.
    with pytest.raises(MalformedCursorError):
        _split_cursor("not-a-packed-cursor")
