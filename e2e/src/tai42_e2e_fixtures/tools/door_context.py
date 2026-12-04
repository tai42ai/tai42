"""Door-context probe tools: the context a door deposited, read from inside the run it started.

``e2e_door_context`` records the ambient state context's door name and thread, and the run's
acting principal and the identity it was bound as. The park pair
carries the same reading across a park: ``e2e_door_context_park`` records it and parks an async
ask whose stored resume continuation is ``e2e_door_context_resume``, which records the context
the resume runs under and returns the answer as the run's terminal.

Each RPUSHes ``{door, thread, principal, identity, pid}`` (the park adds its ``interaction_id``) onto an
``e2e:rec:door_context*`` list, so a spec reads what the real server or worker process saw. The
``model_call`` pair declares the ``model-call`` run kind and records the runs-index row it runs in
(``run``) beside the same reading: ``e2e_door_context_model_call`` directly, and
``e2e_door_context_resume_model_call`` as the resume continuation ``e2e_door_context_park_model_call``
stores.
"""

from __future__ import annotations

import json
import os
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.tools import TOOL_META_PAUSES, TOOL_META_RUN_KIND

from tai42_e2e_fixtures.tools.ask_results import parked, resumed_with
from tai42_e2e_fixtures.tools.basic import _E2eProbeRedisSettings
from tai42_e2e_fixtures.tools.driving import driving_as

# Far enough out that a driven answer always resolves the park first.
_PARK_EXPIRY_SECONDS = 3600.0


def _observed_context() -> dict[str, Any]:
    """The ambient context's door and thread (both ``None`` when no door deposited one), the run's
    acting principal and the id of the identity it was bound as (``None`` when none is bound), and
    this pid."""
    from tai42_kit.utils.state_context import current_state_context
    from tai42_skeleton.access_control.user import acting_principal, bound_identity

    context = current_state_context()
    identity = bound_identity()
    return {
        "door": None if context is None else context.door,
        "thread": None if context is None else context.thread,
        "principal": acting_principal(),
        "identity": None if identity is None else identity.user_id,
        "pid": os.getpid(),
    }


async def _record(key: str, entry: dict[str, Any]) -> None:
    from collections.abc import Awaitable
    from typing import cast

    from tai42_kit.clients import client_ctx
    from tai42_kit.clients.impl.redis import RedisClient

    async with client_ctx(RedisClient, _E2eProbeRedisSettings()) as client:
        await cast(Awaitable[int], client.rpush(f"e2e:rec:{key}", json.dumps(entry)))


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_door_context(record_key: str) -> dict:
    """Record the door name, thread and acting identity the run carries onto ``e2e:rec:door_context:{record_key}``.

    Returns the same entry it recorded, so a door that answers inline shows it too.
    """
    observed = _observed_context()
    await _record(f"door_context:{record_key}", observed)
    return observed


@tai42_app.tools.tool(tags={"e2e"}, meta={TOOL_META_PAUSES: True})
async def e2e_door_context_park(record_key: str) -> object:
    """Park an async ask, recording the context it parked under, resumed through ``e2e_door_context_resume``.

    Asks under the execution identity the door bound, the stored identity the resume rebinds.
    RPUSHes ``{door, thread, principal, identity, interaction_id, pid}`` onto
    ``e2e:rec:door_context_park:{record_key}``. Returns the ``SuspendedInteraction`` the tool seam
    stamps into the park marker.
    """
    from datetime import UTC, datetime, timedelta

    from tai42_skeleton.interactions import ask

    observed = _observed_context()
    with driving_as(continuation="e2e_door_context_resume"):
        expiry_at = datetime.now(UTC) + timedelta(seconds=_PARK_EXPIRY_SECONDS)
        suspended = parked(await ask(record_key, mode="async", expiry_at=expiry_at))
    await _record(f"door_context_park:{record_key}", {**observed, "interaction_id": suspended.interaction_id})
    return suspended


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_door_context_resume(interaction_id: str, ask_result: Any, answered_by: str) -> dict:
    """The stored resume continuation of ``e2e_door_context_park``: record the context, return the answer.

    RPUSHes ``{door, thread, principal, identity, pid}`` onto
    ``e2e:rec:door_context_resume:{interaction_id}`` and returns ``{answer}`` as the resumed run's
    terminal.
    """
    await _record(f"door_context_resume:{interaction_id}", _observed_context())
    return {"answer": resumed_with(ask_result).answer}


def _observed_run() -> str | None:
    """The runs-index row the ambient context names (``None`` outside a dispatch's scope)."""
    from tai42_kit.utils.state_context import current_state_context

    context = current_state_context()
    return None if context is None else context.run


@tai42_app.tools.tool(tags={"e2e"}, meta={TOOL_META_RUN_KIND: "model-call"})
async def e2e_door_context_model_call(record_key: str) -> dict:
    """Declare ``model-call``; record the door reading and the run's row under ``door_context_model_call:<key>``."""
    observed = {**_observed_context(), "run": _observed_run()}
    await _record(f"door_context_model_call:{record_key}", observed)
    return observed


@tai42_app.tools.tool(tags={"e2e"}, meta={TOOL_META_PAUSES: True})
async def e2e_door_context_park_model_call(record_key: str) -> object:
    """Park an async ask whose stored resume continuation is ``e2e_door_context_resume_model_call``.

    RPUSHes ``{interaction_id}`` onto ``e2e:rec:door_context_park_model_call:{record_key}``.
    """
    from datetime import UTC, datetime, timedelta

    from tai42_skeleton.interactions import ask

    with driving_as(continuation="e2e_door_context_resume_model_call"):
        expiry_at = datetime.now(UTC) + timedelta(seconds=_PARK_EXPIRY_SECONDS)
        suspended = parked(await ask(record_key, mode="async", expiry_at=expiry_at))
    await _record(f"door_context_park_model_call:{record_key}", {"interaction_id": suspended.interaction_id})
    return suspended


@tai42_app.tools.tool(tags={"e2e"}, meta={TOOL_META_RUN_KIND: "model-call"})
async def e2e_door_context_resume_model_call(interaction_id: str, ask_result: Any, answered_by: str) -> dict:
    """The model-call resume continuation: record the door reading and the run's row, return the answer.

    RPUSHes onto ``e2e:rec:door_context_resume_model_call:{interaction_id}``.
    """
    observed = {**_observed_context(), "run": _observed_run()}
    await _record(f"door_context_resume_model_call:{interaction_id}", observed)
    return {"answer": resumed_with(ask_result).answer}
