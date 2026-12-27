"""Composing-shape refusal, and the ``_trace`` stamp and its stamping, of the write path."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tai42_contract.states import path_overlaps
from tai42_contract.states.errors import RegimeViolationError
from tai42_contract.states.models import CompletedOrigin
from tai42_contract.states.ops import APPEND, KEYED_OPS
from tai42_kit.states.templates.trace import TRACE_FIELD


def _iso_now() -> str:
    """An ISO-8601 UTC timestamp for a ``_trace`` stamp."""
    return datetime.now(UTC).isoformat()


def trace_stamp(origin: CompletedOrigin) -> dict[str, Any]:
    """The ``_trace`` stamp a traced write carries: the completed origin's provenance and the write time.

    ``{"meta", "run", "turn", "inbound", "at"}`` — the shape the effective schema admits under a
    tracing attachment.
    """
    return {
        "meta": origin.meta,
        "run": origin.run_id,
        "turn": origin.turn_id,
        "inbound": origin.inbound_id,
        "at": _iso_now(),
    }


def _abs_regime_paths(attachment_rows: list[dict[str, Any]]) -> list[tuple[list[Any], str, str]]:
    """The absolute regime paths every attach on a state declares, from the stored template bodies.

    For each attach ``(template at base_path)`` and each of the template's regime rules,
    ``base_path + rule.path`` (wildcards preserved), its regime, and the template name — the input the
    composing shape refusal walks. Reads the stored body directly (validated at store time), so the hot
    write path never re-validates a template.
    """
    out: list[tuple[list[Any], str, str]] = []
    for row in attachment_rows:
        base_path = list(row["path"] or [])
        body = row["body"] or {}
        out.extend(
            ([*base_path, *rule.get("path", [])], rule.get("regime"), body.get("name", row["template"]))
            for rule in body.get("regimes", []) or []
        )
    return out


def _traced_paths(attachment_rows: list[dict[str, Any]]) -> tuple[tuple[str | int, ...], ...]:
    """The attach paths whose template traces (``trace.enabled``).

    The prefixes under which a write stamps ``_trace``.
    """
    paths: list[tuple[str | int, ...]] = []
    for row in attachment_rows:
        body = row["body"] or {}
        if bool((body.get("trace") or {}).get("enabled")):
            paths.append(tuple(row["path"] or []))
    return tuple(paths)


def _refuse_composing_shape(ops: list[dict[str, Any]], regime_paths: list[tuple[list[Any], str, str]]) -> None:
    """Refuse a write whose SHAPE violates a ``composing`` path.

    A plain ``set``/``remove`` is refused where the longest regime path at or above the written path is
    composing, and where it would write over a composing path below it; a keyed op and an append ``set``
    (path ending ``"-"``) are not. The refusal is a :class:`RegimeViolationError` naming the path.
    """
    for op in ops:
        path = op.get("path")
        if not isinstance(path, list):
            continue
        kind = op.get("op")
        append_set = kind == "set" and bool(path) and path[-1] == APPEND
        if kind in KEYED_OPS or append_set:
            continue
        if kind not in ("set", "remove"):
            continue
        overlapping = [rule for rule in regime_paths if path_overlaps(path, rule[0])]
        above = [rule for rule in overlapping if len(rule[0]) <= len(path)]
        governing = [max(above, key=lambda rule: len(rule[0]))] if above else []
        below = [rule for rule in overlapping if len(rule[0]) > len(path)]
        for abs_pattern, regime, template_name in (*governing, *below):
            if regime == "composing":
                raise RegimeViolationError(
                    f"composing path {abs_pattern} of template {template_name!r} admits only keyed ops or an append "
                    f"set (path ending '-'); this write uses {kind!r} at {path}"
                )


def _under_traced_path(path: list[Any], traced_paths: tuple[tuple[str | int, ...], ...]) -> bool:
    """Whether ``path`` lies at or under any tracing attach path.

    The attach path is a prefix of the op path — the op writes into the attached subtree.
    """
    for attach_path in traced_paths:
        if len(attach_path) <= len(path) and all(attach_path[i] == path[i] for i in range(len(attach_path))):
            return True
    return False


def _stamped(value: Any, stamp: dict[str, Any]) -> Any:
    """``value`` with ``_trace`` in it when it is an object, or in each object item when it is a list.

    Anything else is returned as it is.
    """
    if isinstance(value, dict):
        return {**value, TRACE_FIELD: dict(stamp)}
    if isinstance(value, list):
        return [{**item, TRACE_FIELD: dict(stamp)} if isinstance(item, dict) else item for item in value]
    return value


def stamp_trace(
    ops: list[dict[str, Any]], traced_paths: tuple[tuple[str | int, ...], ...], stamp: dict[str, Any]
) -> list[dict[str, Any]]:
    """The ops with ``_trace`` in every object they WRITE, for each op under a tracing attach path.

    The given ops and their values are left as they were. A ``set`` (including a ``"-"`` append) and a
    keyed op carry an object or a list of them; ``set_by_key_each`` carries a ``{key: [items…]}`` fan-out.
    Non-object values — scalars, arrays of scalars, remove keys — are untouched.
    """
    stamped: list[dict[str, Any]] = []
    for op in ops:
        path = op.get("path")
        value = op.get("value")
        if isinstance(path, list) and _under_traced_path(path, traced_paths):
            if op.get("op") == "set_by_key_each" and isinstance(value, dict):
                op = {**op, "value": {key: _stamped(items, stamp) for key, items in value.items()}}
            elif op.get("op") in ("set", "set_by_key", "merge_by_key"):
                op = {**op, "value": _stamped(value, stamp)}
        stamped.append(op)
    return stamped
