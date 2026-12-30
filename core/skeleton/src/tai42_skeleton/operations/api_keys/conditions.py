"""The fail-closed jq policy-condition validator door."""

from __future__ import annotations

from typing import Any

from tai42_contract.access_control import OWNER_USER_ID_CLAIM, acting_principal
from tai42_contract.access_control.models import AccessCondition, JqAuthContext
from tai42_contract.template import TemplateRenderError
from tai42_kit.utils.data import JqProgramError, current_user_of_record
from tai42_kit.utils.data.jq_library import bound_view
from tai42_kit.utils.data.jq_util import compile_check

from tai42_skeleton.access_control.policy import ConditionVerdict, PolicyEnforcer, render_condition
from tai42_skeleton.authz.identity import acting_account
from tai42_skeleton.operations import BadRequestError, operation
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.response_models.api_keys import ConditionCheckResult

from .models import ConditionValidation


@operation(
    summary="Validate a jq policy condition",
    tags=["access-control"],
    errors=[BadRequestError],
    request_model=ConditionValidation,
    response_model=ConditionCheckResult,
)
async def validate_condition(
    condition: AccessCondition,
    sample_context: dict[str, Any] | None,
) -> dict[str, Any]:
    """Fail-closed guard: compile — and optionally sample-evaluate — a jq policy ``condition``, unpersisted.

    A syntactically broken condition raises at enforcement and DENIES the key (a
    lock-out), so authoring flows validate here before saving. The condition is
    rendered through the SAME ``render_condition`` enforcement uses, compiled with
    ``compile_check``, and — when a ``sample_context`` is supplied — decided by the SAME
    ``PolicyEnforcer.evaluate`` against a ``JqAuthContext``-shaped sample, so the
    validator's verdict is enforcement's by construction. This ONLY compiles/evaluates; it
    never writes any store. Returns ``{"ok": true, "result": <bool|null>}`` (``result`` is
    ``null`` when no sample was evaluated). The condition composes in the jq library view of the
    account the sample names, the one enforcement reads; with no sample, of the account asking.
    An AUTHOR error is a loud ``BadRequestError`` (400); a server-side fault (an
    unconfigured resource manager, a redis/storage outage rendering a stored condition
    ``id``) is NOT an author error and propagates as a loud 500.
    """
    try:
        rendered = await render_condition(condition)
        result: Any = None
        if rendered.text:
            if sample_context is None:
                async with bound_view(acting_principal()):
                    await compile_check(rendered.text)
            else:
                context = validate_body(JqAuthContext, sample_context, "sample_context")
                account = acting_account(context.sub, context.identity.get(OWNER_USER_ID_CLAIM))
                async with bound_view(account):
                    await compile_check(rendered.text)
                    # The sample result is enforcement's own verdict on the sample (ALLOW only
                    # when the jq emits exactly ``True``) — a clean ``bool | null``.
                    with current_user_of_record(account):
                        verdict = await PolicyEnforcer.evaluate(context.model_dump(), rendered)
                result = verdict is ConditionVerdict.ALLOW
        elif rendered.configured:
            # A configured condition that renders to an EMPTY string denies at
            # enforcement (fail-closed), so reporting ``ok`` would tell the author a
            # lock-out condition is safe — the exact footgun this guard exists to
            # catch. Surface it as a loud validation failure instead.
            raise BadRequestError(
                "condition renders empty, which denies at enforcement and would lock the key out; "
                "author a condition that renders to a non-empty jq expression"
            )
    except (JqProgramError, TemplateRenderError) as exc:
        # AUTHOR errors only — the jq seam's ``JqProgramError`` (the condition does not
        # compile, raised while it ran, ran past its budget, is over the compiled cache's
        # bound, or emitted nothing) and the render
        # seam's ``TemplateRenderError`` for a condition that cannot be rendered as
        # authored (a missing stored ``id`` included). Their message is the actionable feedback
        # the author needs, surfaced verbatim as a 400. Any other exception (an
        # unconfigured resource manager ``RuntimeError``, a redis/storage outage, a
        # compute-pool fault) is a server fault and propagates as a loud 500.
        raise BadRequestError(str(exc)) from exc
    return {"ok": True, "result": result}
