"""A fixture tool that returns the async-park sentinel, for the dispatch-path
preservation of a ``SuspendedInteraction`` through a preset (``TransformedTool``)."""

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    ResumeBuffered,
    ResumeHandedOff,
    RunEnd,
    SuspendedInteraction,
    get_resume_continuation_tool,
)
from tai42_contract.presets import PresetInputSchemaSupport
from tai42_contract.secrets import SecretValue
from tai42_contract.tools import TOOL_META_PAUSES


@tai42_app.tools.tool(meta={TOOL_META_PAUSES: True})
def make_suspend() -> SuspendedInteraction:
    """Return an async-park sentinel."""
    # Stamp the resume owner the real platform ask does (the bound resume continuation), so the
    # fixture sentinel is faithful to what an async ask mints.
    return SuspendedInteraction(interaction_id="i-preset", resume_owner=get_resume_continuation_tool())


@tai42_app.tools.tool(meta={TOOL_META_PAUSES: True})
def make_buffered() -> ResumeBuffered:
    """Return a ``ResumeBuffered`` partial — the non-terminal a resume of one sibling produces."""
    return ResumeBuffered(remaining_ids=["r1", "r2"])


@tai42_app.tools.tool(meta={TOOL_META_PAUSES: True})
def make_handed_off() -> ResumeHandedOff:
    """Return a ``ResumeHandedOff`` — a resume whose run's end is another's to deliver."""
    return ResumeHandedOff()


@tai42_app.tools.tool
def make_run_end() -> Any:
    """Return the end of a run other than the one answered, a wrapped secret in its result."""
    return RunEnd(run_delivery_id="rd-2", result={"token": SecretValue("s3cret"), "n": 1})


@tai42_app.tools.tool(meta={TOOL_META_PAUSES: True})
def make_suspend_payload(payload: dict) -> SuspendedInteraction:
    """Accept a routed input-schema payload, then return an async-park sentinel."""
    return SuspendedInteraction(interaction_id="i-preset", resume_owner=get_resume_continuation_tool())


@tai42_app.tools.tool
def echo_payload(payload: dict) -> dict:
    """Accept a routed input-schema payload and return a conforming answer object."""
    return {"answer": "ok"}


@tai42_app.tools.tool
def relay_payload(payload: dict) -> dict:
    """Return the routed input-schema payload it is handed, whatever its shape (a tool that cannot pause)."""
    return payload


# An input_schema preset routes the caller's validated object into ``payload_arg``;
# declare the support so the fixture bases accept one.
tai42_app.presets.register_input_schema_support("make_suspend_payload", PresetInputSchemaSupport(payload_arg="payload"))
tai42_app.presets.register_input_schema_support("echo_payload", PresetInputSchemaSupport(payload_arg="payload"))
tai42_app.presets.register_input_schema_support("relay_payload", PresetInputSchemaSupport(payload_arg="payload"))
