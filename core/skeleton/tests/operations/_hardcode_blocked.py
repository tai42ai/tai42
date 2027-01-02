"""Whether an operation is kept off the tool surface whatever the curation asks."""

from __future__ import annotations

from tai42_contract.manifest import ApiToolsConfig

from tai42_skeleton.operations import OperationRegistry
from tai42_skeleton.operations.projection import curated_operation
from tai42_skeleton.operations.registry import OperationMetadata


def hardcode_blocked(op: OperationMetadata, registry: OperationRegistry) -> bool:
    """Whether ``op`` stays off the surface of a curation that includes it by name."""
    curated = curated_operation(op.face_name, ApiToolsConfig(include=[op.face_name]), registry)
    assert curated is not None, f"{op.name} is no committed operation"
    return curated.kept_out is not None
