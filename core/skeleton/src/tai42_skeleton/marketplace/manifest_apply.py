"""Mutate the persisted manifest through :class:`ConfigService` and shape the reload/fanout report.

Every manifest edit crosses the config-mutation pipeline: it validates the RESOLVED
projection of the mutated document (``!ENV`` markers materialized), persists,
reloads locally through the reload gate, and broadcasts the confirmed change on the
worker bus — so a compose the resolved schema or the backend-needs-bus invariant
rejects raises loudly inside the transaction instead of corrupting the stored
manifest, mapped here to the typed :class:`ManifestComposeError`; a boundary refusal of
the composed document maps to the typed :class:`ManifestRefusedError`. The write stage
(:func:`persist_composed`) and the convergence are separate, so a door with no serving
surface converges at the deployment's next start (:data:`Convergence`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from tai42_skeleton.app.boot_rules import translate_config_invariants
from tai42_skeleton.config.errors import ManifestSchemaError
from tai42_skeleton.config.service import ApplyResult, ConfigService, PersistedChange
from tai42_skeleton.marketplace.errors import ManifestComposeError, ManifestRefusedError


def composed_manifest_invalid(detail: str) -> ManifestComposeError:
    """The typed fault for a composed manifest the pipeline refuses."""
    return ManifestComposeError(f"the composed manifest is invalid: {detail}")


async def persist_composed(svc: ConfigService, mutator: Callable[[dict[str, Any]], None]) -> PersistedChange:
    """Persist a manifest mutation through the pipeline's write stage, mapping a composed-manifest fault to its type.

    The pipeline validates the RESOLVED projection of the mutated document (``!ENV``
    markers materialized) before it persists, so a marker on a non-string field
    (e.g. ``api_tools.expose_destructive``) validates against its resolved value —
    the marketplace does no schema validation of its own. Because the marketplace
    fully controls the composed document, a resolved-projection schema failure
    (:class:`~tai42_skeleton.config.errors.ManifestSchemaError`) OR a registered-backend-without-a-bus refusal
    (:class:`~tai42_skeleton.app.boot_rules.BackendNeedsBusError`, which the whole-fleet
    boundary would otherwise let escape untyped) is a registry-spec + local fault,
    re-raised as :class:`ManifestComposeError` so the boundary attributes it a loud
    500 rather than a bare one. A boundary refusal of the composed document (a plain
    :class:`ValueError`: a tool-extension combo whose dry-run bind refuses, named by its
    manifest path, or a dangling ``!ENV`` marker) reflects the deployment's own manifest
    state, not the registry spec, so it is re-raised as :class:`ManifestRefusedError` (a
    400) with its text kept. Each raises inside the transaction, so nothing persists. A
    resolved-secret leak (a ``ResolvedSecretError``) cannot arise here:
    the structural provides patch ingests no resolved secret value, so the pipeline's
    secret seal is a no-op.
    """
    with translate_config_invariants(composed_manifest_invalid):
        try:
            return await svc.persist_change(mutator)
        except ManifestSchemaError as exc:
            raise composed_manifest_invalid(str(exc)) from exc
        except ValueError as exc:
            raise ManifestRefusedError(str(exc)) from exc


async def apply_composed(svc: ConfigService, mutator: Callable[[dict[str, Any]], None]) -> ApplyResult:
    """Persist a manifest mutation (:func:`persist_composed`), then converge the fleet on it now."""
    return await svc.converge(await persist_composed(svc, mutator))


Convergence = Callable[[ConfigService, PersistedChange], Awaitable[ApplyResult | None]]
"""How a door converges a persisted manifest change: the fleet now, or the deployment's next start."""


async def converge_fleet(svc: ConfigService, persisted: PersistedChange) -> ApplyResult:
    """The live door's convergence: reload locally and broadcast to the fleet now."""
    return await svc.converge(persisted)


async def converge_at_next_start(svc: ConfigService, persisted: PersistedChange) -> None:
    """A host-side write converges nothing now.

    The deployment loads the persisted manifest at its next start, as the command that ran it states.
    """
