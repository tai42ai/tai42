"""The proof of a built jq library: once per library text and jq engine across the fleet.

Every door that proves a library proves it here. The fleet remembers the proof id of the last library that passed
(:data:`PROOF_VALUE_NAME`, a value on the bus), and a library whose id is the remembered one is not compiled again.
One proof runs at a time across the fleet, under the fleet lock :data:`PROOF_LOCK_NAME`.

Lock order: the library write lock (fleet, ``bus.exclusive("jq-library")``) is outer; the proof lock
(``jq-library:proof``) is taken inside it by a writer's candidate, and alone by a holder's load. The proof lock is
held only while a library compiles and its id is remembered, so nothing holding it waits on another lock. A wait for
it past ``TAI_BUS_LOCK_WAIT_SECONDS`` raises :class:`~tai42_skeleton.utils.redis_lease.LeaseWaitExpiredError`.
"""

from __future__ import annotations

from typing import Final

from tai42_kit.utils.data.jq_library import JqLibrary, library_proof_id, verify_library

from tai42_skeleton.app.bus import WorkerBus
from tai42_skeleton.jq_library.places import LIBRARY_DIR_ID

__all__ = ["PROOF_LOCK_NAME", "PROOF_VALUE_NAME", "ensure_proven"]

PROOF_LOCK_NAME: Final = f"{LIBRARY_DIR_ID}:proof"
"""The fleet lock one proof holds."""

PROOF_VALUE_NAME: Final = f"{LIBRARY_DIR_ID}:proof"
"""The bus value holding the proof id of the last library that passed its proof."""


async def ensure_proven(library: JqLibrary, bus: WorkerBus) -> None:
    """Prove ``library`` on ``bus``'s fleet unless the fleet already proved this text under this jq engine.

    When the remembered proof id is not ``library``'s, the proof takes :data:`PROOF_LOCK_NAME`, reads the memory
    again (another worker may have proved it meanwhile), and only then compiles the library and remembers its id.
    A refusal (:class:`~tai42_kit.utils.data.jq_errors.JqLibraryError`) and a proof that ran out of budget
    (:class:`~tai42_kit.utils.data.jq_errors.JqLibraryProofTimeoutError`) propagate as they are and remember
    nothing.
    """
    proof = library_proof_id(library)
    if await bus.shared_value(PROOF_VALUE_NAME) == proof:
        return
    async with bus.exclusive(PROOF_LOCK_NAME):
        if await bus.shared_value(PROOF_VALUE_NAME) == proof:
            return
        await verify_library(library)
        await bus.share_value(PROOF_VALUE_NAME, proof)
