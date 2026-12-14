"""The removal of a compute that no longer stands, met as a provider's listing reads it.

A listing removes such a compute and does not list it; the removal is logged at warning, naming
whose it was, only where this call removed it, so two listings over one compute log it once.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)


async def remove_fallen_compute(
    remove: Callable[[], Awaitable[bool]], *, owner: str, descriptor: str, why: str
) -> None:
    """Run ``remove`` — which returns whether it removed the compute — and log the removal it made.

    ``owner`` names whose compute it was, in words; ``why`` names what shows the compute no longer stands.
    """
    if await remove():
        logger.warning(
            "removed the compute %s of %s, a compute that no longer stands: %s",
            descriptor,
            owner,
            why,
        )
