"""The removal of a compute that no longer stands, met as a provider's listing reads it.

The removal is logged at warning, naming whose compute it was, only where this call removed it, so
two listings over one compute log it once. A removal that fails is returned, never raised: the
listing goes on over the other objects and names this one with its failure.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from tai42_contract.sandbox import SandboxError

logger = logging.getLogger(__name__)


async def remove_fallen_compute(
    remove: Callable[[], Awaitable[bool]], *, owner: str, descriptor: str, why: str
) -> SandboxError | None:
    """Run ``remove`` — which returns whether it removed the compute — and log the removal it made.

    ``owner`` names whose compute it was, in words; ``why`` names what shows the compute no longer stands.
    Returns the failure of a removal that raised, noted with the compute, its owner and ``why``; ``None``
    where the compute is gone.
    """
    try:
        removed = await remove()
    except SandboxError as failure:
        failure.add_note(f"the compute {descriptor} of {owner} no longer stands: {why}")
        return failure
    if removed:
        logger.warning(
            "removed the compute %s of %s, a compute that no longer stands: %s",
            descriptor,
            owner,
            why,
        )
    return None
