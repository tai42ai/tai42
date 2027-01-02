"""A model call's face as a conversation route's tool target: it takes its ``input`` and its ``thread``.

:func:`e2e_model_call` declares the run kind ``model-call``, so a route that targets it (or a preset over it) fills
the model call's arguments the target exposes, and marks the turn's lines handed only where the call marks the turn's
hand-over receipt. The probe records what it was handed, may be held open before or after its write so a newer message
can stop it there, then ends as ``ending`` says: answered, or failed before or after its write. A preset bakes the
probe's knobs and, to prove a saved call's own thread is kept, ``thread``. Registers at import via
``@tai42_app.tools.tool``.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Literal

from tai42_contract.app import tai42_app
from tai42_contract.conversations import current_hand_over_receipt
from tai42_contract.tools import TOOL_META_RUN_KIND

from tai42_e2e_fixtures.probe_record import push_probe_record

# Hard ceiling on a probe hold, mirroring the other sleeping probes: a mis-scripted spec can never hang the turn
# engine on this tool.
_HOLD_SECONDS_MAX = 30.0

ModelCallEnding = Literal["answer", "fail-before-write", "fail-after-write"]
ModelCallHold = Literal["none", "before-write", "after-write"]


@tai42_app.tools.tool(tags={"e2e"}, meta={TOOL_META_RUN_KIND: "model-call"})
async def e2e_model_call(
    input: dict[str, Any],  # noqa: A002 - the model call's face names its argument ``input``
    thread: str | None = None,
    key: str = "e2e-model-call",
    ending: ModelCallEnding = "answer",
    hold: ModelCallHold = "none",
    hold_seconds: float = 0.0,
) -> str:
    """Record ``{input, thread, pid}`` onto ``e2e:rec:{key}``, then write, held and ended as the knobs say.

    The write marks the turn's hand-over receipt, as a model call does once its write of the handed lines lands; every
    ending but ``fail-before-write`` makes it. ``hold`` holds the turn open ``hold_seconds`` (bounded at 30) before or
    after that write, so a newer message on a ``running: cancel`` route stops it there.
    """
    await push_probe_record(key, {"input": input, "thread": thread, "pid": os.getpid()})
    if hold == "before-write":
        await _held(hold_seconds)
    if ending == "fail-before-write":
        raise RuntimeError("e2e_model_call failed before its write")
    receipt = current_hand_over_receipt()
    if receipt is None:
        raise RuntimeError("e2e_model_call ran outside a conversation turn; no hand-over receipt was deposited")
    receipt.mark()
    if hold == "after-write":
        await _held(hold_seconds)
    if ending == "fail-after-write":
        raise RuntimeError("e2e_model_call failed after its write")
    return f"model call answered: {input.get('text')}"


async def _held(seconds: float) -> None:
    await asyncio.sleep(min(seconds, _HOLD_SECONDS_MAX))  # noqa: TID251 - the turn stays open for a later message to meet


__all__ = ["ModelCallEnding", "ModelCallHold", "e2e_model_call"]
