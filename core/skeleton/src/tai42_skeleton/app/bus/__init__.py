"""The worker bus — the app's one INTERNAL fleet fan-out primitive.

Every process (HTTP server or backend runtime) that shares a manifest joins one
Redis pub/sub control channel through :meth:`WorkerBus.subscribe` and keeps a TTL
presence key alive; a mutation reaches the whole fleet through the single awaited
:meth:`WorkerBus.publish`, which collects a per-worker outcome from every live
worker.

This is app-owned internal infrastructure, like the reload gate — NOT a plugin.
Nothing here is registrable, swappable, or user-selectable; there is exactly one
bus, and no manifest field chooses an implementation. A deployment with no Redis
configured runs on :meth:`WorkerBus.local`, the no-op variant.

Identity
--------
A worker is a named SLOT: ``{kind}-{n}`` (``serve-1``, ``backend-2``), the lowest
free ordinal, claimed atomically in bus Redis at subscribe time with ``SET NX`` on
the claim key and a per-name ``INCR`` generation counter. The claim carries a
per-process token (uuid4); a heartbeat renews it with a compare-token Lua script,
and the presence write follows ONLY on a successful renew. A renew miss (token
mismatch or absent key) is a LOST slot: the worker abandons the identity and
re-mints a NEW life (fresh claim + ``INCR``, possibly a different name) — a lost
slot is never resumed. Name and generation are minted once per life and immutable
for the life of the held claim; a reconnect that still holds its claim keeps them.

Namespacing
-----------
``TAI_BUS_NAMESPACE`` (default ``tai``) prefixes the control channel, every reply
channel, and every presence/slot/generation key; each sits under
``{ns}:v{major}`` (:attr:`BusSettings.key_root`), so workers of two skeleton majors on
one namespace are two fleets. Redis pub/sub is server-global (NOT
scoped by db index), so two deployments/stacks sharing one Redis MUST diverge by
namespace or they would cross-talk; a shared-Redis deployment sets a unique
namespace per stack.

Transport shape
---------------
One control channel carries every op; each op names an ephemeral reply channel for
its confirmations and stamps its ``op_id`` (the reply-channel uuid). Every op frame
carries the publisher's ``(name, generation)``; both reply frames carry the
responder's ``(name, generation)`` and the echoed ``op_id``. ``_collect`` keys the
expected set on ``(name, generation)`` and DISCARDS a reply whose generation or
op_id does not match — a worker that lost its slot but has not yet discovered it (up
to one heartbeat of detection lag) can still reply under its stale life; the
generation gate drops exactly those. The census reads the presence index
(``SMEMBERS``), then ``GET`` and ``PTTL`` on each member's presence key. Two wire
messages come back from a subscriber per op: a ``received`` ack the instant the op is
delivered and exactly one terminal ``applied``/``failed`` once the op has fully
applied. ``missing``, ``timed_out`` and ``departed`` are never wire
replies — the publisher computes them from the bus's record of each life. While it
collects, it re-reads each unanswered worker's slot claim and generation counter once
per heartbeat interval; a life whose claim is gone, or whose slot a greater generation
holds, can never answer, so it is reported ``departed`` then and no longer awaited. A
worker still holding its claim is awaited to the apply deadline, the report cut, where
``missing`` / ``timed_out`` are assigned.

That census is taken inside :meth:`WorkerBus.publish`, which for most callers is
AFTER their own local apply — so a publisher that must not lose a worker to a
presence TTL fading across a slow apply hands :meth:`WorkerBus.publish` its own
op-start census as ``expected_at_start``, and those names stay expected here. A named
target the census does not see, and that no op-start census carries, is expected at the
last generation its slot minted, so every expected worker is a known life.

Presence lifecycle
------------------
Presence is written under ``{ns}:v{major}:bus:presence:{name}`` (the namespace and the
running skeleton major, :attr:`BusSettings.key_root`) with a value carrying
``{kind, pid, generation, joined_at, beat_at, state, deployment_keys, env_readers,
drain_seconds, last_op?}`` and refreshed at ``ttl/3``. Workers of another skeleton
major write under their own root, so the census never reads their rows. The row is the
record of one process life (:mod:`~tai42_skeleton.app.bus.life`) and lives as long as
that life. It is NOT force-deleted on a reconnect: the TTL carries the row across a blip
so a reader can tell "same worker, still here on TTL" from "new life". A transport-error
or lost-slot exit leaves the keys to their TTL. A stop keeps the row through its shutdown
handlers; then, before the resources are torn down, :meth:`WorkerBus.leave_census`
deletes the row, only after the compare-token claim release succeeds (an absent/foreign
claim means the slot already belongs to a new holder, whose row must not be deleted).
The row's ``state`` is
``resyncing`` before the boot resync, ``ready`` after, and ``recycling``, with the drain
the process announced, from its departure decision or the start of its stop until the
life ends.

Fleet lock
----------
:meth:`WorkerBus.exclusive` holds a named lock one holder at a time across the fleet: a
heartbeat-refreshed Redis lease under ``{ns}:v{major}:bus:lock:{name}``, or a process-wide
lock on :meth:`WorkerBus.local` (:mod:`~tai42_skeleton.app.bus.exclusive`).

Fork safety
-----------
A forked child (an rq work-horse per job, a celery prefork pool child per task)
inherits the parent's :class:`WorkerBus` object across ``os.fork()``. The bus
registers an ``os.register_at_fork`` after-in-child hook that re-derives the child's
identity to an explicit NON-MEMBER: ``{parent-name}/fork-{pid}`` generation 0, which
claims nothing, registers no presence, and can never collide with a member — so a
fleet op the child publishes is applied by the parent instead of echo-skipped as the
parent's own broadcast.
"""

from __future__ import annotations

# ``client_ctx`` is bound on this package BEFORE the mixin submodules import, so it is
# patchable at the ``tai42_skeleton.app.bus`` alias: the submodules read it through this
# package object at call time, and a ``monkeypatch.setattr`` on the alias bites the
# pooled connection every mixin opens.
from tai42_kit.clients import client_ctx

from tai42_skeleton.app.bus.exclusive import FleetLockLostError
from tai42_skeleton.app.bus.exit_latch import ExitHold, ExitRefusal
from tai42_skeleton.app.bus.models import (
    TRANSPORT_ERRORS,
    FleetResult,
    LastOp,
    LocalApplyResult,
    OpOutcome,
    SlotLostError,
    UnknownFleetTargetsError,
    WorkerIdentity,
    WorkerKind,
    WorkerResult,
    WorkerRow,
    WorkerState,
    _PresenceValue,
    presence_fresh,
)
from tai42_skeleton.app.bus.worker_bus import WorkerBus

# Present the worker bus at its public location: the class is composed in a submodule
# but its canonical identity (repr, ``gc.get_referrers`` labels, logs) is this package
# path, matching the preserved public import path.
WorkerBus.__module__ = __name__

__all__ = [
    "TRANSPORT_ERRORS",
    "ExitHold",
    "ExitRefusal",
    "FleetLockLostError",
    "FleetResult",
    "LastOp",
    "LocalApplyResult",
    "OpOutcome",
    "SlotLostError",
    "UnknownFleetTargetsError",
    "WorkerBus",
    "WorkerIdentity",
    "WorkerKind",
    "WorkerResult",
    "WorkerRow",
    "WorkerState",
    "_PresenceValue",
    "client_ctx",
    "presence_fresh",
]
