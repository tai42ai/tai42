"""Test-only tools for the run kind and the door admission.

One declaring ``model-call``, one declaring none, a relay, a fenced tool and a logged tool a re-drive replays; and a
model call's face, taking its ``input`` and its ``thread``, marking the turn's hand-over receipt as it writes them.
"""

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.conversations import current_hand_over_receipt
from tai42_contract.tools import TOOL_META_RUN_KIND
from tests.app._fixtures.fenced_runs import FENCED_RUNS
from tests.app._fixtures.replayed_runs import REPLAYED_RUNS


@tai42_app.tools.tool
async def plain_job(q: str) -> str:
    """Declares no run kind: a ``tool`` run."""
    return q


@tai42_app.tools.tool(meta={TOOL_META_RUN_KIND: "model-call"})
async def model_job(q: str) -> str:
    """Declares the ``model-call`` run kind."""
    return q


@tai42_app.tools.tool(meta={TOOL_META_RUN_KIND: "model-call"})
async def model_call_job(input: dict[str, Any], thread: str | None = None) -> dict[str, Any]:  # noqa: A002 the model call's face names its argument ``input``
    """A model call's face: its input and its thread, the turn's hand-over receipt marked as it writes them."""
    receipt = current_hand_over_receipt()
    if receipt is not None:
        receipt.mark()
    return {"input": input, "thread": thread}


@tai42_app.tools.tool
async def relay_job(target: str) -> Any:
    """Dispatches ``target`` nested inside its own dispatch."""
    return await tai42_app.tools.run_tool(target, {"q": "nested"})


@tai42_app.tools.tool(tier="fenced")
async def fenced_job(q: str) -> str:
    """A fenced tool: an administrator's alone."""
    FENCED_RUNS.append(q)
    return q


@tai42_app.tools.tool
async def replayed_job(q: str) -> str:
    """Declares no run kind and logs each run, so a re-drive is seen to run."""
    REPLAYED_RUNS.append(q)
    return q
