"""Redis store for the interactions capability.

Holds every key shape and the read/write operations behind one class so the
producer (the ``ask`` helper in this package) and the consumer (the API SSE
+ answer endpoint) share the exact key contract. Operations take the redis
client as an argument: each caller opens it from the interactions settings via
``client_ctx(RedisClient, settings.redis)``.

Requires Redis server >= 7.0: ``add`` sets-or-extends the group stream and
``count_key`` TTLs with ``EXPIRE ... NX`` + ``EXPIRE ... GT`` (Redis 7.0+) and
extends the pending-deadline index with ``ZADD ... GT`` (Redis 6.2+). Against an
older server these commands error loudly (a visible break, never a silent degrade).

Assumes a single-node Redis (not Redis Cluster): the phantom-purge Lua drops
per-group index members read at runtime rather than from ``KEYS`` (the number of
expired groups is variable), which a Cluster would reject as an undeclared-key
access. The interactions keys share one prefix and are not hash-tag co-located,
so single-node is the operating assumption.

Loud by contract — no swallowed errors, no silent fallback.
"""

from __future__ import annotations

from . import scripts, ttl
from .events import ADD_EVENT, ANSWERED_EVENT, REMOVED_EVENT
from .follow_ups import _StoreFollowUps
from .park_dues import _StoreParkDues
from .reads import _StoreReads
from .reaper_dues import _StoreReaperDues
from .records import (
    CONTINUATION_DROPPED,
    KILL_DROPPED,
    SETTLE_DROPPED,
    AskHead,
    ContinuationDue,
    ContinuationRetryDrop,
    KillDue,
    KillRetryDrop,
    KillTarget,
    SettleDue,
    SettleRetryDrop,
    UnreadableQuestion,
    WaitingOutcome,
)
from .serde import as_str, response_json
from .settle_dues import _StoreSettleDues
from .waiter_doors import _StoreWaiterDoors
from .waits import _StoreWaits
from .writes import AskWithdrawnError, PruneResult, _StoreWrites, park_subject_candidates
from .writes_answers import _StoreAnswerWrites
from .writes_base import CancelReply
from .writes_kills import KILL_ACT_ON_ANY, KILL_ACT_ON_PENDING, KillEnqueueResult, _StoreKillWrites
from .writes_outcomes import _StoreOutcomeWrites
from .writes_rekey import _StoreRekeyWrites


class InteractionStore(
    _StoreWrites,
    _StoreAnswerWrites,
    _StoreKillWrites,
    _StoreOutcomeWrites,
    _StoreRekeyWrites,
    _StoreWaiterDoors,
    _StoreFollowUps,
    _StoreWaits,
    _StoreParkDues,
    _StoreReads,
    _StoreReaperDues,
    _StoreSettleDues,
):
    """The interactions store: the question lifecycle, read/query/audit, owed parks and settles, reaper claims.

    Reassembled over the shared Redis key contract into the one class every ``store.<method>`` call
    site uses. The lifecycle mutations are split across cohesive write mixins (add/slot/prune,
    answers, kills, outcomes, re-keying, waiting runs' doors, follow-ups), all sharing the addressing primitives in
    ``_StoreWritesBase``.
    """


__all__ = [
    "ADD_EVENT",
    "ANSWERED_EVENT",
    "CONTINUATION_DROPPED",
    "KILL_ACT_ON_ANY",
    "KILL_ACT_ON_PENDING",
    "KILL_DROPPED",
    "REMOVED_EVENT",
    "SETTLE_DROPPED",
    "AskHead",
    "AskWithdrawnError",
    "CancelReply",
    "ContinuationDue",
    "ContinuationRetryDrop",
    "InteractionStore",
    "KillDue",
    "KillEnqueueResult",
    "KillRetryDrop",
    "KillTarget",
    "PruneResult",
    "SettleDue",
    "SettleRetryDrop",
    "UnreadableQuestion",
    "WaitingOutcome",
    "as_str",
    "park_subject_candidates",
    "response_json",
    "scripts",
    "ttl",
]
