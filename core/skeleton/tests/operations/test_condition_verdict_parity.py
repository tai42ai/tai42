"""The condition validator and the enforcer reach the same verdict on every shape of condition.

The validator's sample evaluation and the enforcer both decide through
``PolicyEnforcer.evaluate`` over one ``render_condition``, so a condition the author is told
admits the sample is exactly one enforcement admits, and one it refuses is refused.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from starlette.authentication import AuthenticationError
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText
from tai42_kit.utils.data.jq_library_provider import bound_view

from tai42_skeleton.access_control.policy import (
    ConditionVerdict,
    PolicyEnforcer,
    PolicyEvaluationError,
    render_condition,
)
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.operations.api_keys.conditions import validate_condition
from tai42_skeleton.operations.errors import BadRequestError

from .._fakes.jq_owner_views import serve_broken_library, serve_owner_views
from .._fakes.template_renderer import FakeTemplateRenderer

_SAMPLE: dict[str, Any] = {
    "sub": "u1",
    "scopes": ["a"],
    "identity": {},
    "policy": {"limit": 3},
    "context": {},
    "request": {"method": "GET", "path": "/api/x"},
    "system": {"time": 0},
}


class _Storage:
    resource_manager = FakeTemplateRenderer()


class _App:
    storage = _Storage()


@pytest.fixture(autouse=True)
def _renderer() -> Iterator[None]:
    with tai42_app.bound(_App()):
        yield


async def _enforced(condition: TemplatedText | None) -> str:
    """``allow`` / ``deny`` / ``error`` as enforcement answers on the sample."""
    enforcer = PolicyEnforcer(AccessControlSettings())
    try:
        async with bound_view(_SAMPLE["sub"]):
            await enforcer.enforce(_SAMPLE, await render_condition(condition))
    except PolicyEvaluationError:
        return "error"
    except AuthenticationError:
        return "deny"
    return "allow"


async def _validated(condition: TemplatedText | None) -> str:
    """``allow`` / ``deny`` / ``error`` as the validator answers on the sample."""
    payload = condition.model_dump() if condition is not None else None
    try:
        result = await validate_condition(
            condition=TemplatedText.model_validate(payload) if payload is not None else None,
            sample_context=_SAMPLE,
        )
    except BadRequestError:
        return "error"
    if result["result"] is None or result["result"] is True:
        return "allow"
    return "deny"


@pytest.mark.parametrize(
    ("condition", "verdict", "enforced", "validated"),
    [
        (None, ConditionVerdict.ALLOW, "allow", "allow"),
        (TemplatedText(content=""), ConditionVerdict.RENDERED_EMPTY, "deny", "error"),
        (TemplatedText(content="1"), ConditionVerdict.DENY, "deny", "deny"),
        (TemplatedText(content='"yes"'), ConditionVerdict.DENY, "deny", "deny"),
        (TemplatedText(content=".policy.limit == 3"), ConditionVerdict.ALLOW, "allow", "allow"),
        (TemplatedText(content=".policy.limit == 4"), ConditionVerdict.DENY, "deny", "deny"),
    ],
    ids=["absent", "rendered-empty", "truthy-number", "truthy-string", "true", "false"],
)
async def test_the_validator_and_the_enforcer_agree(
    condition: TemplatedText | None, verdict: ConditionVerdict, enforced: str, validated: str
) -> None:
    rendered = await render_condition(condition)
    async with bound_view(_SAMPLE["sub"]):
        assert await PolicyEnforcer.evaluate(_SAMPLE, rendered) is verdict
    assert await _enforced(condition) == enforced
    # A configured condition that renders empty denies at enforcement; the validator refuses
    # to call it valid (its lock-out guard), so the author never saves a lock-out.
    assert await _validated(condition) == validated


@pytest.mark.parametrize(
    ("caller", "account"),
    [
        ({"sub": "alice"}, "alice"),
        ({"sub": "alice-key", "identity": {OWNER_USER_ID_CLAIM: "alice"}}, "alice"),
    ],
    ids=["account", "owned-key"],
)
async def test_current_user_is_the_account_of_the_sample_not_the_one_asking(
    caller: dict[str, Any], account: str
) -> None:
    condition = TemplatedText(content=f'$current_user == "{account}"')
    asking = CallerIdentity(user_id="admin", principal="admin", key_fingerprint="")
    with execution_identity_scope(asking):
        answer = await validate_condition(condition=condition, sample_context={**_SAMPLE, **caller})
    assert answer == {"ok": True, "result": True}


async def test_a_sampled_check_composes_in_the_view_of_the_account_of_the_sample() -> None:
    asked = serve_owner_views(alice="def mine: true;", admin="def theirs: true;")
    sample = {**_SAMPLE, "sub": "alice-key", "identity": {OWNER_USER_ID_CLAIM: "alice"}}
    asking = CallerIdentity(user_id="admin", principal="admin", key_fingerprint="")
    with execution_identity_scope(asking):
        answer = await validate_condition(condition=TemplatedText(content="mine"), sample_context=sample)
        with pytest.raises(BadRequestError, match="theirs/0 is not defined"):
            await validate_condition(condition=TemplatedText(content="theirs"), sample_context=sample)
    assert answer == {"ok": True, "result": True}
    assert asked == ["alice", "alice"]


async def test_a_check_with_no_sample_composes_in_the_view_of_the_account_asking() -> None:
    serve_owner_views(admin="def mine: true;", alice="def theirs: true;")
    asking = CallerIdentity(user_id="admin-key", principal="admin", key_fingerprint="fp")
    with execution_identity_scope(asking):
        answer = await validate_condition(condition=TemplatedText(content="mine"), sample_context=None)
        with pytest.raises(BadRequestError, match="theirs/0 is not defined"):
            await validate_condition(condition=TemplatedText(content="theirs"), sample_context=None)
    assert answer == {"ok": True, "result": None}


@pytest.mark.parametrize("sample", [None, _SAMPLE], ids=["compiled", "sampled"])
async def test_a_check_over_a_library_that_does_not_build_answers_why(sample: dict[str, Any] | None) -> None:
    serve_broken_library()
    with pytest.raises(BadRequestError, match="call each other in a cycle"):
        await validate_condition(condition=TemplatedText(content="true"), sample_context=sample)


async def test_an_evaluation_error_propagates_from_evaluate_and_is_typed_by_enforce() -> None:
    condition = TemplatedText(content='error("boom")')
    rendered = await render_condition(condition)
    async with bound_view(_SAMPLE["sub"]):
        with pytest.raises(ValueError, match="boom"):
            await PolicyEnforcer.evaluate(_SAMPLE, rendered)
    assert await _enforced(condition) == "error"
    assert await _validated(condition) == "error"


async def test_render_condition_marks_a_present_condition_configured() -> None:
    assert (await render_condition(None)).configured is False
    assert (await render_condition(None)).text == ""
    empty = await render_condition(TemplatedText(content=""))
    assert (empty.text, empty.configured) == ("", True)
    full = await render_condition(TemplatedText(content="true"))
    assert (full.text, full.configured) == ("true", True)
