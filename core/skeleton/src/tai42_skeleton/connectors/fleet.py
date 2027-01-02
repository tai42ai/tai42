"""The fleet act of a connector's change: every worker reads the connector again and mounts or unmounts its servers."""

from __future__ import annotations

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.models import FleetResult
from tai42_skeleton.app.bus.ops import ConnectorChanged
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.operations._broadcast import broadcast


async def remount_on_every_worker(connector_id: str) -> FleetResult:
    """Re-mount the connector ``connector_id`` here and on every other worker, once its change has committed.

    The siblings are asked even when this worker's own re-mount fails, and that failure then raises
    :class:`~tai42_skeleton.operations._broadcast.FleetBroadcastError`. Answers the fleet's report.
    """
    report = await broadcast(
        ConnectorChanged(op="connector_changed", connector_id=connector_id),
        None,
        lambda: reload_gate.run(lambda: instance.app._remount_connector(connector_id), reimports=False),
        publish_on_local_failure=(Exception,),
    )
    return FleetResult.model_validate(report)


__all__ = ["remount_on_every_worker"]
