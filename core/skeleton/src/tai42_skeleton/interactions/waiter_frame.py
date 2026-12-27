"""The frame a waiting run goes on in: its own door's, never that of the drive that wakes it."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager

from tai42_contract.interactions import (
    RunDoor,
    RunIdentityUnboundError,
    deferred_binding_scope,
    reset_drive_redelivery,
    restore_caller_ask_landing,
    set_drive_redelivery,
)
from tai42_contract.states import StateContext
from tai42_contract.tools import RunDelivery, run_delivery

from tai42_skeleton.authz.execution import IdentityBindError, bind_execution_identity, execution_identity_scope
from tai42_skeleton.interactions.continuation_frame import CONTINUATION_DOOR, continuation_frame, continuation_state
from tai42_skeleton.interactions.waiter_doors import waiter_door
from tai42_skeleton.states.context import state_context

__all__ = ["door_frame", "waiter_frame"]


@asynccontextmanager
async def waiter_frame(chain_key: str, *, unbound: bool = False) -> AsyncIterator[None]:
    """Go on inside as the run that waits under ``chain_key``, under the door the platform holds for it.

    Raises:
        RunIdentityUnboundError: As :func:`door_frame`.
    """
    async with door_frame(await waiter_door(chain_key), unbound=unbound):
        yield


@asynccontextmanager
async def door_frame(door: RunDoor | None, *, unbound: bool = False) -> AsyncIterator[None]:
    """Go on inside as the run started at ``door``.

    Nobody inside waits inline for what it comes to, so a drive inside reads that the platform redelivers it. With no
    door, nothing of the surrounding run is in force in its place: the run goes on under a delivery id of its own, with
    no address. A run with no door, or whose door names no identity, is refused as one that names no key; with access
    control off it goes on as the deployment.

    ``unbound`` leaves the run's identity unbound, for a run whose identity was refused to be ended: nothing starts as
    it inside.

    Raises:
        RunIdentityUnboundError: The run's identity cannot be bound; the body is never entered.
    """
    redelivery = set_drive_redelivery(True)
    try:
        async with AsyncExitStack() as run:
            try:
                await run.enter_async_context(_about(door) if unbound else _as_the_run_of(door))
            except IdentityBindError as refusal:
                raise RunIdentityUnboundError(str(refusal)) from refusal
            with (
                run_delivery(
                    RunDelivery(str(uuid.uuid4()), None)
                    if door is None
                    else RunDelivery(door.run_delivery_id, door.delivery)
                ),
                deferred_binding_scope(None if door is None else door.deferred_binding),
                restore_caller_ask_landing(None if door is None else door.caller_ask_landing),
            ):
                yield
    finally:
        reset_drive_redelivery(redelivery)


def _as_the_run_of(door: RunDoor | None) -> AbstractAsyncContextManager[None]:
    """The ``continuation`` door's deposit for the run of ``door``: its identity and whom it is about."""
    if door is None or door.identity is None:
        return _naming_no_key(door)
    return continuation_frame(door.identity, door.fingerprint, door.state_context)


@asynccontextmanager
async def _naming_no_key(door: RunDoor | None) -> AsyncIterator[None]:
    """The ``continuation`` door's deposit for a run that names no key: refused, but with access control off."""
    async with bind_execution_identity(None, bound_fingerprint=None, door=CONTINUATION_DOOR.name, owner=None):
        with state_context(_state_of(door)):
            yield


@asynccontextmanager
async def _about(door: RunDoor | None) -> AsyncIterator[None]:
    """Whom the run of ``door`` is about, under no identity."""
    with execution_identity_scope(None), state_context(_state_of(door)):
        yield


def _state_of(door: RunDoor | None) -> StateContext:
    """The context the run of ``door`` goes on under; one about nobody where there is no door."""
    return continuation_state(None if door is None else door.state_context)
