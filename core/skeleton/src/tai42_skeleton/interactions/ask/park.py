"""The async park's resume binding.

Capture the resume continuation + execution identity + fingerprint +
state-context + bound thread when a park is raised.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from tai42_contract.interactions import (
    CallerAskLanding,
    CallerAskNoLanding,
    DeferredBinding,
    RunFollowUp,
    current_caller_ask_landing,
    current_run_door,
    get_resume_continuation_tool,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.presets import PresetParkStages
from tai42_contract.states import StateContext
from tai42_contract.tools import DeliveryAddress

from tai42_skeleton.authz import execution_identity
from tai42_skeleton.interactions.park_lineage import park_chain_keys
from tai42_skeleton.tools.stage_frames import capture_park_stages

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AsyncParkBinding:
    """The fields an async park's resume binding carries.

    The resume continuation tool, the execution identity + key fingerprint to
    rebind it as, the parking turn's state context, and the bound conversation
    thread (all ``None`` for a sync ask).
    """

    continuation_tool: str | None = None
    continuation_identity: str | None = None
    continuation_fingerprint: str | None = None
    continuation_state_context: StateContext | None = None
    park_thread_id: str | None = None
    # The RUN's delivery identity and out-of-band address, read from the ambient
    # run-delivery context the outermost ``tool_call_frame`` bound. The run_delivery_id
    # is always present for a parkable run (the persist raises without one); the address
    # is ``None`` for a receiver-less run. Both are stored verbatim on the request.
    run_delivery_id: str | None = None
    delivery: DeliveryAddress | None = None
    # The caller-ask landing the DOOR declared around the run, never a holder's, captured so the resume
    # re-establishes it. ``None`` when no door declared one.
    caller_ask_landing: CallerAskLanding | None = None
    # The state binding of the door that started the run, with what its updates read, so they apply
    # once at the run's real terminal instead of being dropped on the pause. ``None`` when the run
    # carried no state binding.
    deferred_binding: DeferredBinding | None = None
    # The chain keys of the chained calls the parking run is nested under, outermost first: the
    # lineage of the interaction the platform is driving (a re-park inherits it), then every key of
    # the ambient chained dispatches not already in it. Empty for a run nested under no chained call.
    chain_keys: tuple[str, ...] = ()
    # The output stages of the preset dispatches the park sits under, by where each preset's result
    # reappears after the resume. ``None`` when the park sits under no preset stage.
    deferred_output_stages: PresetParkStages | None = None
    # The records the parking run is dispatched under, and what follows its own end.
    record_frames: tuple[RecordFrame, ...] = ()
    follow_up: RunFollowUp | None = None


def resolve_async_continuation(to: Literal["user", "caller"] = "user") -> AsyncParkBinding:
    """Resolve the async park's resume binding, raising loudly when a driver/identity is missing.

    Captures the resume tool + execution identity + fingerprint + state-context +
    bound thread, and the RUN's delivery identity + address. An async ask with no bound
    driver, no identity to rebind it as, or (a platform bug) no ambient run-delivery
    identity is a failure that must fail loudly, never persist a question no answer/expiry
    could resume or deliver. A ``caller`` ask additionally requires an ambient state context
    (its outcome is subject-tracked back through the parking run's subject) AND a landing for it
    in force (the holder's where one stands, else the door's): a caller ask about to park where
    the declaration in force says NO landing (no reply/resume path) would park nowhere, so the run
    FAILS loudly (:class:`~tai42_contract.interactions.CallerAskNoLanding`) before any state is
    written — it is never a tool-level error the model could route around. The binding stores the
    door's declaration alone: a holder stands only while it waits around the run.
    """
    in_force = current_caller_ask_landing()
    if to == "caller" and in_force is not None and not in_force.can_land:
        raise CallerAskNoLanding(in_force.label)
    continuation_tool = get_resume_continuation_tool()
    if continuation_tool is None:
        raise RuntimeError("async ask requires a resuming driver (no resume_continuation_tool is bound)")
    identity = execution_identity.get_execution_identity()
    if identity is None or identity.user_id is None:
        raise RuntimeError("async ask requires a bound execution identity to rebind the continuation as")
    # Stashed alongside the identity so the answer/expiry path rebinds the continuation
    # under the SAME fire authority the ask ran under; gate-off fires carry no
    # fingerprint, recorded as "" (the bind ignores it there).
    continuation_fingerprint = identity.key_fingerprint or ""
    # The run's door, read inside the parking turn, so the resume goes on under it. A parkable run ALWAYS started
    # through the frame that mints its delivery identity, so a missing door is a platform bug: raise, never persist
    # a park the delivery chokepoint could not key.
    door = current_run_door()
    if door is None:
        raise RuntimeError("async ask parked with no ambient run_delivery_id (the run started outside a call frame)")
    continuation_state_context = door.state_context
    if to == "caller" and continuation_state_context is None:
        # A caller ask's outcome is handed back through the parking run's subject, read
        # from the ambient state context; with none there is no subject to track it on.
        raise RuntimeError("a caller ask (to='caller') requires an ambient state context")
    # The run's conversation thread (its door context's), so this park joins its thread's reverse
    # index and a thread delete can cancel it. ``None`` where the run's door holds no thread.
    park_thread_id = continuation_state_context.thread if continuation_state_context is not None else None
    chain_keys = park_chain_keys()
    return AsyncParkBinding(
        chain_keys=chain_keys,
        deferred_output_stages=capture_park_stages(chain_keys),
        continuation_tool=continuation_tool,
        continuation_identity=identity.user_id,
        continuation_fingerprint=continuation_fingerprint,
        continuation_state_context=continuation_state_context,
        park_thread_id=park_thread_id,
        run_delivery_id=door.run_delivery_id,
        delivery=door.delivery,
        caller_ask_landing=door.caller_ask_landing,
        deferred_binding=door.deferred_binding,
        record_frames=door.record_frames,
        follow_up=door.follow_up,
    )
