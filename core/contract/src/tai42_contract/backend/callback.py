"""Contract schema for a backend task's follow-up callback."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from tai42_contract.template import (
    EXPRESSION_ANNOTATION_KEY,
    ConditionMixin,
    ExprMixin,
    TemplatedText,
    expression_annotation,
)
from tai42_contract.tools.retry import RetryLevel, ToolRetry


class CallbackSchema(ConditionMixin, ExprMixin):
    """A backend task's follow-up: an optional guard ``condition`` and a follow-up tool kwargs ``expr``."""

    # Optional: with no ``tool`` the backend runs the rendered ``expr`` directly.
    tool: str = ""

    # The follow-up tool's own choice, apart from the one the followed job was made at.
    retry: ToolRetry = RetryLevel.NEVER_REACHED

    # The reserved fire kwargs a callback job carries so its follow-up tool re-establishes the door
    # subject and firing identity of the run it follows (the ``backend_schedule_*`` subject/identity
    # pair). The callback runs as a SEPARATE job that otherwise receives only the previous job's
    # id/result and this spec, so the pair rides here or it is lost; empty when the followed job
    # forwarded no door context, in which case the callback runs as a plain follow-up.
    carried_kwargs: dict[str, Any] = Field(default_factory=dict)

    # The mixins' generic jq annotations, refined with this surface's facts. BOTH
    # expressions evaluate over the finished backend task's raw tool result — an
    # untyped document (a tool may return any JSON shape), hence ``keys=[]`` and
    # the free-form ``{}`` sample. The runtime facts mirrored here live in the
    # kit-side ``callback_execution``: a falsy condition output skips the
    # callback; the expr output is handed to the follow-up tool as its kwargs,
    # and an empty expression — or a jq pipeline that produces no output —
    # deliberately yields ``{}`` rather than an error.
    condition: Annotated[
        TemplatedText | None,
        Field(
            json_schema_extra={
                EXPRESSION_ANNOTATION_KEY: expression_annotation(
                    label="condition",
                    blurb="the backend task's tool result",
                    keys=[],
                    returns="truthy to run the callback",
                    sample={},
                )
            }
        ),
    ] = None
    expr: Annotated[
        TemplatedText | None,
        Field(
            json_schema_extra={
                EXPRESSION_ANNOTATION_KEY: expression_annotation(
                    label="expression",
                    blurb="the backend task's tool result",
                    keys=[],
                    returns="an object — the follow-up tool's kwargs",
                    caveats=[
                        "an empty expression, or a jq pipeline producing no output, "
                        "yields {} (the follow-up tool runs with empty kwargs) — not an error"
                    ],
                    sample={},
                )
            }
        ),
    ] = None
