"""Coordinated staged-registration lifecycle for every per-generation global.

An epoch build stages each code-populated global — the connector, connect-ask step, connection
steps, agent-kind, page-kind, identity, accounts, door, schedule store and operation registries,
plus the monitoring backend, the Studio plugin registry and the route registry's ``/api`` shape index —
into a fresh generation off to the side, and promotes them ALL TOGETHER only if the build succeeds.
A failed build drops every staged generation untouched, so the live epoch keeps serving
against a complete, unmutated set of globals.

The identity, accounts, door and schedule store registries live in the kit, where plugins
register into them without an app handle; every one of these globals stands on the kit's staged-generation
primitives, and this skeleton helper is the ONE place their staging is driven in
lockstep. ``begin`` runs after ``reset_all_settings`` in the build+swap primitive;
``commit`` runs in the no-await swap stretch; ``abort`` runs on the failure branch. The
order within each phase is immaterial — each global's promotion is an independent atomic
reference assignment.
"""

from __future__ import annotations

from typing import Protocol

from tai42_kit.access_control import registry as identity_registry
from tai42_kit.accounts import registry as accounts_registry
from tai42_kit.backend import stored_schedules as schedule_store_registry
from tai42_kit.doors import registry as door_registry

from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.connectors import connect_ask_steps, connection_steps
from tai42_skeleton.connectors.providers import registry as connector_registry
from tai42_skeleton.monitoring import registry as monitoring_registry
from tai42_skeleton.operations.registry import operation_registry
from tai42_skeleton.plugins import registry as studio_registry
from tai42_skeleton.publications import kinds as page_kinds
from tai42_skeleton.sessions import kind_registry


class _StagedGlobal(Protocol):
    def begin_staging(self) -> None: ...

    def commit_staging(self) -> None: ...

    def abort_staging(self) -> None: ...


_STAGED_GLOBALS: tuple[_StagedGlobal, ...] = (
    connector_registry,
    connect_ask_steps,
    connection_steps,
    kind_registry,
    page_kinds,
    identity_registry,
    accounts_registry,
    door_registry,
    schedule_store_registry,
    operation_registry,
    monitoring_registry,
    studio_registry,
    route_registry,
)


def begin_staging_all() -> None:
    """Open a fresh staged generation for every per-generation global.

    Each committed generation serving the live epoch is left untouched.
    """
    for each in _STAGED_GLOBALS:
        each.begin_staging()


def commit_staging_all() -> None:
    """Promote every staged generation to committed — one atomic reference assignment each.

    Runs in the primitive's no-await swap stretch, so the whole set flips before any request
    can observe a mix of generations.
    """
    for each in _STAGED_GLOBALS:
        each.commit_staging()


def abort_staging_all() -> None:
    """Drop every staged generation on a failed build.

    No committed global is touched, so the live epoch keeps serving exactly what it served
    before.
    """
    for each in _STAGED_GLOBALS:
        each.abort_staging()
