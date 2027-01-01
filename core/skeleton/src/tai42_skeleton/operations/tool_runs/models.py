"""Request DTOs, status/config constants, and the run clock for tool-run operations."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, Field
from tai42_contract.states import StateSubject
from tai42_contract.tools import RetryLevel, ToolRetry

# The machine-readable code + message the tool-run OFF refusal carries when the
# store is unconfigured. Hoisted so the submit refusal reads one way.
_NOT_CONFIGURED_CODE = "tool-runs-not-configured"
_NOT_CONFIGURED_MESSAGE = "the tool-run store is not configured: set TAI_TOOL_RUNS_REDIS_URL (or TAI_DEFAULT_REDIS_URL)"

# The default cancellation reason recorded on a run cancelled by a drain — overridden
# per drain caller (epoch retire vs process shutdown) so the run's ``error`` names the
# real cause rather than always claiming a shutdown.
_DEFAULT_CANCEL_REASON = "the tool-run was cancelled before it completed"

_RUNNING = "running"
_SUCCEEDED = "succeeded"
_FAILED = "failed"
_LOST = "lost"
# A run whose tool ended on a park signal (a ``SuspendedInteraction``, a ``ResumeBuffered``
# that left sibling asks open, or a ``ResumeHandedOff``): a terminal record that did NOT succeed — the deferred answers
# are delivered out of band by the tool's own resumer, so
# recording ``succeeded`` over the unfinished run would be a lie. GENERIC: any parking tool.
_PARKED = "parked"


def _now() -> datetime:
    return datetime.now(UTC)


class ToolRunSubmission(BaseModel):
    """A background tool-run submission: the ``tool_name``, its ``arguments``, an optional subject and a retry choice.

    Mirrors the shape ``read_tool_call`` enforces at runtime.

    ``subject`` names the addressed subject the detached run's async parks index under (the
    supervisor deposits it as the run's ``StateContext``); a run whose tool never parks ignores it.
    """

    tool_name: str = Field(min_length=1, description="Registered tool name.")
    arguments: dict[str, object] = Field(default_factory=dict, description="Tool keyword arguments.")
    subject: StateSubject | None = Field(
        default=None, description="The addressed subject an async park of the detached run indexes under."
    )
    retry: ToolRetry = RetryLevel.NEVER_REACHED


class ToolRunsListQuery(BaseModel):
    """The per-tool run listing's ``?tool_name=`` query.

    ``tool_name`` is REQUIRED — a client generated without it calls the door with
    no tool to list and is answered 400. Spec metadata only — the door parses its
    query at the HTTP edge.
    """

    tool_name: str = Field(min_length=1, description="The registered tool whose recent runs to list.")
