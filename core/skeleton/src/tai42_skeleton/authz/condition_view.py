"""The jq library view a decision's policy conditions compose in: the account's the principal acts as."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library_provider import bound_view

from tai42_skeleton.access_control.policy import PolicyEvaluationError
from tai42_skeleton.authz.identity import acting_account

if TYPE_CHECKING:
    from tai42_skeleton.access_control.standing import Standing


@asynccontextmanager
async def bound_conditions_view(standing: Standing) -> AsyncIterator[None]:
    """Inside the block, the condition passes of ``standing`` compose in the view of the account it acts as.

    Entered once per decision, around all its passes. With no condition to evaluate no view is asked for, so a
    library that does not build refuses no unconditioned principal; for any other it raises
    :class:`~tai42_skeleton.access_control.policy.PolicyEvaluationError`.
    """
    owner_policy = standing.owner_policy
    if standing.policy.condition is None and (owner_policy is None or owner_policy.condition is None):
        yield
        return
    try:
        async with bound_view(acting_account(standing.principal, standing.owner)):
            yield
    except JqLibraryError as exc:
        raise PolicyEvaluationError(f"Policy error: {exc!s}") from exc
