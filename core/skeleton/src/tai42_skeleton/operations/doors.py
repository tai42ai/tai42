"""The door registry's read surface: every declaration the serving generation holds."""

from __future__ import annotations

from tai42_kit.doors import declared_doors

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.response_models.doors import DoorListing


@operation(summary="List the declared doors", tags=["doors"], response_model=DoorListing)
async def list_doors() -> dict:
    """Every door the registry holds, sorted by name, each declaration whole."""
    return {"doors": [declaration.model_dump(mode="json") for declaration in declared_doors()]}
