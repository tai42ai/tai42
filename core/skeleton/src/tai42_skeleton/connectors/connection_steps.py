"""The connection steps the connectors' plugins registered, by connector id.

A plugin registers its connector's steps at import, so every boot and reload registers them again:
an epoch build stages them into a fresh generation promoted with the build, and a start clears the
generation it registers into.
"""

from __future__ import annotations

from tai42_contract.connectors.steps import ConnectionSteps, ExchangeStep
from tai42_kit.registry import StagedGeneration

from tai42_skeleton.connectors.providers.registry import get_connector_staged

_GENERATION: StagedGeneration[dict[str, ConnectionSteps]] = StagedGeneration(dict)

_NO_STEPS = ConnectionSteps()


class MissingExchangeStepError(ValueError):
    """An ``external`` way of a connector whose plugin registered no ``exchange`` step."""

    def __init__(self, connector_id: str) -> None:
        """Refuse the connector ``connector_id``."""
        super().__init__(f"connector {connector_id}: an external way needs an exchange step")


def register_connection_steps(connector_id: str, steps: ConnectionSteps) -> None:
    """Register ``steps`` for the connector ``connector_id`` in the write-target generation.

    A second registration for a connector, and steps with no ``exchange`` for one with an
    ``external`` way, are refused.
    """
    target = _GENERATION.write_target()
    if connector_id in target:
        raise ValueError(f"the connection steps of connector {connector_id!r} are already registered")
    if steps.exchange is None and _has_external_way(connector_id):
        raise MissingExchangeStepError(connector_id)
    target[connector_id] = steps


def _has_external_way(connector_id: str) -> bool:
    try:
        descriptor = get_connector_staged(connector_id).descriptor
    except KeyError:
        return False
    return any(way.credential.kind == "external" for way in descriptor.ways)


def connection_steps(connector_id: str) -> ConnectionSteps:
    """The COMMITTED generation's steps of ``connector_id``; each absent where its plugin registered none."""
    return _GENERATION.committed().get(connector_id, _NO_STEPS)


def exchange_step(connector_id: str) -> ExchangeStep:
    """The ``exchange`` step an ``external`` way of ``connector_id`` completes with; its absence raises."""
    exchange = connection_steps(connector_id).exchange
    if exchange is None:
        raise MissingExchangeStepError(connector_id)
    return exchange


def reset_registry() -> None:
    """Clear the write-target generation (the staged one while a build stages, else the committed one)."""
    _GENERATION.write_target().clear()


#: Runs its block on no registered steps and no staging; on exit those of entry are back.
registrations_fresh = _GENERATION.fresh


#: The staged generation an epoch build registers into: opened, promoted, or dropped on a failed build.
begin_staging = _GENERATION.begin
commit_staging = _GENERATION.commit
abort_staging = _GENERATION.abort
