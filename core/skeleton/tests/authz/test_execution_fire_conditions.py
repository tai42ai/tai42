"""The token-free-evaluable rule re-asserted AT THE FIRE, on the rendered condition text.

The bind-time scan is early rejection only: the invariant is about RENDERED text, and a
stored condition ``id`` re-renders at every fire, so a template edit changes the effective
condition with no policy-row write for any mutation-site guard to see. The hole is on the
allow path — ``.identity.X != v`` evaluates TRUE against the absent claim and ALLOWS. The
re-assert is gated on the ``execution_identity`` contextvar, so ordinary authed requests,
which carry full claims, are untouched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterator

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.app import tai42_app
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control.policy import PolicyEnforcer
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz.check import check
from tai42_skeleton.authz.execution import RunsAsScan, assert_identity_carries_authority, bind_execution_identity
from tai42_skeleton.authz.execution_evaluability import ExecutionConditionError, assert_runs_as_evaluable
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.authz.token_free import TokenFreeConditionError
from tai42_skeleton.operations import _authority as authority
from tai42_skeleton.operations.api_keys import keys
from tai42_skeleton.operations.decorator import operation, operation_metadata_of
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.versioning import store as versioning_module

from .._fakes.access_control_gate import set_caller_resolution_gate
from .._fakes.caller_identity import caller_identity
from .._fakes.jq_owner_views import serve_broken_library, serve_owner_views
from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.template_renderer import FakeTemplateRenderer
from ..access_control.conftest import FakeRedis, install_access_control_redis

pytestmark = pytest.mark.usefixtures("execution_gate_on")

_ROUTE = "/api/things/wipe"
_SCOPE = "things"

_EVALUABLE = '.sub != "banned"'  # a condition a tokenless fire can evaluate
# A negative identity predicate: the absent claim satisfies ``!= true``, so the jq pass
# would ALLOW — the fail-open the fire-time assertion closes.
_FAIL_OPEN = ".identity.suspended != true"


class _FaultingRenderer(FakeTemplateRenderer):
    """A renderer over the mutable ``templates`` map, so a test can edit a stored template without
    touching any policy row; a set ``fault`` is raised by every render."""

    def __init__(self) -> None:
        self.templates: dict[str, str] = {}
        super().__init__(self.templates)
        self.fault: Exception | None = None

    async def render_templated_text(self, text, locales=()) -> str:
        if self.fault is not None:
            raise self.fault
        return await super().render_templated_text(text, locales)


@pytest.fixture
def renderer() -> Iterator[_FaultingRenderer]:
    """Bind an app carrying the mutable renderer onto ``tai42_app`` for the test."""
    from types import SimpleNamespace

    manager = _FaultingRenderer()
    with tai42_app.bound(SimpleNamespace(storage=SimpleNamespace(resource_manager=manager))):
        yield manager


@pytest.fixture
def probe_op():
    """A registered operation whose route the seeded policies are scoped to."""
    registry = OperationRegistry()

    @operation(name="wipe", summary="Wipe", tags=["things"], registry=registry)
    async def _wipe(**_):
        return {}

    meta = operation_metadata_of(_wipe)
    meta.route_template = _ROUTE
    meta.http_method = "POST"
    return meta


@pytest.fixture
def settings() -> AccessControlSettings:
    return AccessControlSettings()


def _bind_enforcer() -> PolicyEnforcer:
    """A fresh enforcer, the way each bind door builds one for the whole gate it runs."""
    return PolicyEnforcer(AccessControlSettings(enable=True))


async def _bind_scan(key: str) -> None:
    """The bind door's two record-level questions: the key stands, then its conditions are evaluable."""
    standing = await assert_identity_carries_authority(_bind_enforcer(), key, bound_fingerprint=f"fp-{key}")
    await assert_runs_as_evaluable(standing)


async def _fire(key: str, meta, settings: AccessControlSettings) -> None:
    """Authorize one dispatch AS ``key``: bind the execution identity, then run the same
    ``check`` the tool edge runs."""
    async with bind_execution_identity(key, bound_fingerprint=f"fp-{key}", door="schedule", owner=None) as identity:
        await check(identity, meta, {}, settings=settings)


async def _request(identity: CallerIdentity, meta, settings: AccessControlSettings) -> None:
    """Authorize one ORDINARY request: the same ``check``, with no execution identity bound."""
    await check(identity, meta, {}, settings=settings)


# -- the baseline: a key that passes the bind scan fires cleanly --------------


def test_a_key_whose_condition_is_evaluable_binds_and_fires(ac_env, renderer, probe_op, settings) -> None:
    ac_env.add_route(_ROUTE, _SCOPE)
    ac_env.add_policy(
        "k-fire", scopes=[_SCOPE], condition={"content": _EVALUABLE}, policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )

    asyncio.run(_bind_scan("k-fire"))  # the bind scan passes
    asyncio.run(_fire("k-fire", probe_op, settings))  # and so does the fire


# -- the view a condition composes in -------------------------------------------


def _add_owned_key(ac_env, *, condition: str) -> None:
    """``k-fire``, a key of ``alice``, both carrying ``condition``."""
    ac_env.add_route(_ROUTE, _SCOPE)
    ac_env.add_policy(
        "k-fire",
        scopes=[_SCOPE],
        condition={"content": condition},
        policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire", OWNER_USER_ID_CLAIM: "alice"},
    )
    ac_env.add_policy("alice", scopes=[_SCOPE], condition={"content": condition})


def test_a_fire_binds_its_holders_view_once_for_the_compile_and_the_enforcement(
    ac_env, renderer, probe_op, settings
) -> None:
    _add_owned_key(ac_env, condition=_EVALUABLE)
    asked = serve_owner_views()

    asyncio.run(_fire("k-fire", probe_op, settings))

    assert asked == ["alice"]


def test_a_condition_no_request_bound_is_compiled_in_its_holders_view(
    ac_env, renderer, probe_op, settings, caplog: pytest.LogCaptureFixture
) -> None:
    _add_owned_key(ac_env, condition="theirs")
    serve_owner_views(bob="def theirs: true;")

    with pytest.raises(PermissionDeniedError):
        asyncio.run(_fire("k-fire", probe_op, settings))

    assert "theirs/0 is not defined" in caplog.text


@pytest.mark.parametrize(
    "ask",
    [
        lambda: _bind_scan("k-fire"),
        lambda: RunsAsScan().assert_usable("schedule", "k-fire", bound_fingerprint="fp-k-fire"),
    ],
    ids=["bind", "restore"],
)
def test_the_bind_and_the_restore_compile_a_condition_in_its_holders_view(
    ac_env, renderer, ask: Callable[[], Coroutine[None, None, None]]
) -> None:
    _add_owned_key(ac_env, condition=f"{_EVALUABLE} and theirs")
    asked = serve_owner_views(bob="def theirs: true;")

    with pytest.raises(ExecutionConditionError, match="theirs/0 is not defined"):
        asyncio.run(ask())

    assert asked == ["alice"]


def test_a_library_that_does_not_build_refuses_the_bind_naming_the_conditions_principal(ac_env, renderer) -> None:
    _add_owned_key(ac_env, condition="true")
    serve_broken_library()

    with pytest.raises(ExecutionConditionError, match="call each other in a cycle") as refused:
        asyncio.run(_bind_scan("k-fire"))

    assert refused.value.principal == "k-fire"


# -- mutation shape (i): the POLICY ROW, edited through the real door ----------


def test_a_policy_row_edited_after_the_bind_is_denied_at_the_next_fire(
    monkeypatch: pytest.MonkeyPatch, ac_env, renderer, probe_op, settings
) -> None:
    # ``edit_api_key`` knows nothing about any record that bound this key, and carries no
    # guard: the fire is what refuses.
    ac_env.add_route(_ROUTE, _SCOPE)
    ac_env.add_policy(
        "k-fire", scopes=[_SCOPE], condition={"content": _EVALUABLE}, policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    _wire_edit_door(monkeypatch, ac_env)

    asyncio.run(_fire("k-fire", probe_op, settings))  # allowed before the edit

    asyncio.run(keys.edit_api_key(user_id="k-fire", updates={"condition": TemplatedText(content=_FAIL_OPEN)}))

    # The stored row really did change — the edit landed.
    assert ac_env.policy("k-fire")["condition"] == TemplatedText(content=_FAIL_OPEN).model_dump()

    with pytest.raises(PermissionDeniedError, match="policy condition for 'k-fire' is not evaluable at a fire"):
        asyncio.run(_fire("k-fire", probe_op, settings))


def test_the_bind_scan_and_the_fire_assertion_are_one_rule(ac_env, renderer, probe_op, settings) -> None:
    # One implementation: a condition that cannot fire also cannot be freshly bound.
    ac_env.add_route(_ROUTE, _SCOPE)
    ac_env.add_policy(
        "k-fire", scopes=[_SCOPE], condition={"content": _FAIL_OPEN}, policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )

    with pytest.raises(TokenFreeConditionError, match="unusable at a fire"):
        asyncio.run(_bind_scan("k-fire"))
    with pytest.raises(PermissionDeniedError, match="not evaluable at a fire"):
        asyncio.run(_fire("k-fire", probe_op, settings))


# -- mutation shape (ii): the TEMPLATE, with no policy-row write at all --------


def test_a_template_edited_after_the_bind_is_denied_with_no_policy_row_write(
    ac_env, renderer, probe_op, settings
) -> None:
    # The policy row is byte-identical before and after; only the template it points at changed.
    ac_env.add_route(_ROUTE, _SCOPE)
    ac_env.add_policy(
        "k-fire", scopes=[_SCOPE], condition={"id": "cond"}, policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    renderer.templates["cond"] = _EVALUABLE

    asyncio.run(_bind_scan("k-fire"))
    asyncio.run(_fire("k-fire", probe_op, settings))

    row_before = dict(ac_env.policy("k-fire"))
    renderer.templates["cond"] = _FAIL_OPEN  # a template edit — no policy write

    assert ac_env.policy("k-fire") == row_before

    with pytest.raises(PermissionDeniedError, match="policy condition for 'k-fire' is not evaluable at a fire"):
        asyncio.run(_fire("k-fire", probe_op, settings))


def test_the_owners_condition_is_re_asserted_too(ac_env, renderer, probe_op, settings) -> None:
    # The owner's condition is a second pass at every fire and an equally mutable surface;
    # the refusal names the OWNER.
    ac_env.add_route(_ROUTE, _SCOPE)
    ac_env.add_policy(
        "k-fire", scopes=[_SCOPE], policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    ac_env.add_policy("alice", scopes=[_SCOPE], condition={"id": "owner-cond"})
    renderer.templates["owner-cond"] = _EVALUABLE

    asyncio.run(_fire("k-fire", probe_op, settings))

    renderer.templates["owner-cond"] = _FAIL_OPEN

    with pytest.raises(PermissionDeniedError, match="policy condition for 'alice' is not evaluable at a fire"):
        asyncio.run(_fire("k-fire", probe_op, settings))


# -- the polarity asymmetry, and the contextvar gate --------------------------


def test_the_negative_predicate_would_have_allowed_the_fire(ac_env, renderer, probe_op, settings) -> None:
    """Non-vacuity for every deny above: with the gate off (an ordinary request) the same
    condition ALLOWS, because the absent ``.identity.suspended`` satisfies ``!= true``."""
    ac_env.add_route(_ROUTE, _SCOPE)
    ac_env.add_policy(
        "k-fire", scopes=[_SCOPE], condition={"content": _FAIL_OPEN}, policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )

    # No execution identity bound: the assertion does not run and the predicate allows.
    asyncio.run(_request(CallerIdentity(user_id="k-fire", effective_scopes=(_SCOPE,), claims={}), probe_op, settings))

    # Bound: same condition, same policy, same route — DENIED.
    with pytest.raises(PermissionDeniedError, match="not evaluable at a fire"):
        asyncio.run(_fire("k-fire", probe_op, settings))


def test_a_normal_authed_request_with_the_same_condition_is_unaffected(ac_env, renderer, probe_op, settings) -> None:
    # The assertion is contextvar-gated, so a token-carrying caller is decided by the
    # condition itself, both ways.
    ac_env.add_route(_ROUTE, _SCOPE)
    ac_env.add_policy("alice", scopes=[_SCOPE], condition={"content": _FAIL_OPEN})

    active = CallerIdentity(user_id="alice", effective_scopes=(_SCOPE,), claims={"suspended": False})
    suspended = CallerIdentity(user_id="alice", effective_scopes=(_SCOPE,), claims={"suspended": True})

    asyncio.run(_request(active, probe_op, settings))  # allowed by the condition
    with pytest.raises(PermissionDeniedError, match="policy condition rejected"):
        asyncio.run(_request(suspended, probe_op, settings))  # denied by the condition


def test_a_condition_that_no_longer_renders_denies_the_fire(ac_env, renderer, probe_op, settings) -> None:
    # An unresolvable stored condition ``id`` is never read as "no condition". The refusal must NAME
    # the principal: a generic "access denied" is also what a swallowed render error produces.
    ac_env.add_route(_ROUTE, _SCOPE)
    ac_env.add_policy(
        "k-fire", scopes=[_SCOPE], condition={"id": "cond"}, policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    renderer.templates["cond"] = _EVALUABLE

    asyncio.run(_fire("k-fire", probe_op, settings))

    del renderer.templates["cond"]  # the template is deleted out from under the key

    with pytest.raises(PermissionDeniedError, match="the policy condition of 'k-fire' does not render"):
        asyncio.run(_fire("k-fire", probe_op, settings))

    # The render failure is not a fire-only rule: a real request denies identically.
    with pytest.raises(PermissionDeniedError, match="the policy condition of 'k-fire' does not render"):
        asyncio.run(
            _request(CallerIdentity(user_id="k-fire", effective_scopes=(_SCOPE,), claims={}), probe_op, settings)
        )


def test_the_bind_scan_refuses_a_condition_that_does_not_render_as_authored(ac_env, renderer) -> None:
    ac_env.add_policy(
        "k-fire", scopes=[_SCOPE], condition={"id": "cond"}, policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    with pytest.raises(ExecutionConditionError, match="the policy condition of 'k-fire' does not render"):
        asyncio.run(_bind_scan("k-fire"))


@pytest.mark.parametrize("fault", [ValueError("manager bug"), ConnectionError("store down")])
def test_a_manager_fault_during_the_bind_scan_propagates_as_itself(ac_env, renderer, fault) -> None:
    ac_env.add_policy(
        "k-fire", scopes=[_SCOPE], condition={"id": "cond"}, policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    renderer.fault = fault
    with pytest.raises(type(fault)) as caught:
        asyncio.run(_bind_scan("k-fire"))
    assert caught.value is fault


def _wire_edit_door(monkeypatch: pytest.MonkeyPatch, ac_env) -> None:
    """Wire the real ``edit_api_key`` door over the faked policy store: an admin caller, the
    Redis the key lifecycle and the version bump write to, and a versioned store for the history."""
    ac_env.add_policy("root", scopes=["*"])
    set_caller_resolution_gate(monkeypatch, enable=True)
    monkeypatch.setattr(authority, "get_execution_identity", lambda: caller_identity("root"))
    install_access_control_redis(monkeypatch, FakeRedis(strings={}))
    store = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: store)
