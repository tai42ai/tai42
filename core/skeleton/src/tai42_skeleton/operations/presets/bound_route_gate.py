"""The bound-route gate of the preset version writes.

A save or a rollback is refused with a 409 when the version it would make active leaves a
conversation route bound to the preset, to a preset that composes it, or to an extension branch of
either, unable to bind.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import NamedTuple

from tai42_contract.presets import PresetBody

from tai42_skeleton.app import instance
from tai42_skeleton.conversations.target_validators import active_target_candidate_body, target_bind_refusal_lines
from tai42_skeleton.operations.caller_view import NamedRecord, caller_view
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.reference_graph import composing_closure, routes_bound_to
from tai42_skeleton.presets.candidate_scope import candidate_bodies
from tai42_skeleton.tools.binding.branch import added_branch_names, branch_names
from tai42_skeleton.tools.holder_kinds import CONVERSATION_ROUTE, PRESET

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SaveWrite:
    """A save: the body judged is the new version the save appends."""

    def refusal_opening(self, name: str) -> str:
        """The refusal's opening: the write refused, then the version that would break the routes."""
        return f"preset {name!r} cannot be saved — the new version"

    @property
    def judged(self) -> str:
        """How a refusal line names the version judged."""
        return "the new version"


@dataclass(frozen=True)
class RollbackWrite:
    """A rollback: the body judged is the existing ``version`` the active pointer moves to."""

    version: int

    def refusal_opening(self, name: str) -> str:
        """The refusal's opening: the write refused, then the version that would break the routes."""
        return f"preset {name!r} cannot be rolled back to version {self.version} — that version"

    @property
    def judged(self) -> str:
        """How a refusal line names the version judged."""
        return f"version {self.version}"


PresetWrite = SaveWrite | RollbackWrite


async def _presets_by_target(name: str, active: PresetBody) -> dict[str, str]:
    """The preset behind each target whose routes a write of ``name`` can break, keyed by the target's tool name.

    The targets are ``name`` and every preset that transitively composes it, each with its extension branches.
    """
    presets = dict.fromkeys((name, *branch_names(name, active.extensions)), name)
    for composer in await composing_closure(name):
        presets |= dict.fromkeys((composer, *instance.app.tools.branches_of(composer)), composer)
    return presets


def _bound_to(target: str, preset: str) -> str:
    """How a refusal line names a route's target: its preset, or the branch of it."""
    return f"preset {preset!r}" if target == preset else f"branch {target!r} of preset {preset!r}"


async def assert_bound_routes_still_bind(
    name: str, candidate_body: PresetBody, write: PresetWrite, *, active: PresetBody
) -> None:
    """Refuse a preset write whose version would break a conversation route bound to it or a composer.

    Re-runs the route bind check of every route bound to ``name`` AND every route bound to a preset that
    transitively composes ``name`` (:func:`composing_closure`), an extension branch counting as its
    preset, against ``candidate_body`` — the version ``write`` would make active, before it does: a
    write that would leave a bound route unable to bind is a 409 that commits nothing, naming the write
    and, as far as the caller may read them, each route and the preset it is bound to (:func:`_refusal`).
    A route bound to a branch of ``name`` that ``active``, the version replaced, has and the judged one
    drops cannot bind.

    For a route bound directly to ``name`` the candidate IS ``candidate_body``, and every refusal line
    counts. For a route bound to a composer the candidate is the composer's own (unchanged) active body,
    while the changed ``name`` is made visible to the composer's composed-preset resolution through the
    candidate scope — so a composer the judged version breaks (its target can now ask with no
    reply/resume path, or reads a state nothing binds) is refused too. A composer route that yields
    lines is checked again outside the scope (the active state before the write): only lines the judged
    version introduces count against the write; lines already present there are logged at WARNING and
    refuse nothing. The scope is cleared on exit so the candidate never leaks into the commit.
    """
    presets = await _presets_by_target(name, active)
    routes = await routes_bound_to(set(presets))
    if not routes:
        return

    dropped = added_branch_names(name, active.extensions, candidate_body.extensions)
    lines_with_candidate: dict[str, list[str]] = {}
    with candidate_bodies({name: candidate_body}):
        for route_name, route in sorted(routes.items()):
            if route.target_name in dropped:
                continue
            if presets[route.target_name] == name:
                candidate = candidate_body
            else:
                candidate = await active_target_candidate_body(route.target_kind, route.target_name)
            lines = await target_bind_refusal_lines(route, candidate)
            if lines:
                lines_with_candidate[route_name] = lines

    broken = [
        _BrokenRoute(
            route_name,
            name,
            f"route {route_name!r}, bound to {_bound_to(route.target_name, name)}: {write.judged} has no such branch",
        )
        for route_name, route in sorted(routes.items())
        if route.target_name in dropped
    ]
    for route_name, lines in lines_with_candidate.items():
        route = routes[route_name]
        preset = presets[route.target_name]
        bound_to = _bound_to(route.target_name, preset)
        if preset == name:
            line = f"route {route_name!r}, bound to {bound_to}: {write.judged} cannot bind it ({'; '.join(lines)})"
            broken.append(_BrokenRoute(route_name, name, line))
            continue
        before = await target_bind_refusal_lines(
            route, await active_target_candidate_body(route.target_kind, route.target_name)
        )
        line = _composer_route_line(route_name, bound_to, name, write, lines, before)
        if line is not None:
            broken.append(_BrokenRoute(route_name, preset, line))
    if broken:
        raise await _refusal(f"{write.refusal_opening(name)} would leave conversation route(s) unable to bind", broken)


class _BrokenRoute(NamedTuple):
    """A route the write would break, the preset it is bound to, and the line that tells of both."""

    route: str
    preset: str
    line: str

    def records(self) -> tuple[NamedRecord, NamedRecord]:
        """The two records the line names, each under the words that count the route when the caller may not read it."""
        kind = CONVERSATION_ROUTE.kind
        return (
            NamedRecord(kind, CONVERSATION_ROUTE.tag, self.route, CONVERSATION_ROUTE.owned_kind),
            NamedRecord(f"{kind} bound to a {PRESET.kind}", PRESET.tag, self.preset, PRESET.owned_kind),
        )


async def _refusal(head: str, broken: list[_BrokenRoute]) -> ConflictError:
    """The 409 over the caller's view of ``broken``: ``head``, then the line of each route it may read whole.

    A route is read whole when the caller may read it and the preset it is bound to; the others are a
    count, and the refusal then ends with who can update them.
    """
    records = await caller_view(
        [record for route in broken for record in route.records()],
        record_of=lambda record: record,
        count_row=lambda withheld: NamedRecord(withheld.kind, withheld.tag, withheld.text, None),
    )
    read = set(records.rows)
    # Each line with the record that withholds it, ``None`` where the caller reads both.
    lines = [(route.line, next((record for record in route.records() if record not in read), None)) for route in broken]
    view = await caller_view(
        lines,
        record_of=lambda row: row[1],
        count_row=lambda withheld: (f"{withheld.kind}: {withheld.text}", None),
    )
    told = f"{head}: {'; '.join(line for line, _withheld in view.rows)}"
    if view.named < len(broken):
        told = f"{told} — {view.clearing('update those routes first')}"
    return ConflictError(told)


def _composer_route_line(
    route_name: str, bound_to: str, name: str, write: PresetWrite, lines: list[str], before: list[str]
) -> str | None:
    """The refusal line of a route ``bound_to`` a composer for the lines the judged version introduces, or ``None``.

    ``lines`` are the route's refusal lines with the judged version of ``name`` visible, ``before`` those
    of the active state. Lines present in both are logged at WARNING and refuse nothing.
    """
    already = [line for line in lines if line in before]
    introduced = [line for line in lines if line not in before]
    if already:
        logger.warning(
            "conversation route %r, bound to %s, could not bind before this write of preset %r; "
            "these lines were already present and do not refuse the write: %s",
            route_name,
            bound_to,
            name,
            "; ".join(already),
        )
    if not introduced:
        return None
    if already:
        return (
            f"route {route_name!r}, bound to {bound_to}: {write.judged} adds a reason {bound_to} "
            f"cannot bind ({'; '.join(introduced)})"
        )
    return (
        f"route {route_name!r}, bound to {bound_to}: {bound_to} would no longer bind "
        f"with {write.judged} ({'; '.join(introduced)})"
    )
