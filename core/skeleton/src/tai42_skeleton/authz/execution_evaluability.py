"""The token-free-evaluability check for a background fire's policy conditions.

A fire presents no credential, so its jq context carries only the identity claim readable
from the store. A key's condition — and, when the key is owned, its OWNER's, enforced as a
second pass — must not depend on any other one. These assert that early, at the bind door;
the authoritative assertion still runs at the fire, on the text rendered then.
"""

from __future__ import annotations

from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.template import TemplateRenderError
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library_provider import bound_view

from tai42_skeleton.access_control.policy import render_condition
from tai42_skeleton.access_control.standing import Standing
from tai42_skeleton.authz.identity import acting_account
from tai42_skeleton.authz.token_free import TokenFreeConditionError, assert_token_free_evaluable


class ExecutionConditionError(TokenFreeConditionError):
    """A named principal's stored policy condition cannot be evaluated by a tokenless background execution.

    The one refusal type :func:`assert_runs_as_evaluable` and
    :class:`~tai42_skeleton.authz.execution.RunsAsScan` raise. The message quotes a bounded excerpt of the
    RAW jq condition, which is store-secret; ``principal`` is a separate field so
    a door answering an untrusted caller can log the
    diagnostic and answer with the principal alone.
    """

    def __init__(self, message: str, *, principal: str) -> None:
        """Build the refusal with ``message`` and the offending ``principal``."""
        super().__init__(message)
        self.principal = principal


async def _assert_condition_evaluable(policy: AccessPolicy, *, principal: str, account: str) -> None:
    """Assert that ``policy``'s condition, rendered, can be evaluated by a tokenless background execution.

    Rendered with the identical render enforcement runs, since that text — not the stored
    template reference — is what a fire evaluates. A render failure is a loud refusal,
    NEVER read as "no condition": it would hide the very identity references being scanned
    for. The text composes in the jq library view of ``account``, the one the key acts as. Only
    author-fixable failures become :class:`ExecutionConditionError`; an infrastructure fault
    propagates as itself.
    """
    if policy.condition is None:
        # Nothing configured, so nothing to scan. A PRESENT-but-empty condition is NOT this
        # case — it is configured and still goes through the render.
        return
    try:
        condition = (await render_condition(policy.condition)).text
    except TemplateRenderError as exc:
        raise ExecutionConditionError(
            f"the policy condition of {principal!r} does not render ({exc}), so it cannot be shown evaluable "
            "for a background execution; repair the condition before setting this key as runs_as",
            principal=principal,
        ) from exc
    if not condition:
        return
    try:
        async with bound_view(account):
            await assert_token_free_evaluable(condition)
    except (TokenFreeConditionError, JqLibraryError) as exc:
        raise ExecutionConditionError(
            f"the policy condition of {principal!r} is unusable at a fire: {exc}", principal=principal
        ) from exc


async def assert_runs_as_evaluable(standing: Standing) -> None:
    """Assert that a record naming the key ``standing`` resolved can actually fire under it.

    A fire presents no credential, so its jq context carries only the identity claim
    readable from the store. The key's condition — and, when the key is owned, its
    OWNER's condition, which is enforced as a second pass — must not depend on any
    other one. Raises :class:`ExecutionConditionError` naming the offending reference —
    and the principal it belongs to — otherwise; each write surface maps that to its own
    typed refusal.

    ``standing`` is the key's, resolved by the authority assertion that must run first, so
    both conditions are the ones its single store version read and the owner is the one the
    key's stored policy names.

    Early rejection only — the authoritative assertion runs at the fire, on the text
    rendered then. Callers must already have established that access control is enabled;
    this does not check.
    """
    account = acting_account(standing.principal, standing.owner)
    await _assert_condition_evaluable(standing.policy, principal=standing.principal, account=account)
    if standing.owner is not None and standing.owner_policy is not None:
        await _assert_condition_evaluable(standing.owner_policy, principal=standing.owner, account=account)
