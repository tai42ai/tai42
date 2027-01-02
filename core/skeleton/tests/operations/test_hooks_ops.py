"""Op-level oracles for the hook-management operations.

Covers ``list_hooks`` / ``register_hook`` / ``unregister_hook``: ``register_hook``
takes FLAT ``HookParams`` fields and returns ``{"registered", "name"}``;
``unregister_hook`` returns ``{"removed", "name"}`` and raises ``NotFoundError`` on a
miss; ``list_hooks`` returns ``{"items", "total", "topic_verifiers", "trigger_auth"}``. The
remaining verifier-binding operations and the destructive projection carry their
own coverage.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.manifest import ApiToolsConfig
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states import StateAttach, StateBinding
from tai42_contract.states.errors import StateNotFoundError, StatesError, StatesNotConfiguredError
from tai42_contract.template import TemplatedText
from tai42_kit.clients.testing import client_ctx_yielding
from tests._fakes.served_routes import routes_serving_every_operation_of
from tests.tools._answer_cases import nested_lists

from tai42_skeleton.access_control import management
from tai42_skeleton.access_control.policy import policy_is_empty
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz import execution
from tai42_skeleton.authz.execution import RunsAsWriteError
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.hooks.managers import redis_hooks_manager
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.managers.redis_hooks_manager import RedisHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.operations import _authority as authority
from tai42_skeleton.operations import hooks as hooks_ops
from tai42_skeleton.operations import trigger_links as trigger_link_ops
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, OperationFailedError
from tai42_skeleton.operations.projection import project_operations
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.tools.programs_attach_guard import hook_holder

from .._fakes.access_control_gate import set_access_control
from .._fakes.binding_save_seam import patch_saved_binding
from .._fakes.caller_identity import caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.projected_tools import ProjectedToolsRecorder
from .._fakes.template_renderer import FakeTemplateRenderer
from .._fakes.webhook_verifier import RecordingVerifier
from ..hooks.conftest import FakeRedis

pytestmark = pytest.mark.usefixtures("access_control_off")


@pytest.fixture(autouse=True)
def _hook_tools_served(serve_tools) -> None:
    """The tools these hooks fire are served, so a register passes the reference check."""
    serve_tools("forward", "noop")


# A condition-free ``"*"`` policy that is not an owned key: the admin discriminator.
_ADMIN_POLICY = AccessPolicy(scopes=["*"])


def _gate_on(
    monkeypatch: pytest.MonkeyPatch,
    *,
    caller_id: str | None,
    policies: dict[str, AccessPolicy],
    accounts: frozenset[str] = frozenset(),
) -> None:
    """Turn the gate ON over a canned policy store; an absent id resolves to the empty
    policy an unknown key has. Every half of the gate reads that one store. The ids in
    ``accounts`` are accounts: their policy rows stay unstamped and the principal store
    answers a row for each."""
    set_access_control(monkeypatch, enable=True)
    # The guard binds ``caller_id``'s identity for the request; a fire's own bind shadows it.
    bound = authority.get_execution_identity
    owner = (
        None if caller_id is None else authority.owner_of(policies.get(caller_id, AccessPolicy(scopes=[])).policy_data)
    )

    def guarded() -> CallerIdentity | None:
        return bound() or (caller_identity(caller_id, owner=owner) if caller_id is not None else None)

    monkeypatch.setattr(authority, "get_execution_identity", guarded)
    monkeypatch.setattr("tai42_skeleton.authz.execution_identity.get_execution_identity", guarded)

    def _acting() -> str | None:
        identity = guarded()
        return None if identity is None else identity.principal

    monkeypatch.setattr("tai42_skeleton.ownership.standing.acting_principal", _acting)

    every_owner_live(monkeypatch)

    # Stamp the per-mint ``KEY_FINGERPRINT_CLAIM`` a real mint writes; an EMPTY policy is
    # left bare — it stands for an absent key, refused before any fingerprint is read.
    stamped = {
        uid: (
            pol
            if uid in accounts or policy_is_empty(pol) or KEY_FINGERPRINT_CLAIM in (pol.policy_data or {})
            else pol.model_copy(update={"policy_data": {**(pol.policy_data or {}), KEY_FINGERPRINT_CLAIM: "fp"}})
        )
        for uid, pol in policies.items()
    }

    class _Enforcer:
        def __init__(self, settings: AccessControlSettings) -> None:
            self.settings = settings

        async def current_policy_version(self) -> int:
            return 0

        async def get_policy(self, user_id: str) -> AccessPolicy:
            return stamped.get(user_id, AccessPolicy(scopes=[]))

        async def get_policy_at(self, user_id: str, _version: int) -> AccessPolicy:
            return stamped.get(user_id, AccessPolicy(scopes=[]))

    monkeypatch.setattr(authority, "policy_enforcer", _Enforcer)
    monkeypatch.setattr(execution, "policy_enforcer", _Enforcer)

    async def _get_principal(user_id: str) -> dict | None:
        return {"user_id": user_id, "kind": "human"} if user_id in accounts else None

    monkeypatch.setattr(management, "get_principal", _get_principal)


def _owned_by(owner: str, *, condition: str | None = None) -> AccessPolicy:
    """The stored policy of a live key owned by ``owner``, optionally carrying an
    authorization ``condition`` (an inline jq expression)."""
    templated = TemplatedText(content=condition) if condition is not None else None
    return AccessPolicy(scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: owner}, condition=templated)


@pytest.fixture
def registry():
    """The process app's webhook-verifier registry bound to ``tai42_app`` so
    ``set_topic_verifier`` resolves bind-time verifier names.

    ``build_app`` is a process singleton, so its registry can already carry a name a
    builtin verifier module registered on import. The registry is cleared on entry AND
    on exit so each test sees exactly the verifiers it registers, and the previous
    binding is restored after."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app.build import build_app

    app = build_app()
    reg = app._webhook_verifier_registry
    reg.reset()
    with tai42_app.bound(app):
        try:
            yield reg
        finally:
            reg.reset()


# -- register / list / unregister


async def test_register_then_list_and_unregister(hooks_manager: InMemoryHooksManager) -> None:
    # Flat fields in, {"registered", "name"} out.
    assert await hooks_ops.register_hook(
        name="h1",
        topic="events",
        target_kind="tool",
        target_name="forward",
        runs_as=None,
        condition=TemplatedText(content='.status == "ready"'),
    ) == {
        "registered": True,
        "name": "h1",
    }

    # Enveloped listing: {"items", "total", "topic_verifiers", "trigger_auth"}.
    listed = await hooks_ops.list_hooks()
    assert listed["total"] == 1
    assert {item["name"] for item in listed["items"]} == {"h1"}
    assert listed["topic_verifiers"] == {}

    by_topic = await hooks_ops.list_hooks(topic="events")
    assert by_topic["items"][0]["target_name"] == "forward"
    assert (await hooks_ops.list_hooks(topic="other"))["items"] == []

    # {"removed", "name"} out.
    assert await hooks_ops.unregister_hook(name="h1") == {"removed": True, "name": "h1"}
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_register_stores_the_hooks_own_attempts(hooks_manager: InMemoryHooksManager) -> None:
    hook: dict[str, Any] = {"topic": "events", "target_kind": "tool", "target_name": "forward"}
    await hooks_ops.register_hook(name="own", run_max_attempts=2, **hook)
    await hooks_ops.register_hook(name="unset", **hook)
    with pytest.raises(BadRequestError, match="run_max_attempts"):
        await hooks_ops.register_hook(name="none", run_max_attempts=0, **hook)

    listed = await hooks_ops.list_hooks()
    assert {item["name"]: item["run_max_attempts"] for item in listed["items"]} == {"own": 2, "unset": None}


async def test_list_hooks_is_ordered_by_name_and_its_verifiers_by_topic(
    hooks_manager: InMemoryHooksManager, registry
) -> None:
    registry.register("prov", RecordingVerifier())
    for name in ("b", "c", "a"):
        await hooks_ops.register_hook(
            name=name, topic="events", target_kind="tool", target_name="forward", runs_as=None
        )
    for topic in ("relay", "events", "alerts"):
        await hooks_ops.set_topic_verifier(topic=topic, verifier="prov")

    listed = await hooks_ops.list_hooks()
    assert [item["name"] for item in listed["items"]] == ["a", "b", "c"]
    assert list(listed["topic_verifiers"]) == ["alerts", "events", "relay"]
    by_topic = await hooks_ops.list_hooks(topic="events")
    assert [item["name"] for item in by_topic["items"]] == ["a", "b", "c"]


async def test_register_rejects_invalid_jq_condition(hooks_manager: InMemoryHooksManager) -> None:
    # The manager's jq compile failure is a client-input 400, not a raw crash.
    with pytest.raises(BadRequestError, match="condition is refused"):
        await hooks_ops.register_hook(
            name="bad",
            topic="t",
            target_kind="tool",
            target_name="noop",
            runs_as=None,
            condition=TemplatedText(content="this is ( not jq"),
        )


async def test_register_rejects_invalid_flat_params(hooks_manager: InMemoryHooksManager) -> None:
    # A flat-field break reaching the op from the MCP or direct edge (no HTTP extractor) is a
    # BadRequestError naming the declared field, never an escaped ValidationError.
    with pytest.raises(BadRequestError, match=r"^invalid hook params: condition: ") as excinfo:
        await hooks_ops.register_hook(
            name="x",
            topic="t",
            target_kind="tool",
            target_name="noop",
            runs_as=None,
            condition=5,  # pyright: ignore[reportArgumentType] - the number a tool call can send is what the register refuses
        )
    assert "input_value" not in excinfo.value.message
    assert "errors.pydantic.dev" not in excinfo.value.message


async def test_register_rejects_a_topic_that_is_not_a_url_segment(hooks_manager: InMemoryHooksManager) -> None:
    # The caller's fields are validated as the HTTP body is: the 400 names the declared field path
    # beside the rule, the same text on every door.
    with pytest.raises(BadRequestError, match=r"^invalid hook params: topic: Value error, ") as excinfo:
        await hooks_ops.register_hook(name="x", topic="Bad Topic", target_kind="tool", target_name="noop", runs_as=None)
    assert "input_value" not in excinfo.value.message
    assert "errors.pydantic.dev" not in excinfo.value.message
    assert await hooks_manager.list_hooks() == {}


_STATE_BINDING = StateBinding(states=[StateAttach(state="ghost", subject_expr=TemplatedText(content=".id"))])


async def test_register_with_a_binding_naming_an_undeclared_state_is_not_found(
    hooks_manager: InMemoryHooksManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_saved_binding(monkeypatch, StateNotFoundError("state 'ghost' is not declared"))
    with pytest.raises(NotFoundError, match=r"^invalid hook params: state 'ghost' is not declared$"):
        await hooks_ops.register_hook(
            name="h1",
            topic="events",
            target_kind="tool",
            target_name="forward",
            runs_as=None,
            state_binding=_STATE_BINDING,
        )
    assert await hooks_manager.list_hooks() == {}


@pytest.mark.parametrize("fault", [StatesError("store down"), StatesNotConfiguredError("states database unbound")])
async def test_register_with_a_store_fault_during_the_binding_check_propagates(
    hooks_manager: InMemoryHooksManager, monkeypatch: pytest.MonkeyPatch, fault: StatesError
) -> None:
    # A store fault is never a client error: it leaves the operation unmapped (the door's 500).
    patch_saved_binding(monkeypatch, fault)
    with pytest.raises(type(fault)) as caught:
        await hooks_ops.register_hook(
            name="h1",
            topic="events",
            target_kind="tool",
            target_name="forward",
            runs_as=None,
            state_binding=_STATE_BINDING,
        )
    assert caught.value is fault
    assert await hooks_manager.list_hooks() == {}


async def test_register_saves_the_binding_for_the_hook_before_storing(
    hooks_manager: InMemoryHooksManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = patch_saved_binding(monkeypatch)
    await hooks_ops.register_hook(
        name="h1", topic="events", target_kind="tool", target_name="forward", runs_as=None, state_binding=_STATE_BINDING
    )
    assert calls == [(_STATE_BINDING, hook_holder("h1"))]
    assert set(await hooks_manager.list_hooks()) == {"h1"}


async def test_unregister_missing_is_not_found(hooks_manager: InMemoryHooksManager) -> None:
    # A miss is a loud 404, not a False return.
    with pytest.raises(RecordOutOfReachError, match=r"^hook nope is not yours or does not exist$"):
        await hooks_ops.unregister_hook(name="nope")


# -- a record the store cannot read back --------------------------------------


@pytest.fixture
def redis_hooks(monkeypatch: pytest.MonkeyPatch) -> RedisHooksManager:
    """The operations over the redis hooks store, on a fake redis."""
    manager = RedisHooksManager(HooksSettings())
    monkeypatch.setattr(redis_hooks_manager, "client_ctx", client_ctx_yielding(FakeRedis()))
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: manager)
    return manager


@pytest.mark.parametrize(
    ("tool_kwargs", "why"),
    [
        ({"x": nested_lists(199)}, "cannot be stored and read back: "),
        ({"x": nested_lists(300)}, "cannot be stored and read back: "),
        ({"x": float("nan")}, "holds a number JSON cannot carry (nan)"),
    ],
    ids=["deep", "deeper", "nan"],
)
async def test_a_hook_the_store_cannot_read_back_is_refused_400_and_the_hooks_stay_listed_and_removable(
    redis_hooks: RedisHooksManager, tool_kwargs, why
) -> None:
    hook = {"topic": "events", "target_kind": "tool", "target_name": "forward", "runs_as": None}
    await hooks_ops.register_hook(name="kept", **hook)
    with pytest.raises(BadRequestError) as caught:
        await hooks_ops.register_hook(name="deep", tool_kwargs=tool_kwargs, **hook)
    assert str(caught.value).startswith(f"invalid hook params: the hook 'deep' {why}")
    assert [item["name"] for item in (await hooks_ops.list_hooks())["items"]] == ["kept"]
    assert await hooks_ops.unregister_hook("kept") == {"removed": True, "name": "kept"}


async def test_the_deepest_hook_the_store_reads_back_is_registered_and_listed(redis_hooks: RedisHooksManager) -> None:
    kwargs = {"x": nested_lists(198)}
    await hooks_ops.register_hook(
        name="h", topic="events", target_kind="tool", target_name="forward", runs_as=None, tool_kwargs=kwargs
    )
    assert (await redis_hooks.list_hooks())["h"].tool_kwargs == kwargs


async def test_a_verifier_binding_the_store_cannot_read_back_is_refused_400(
    redis_hooks: RedisHooksManager, registry
) -> None:
    registry.register("prov", RecordingVerifier())
    with pytest.raises(
        BadRequestError, match=r"^the webhook verifier of topic 'events' cannot be stored and read back"
    ):
        await hooks_ops.set_topic_verifier(topic="events", verifier="prov", config={"x": nested_lists(230)})
    assert (await hooks_ops.list_hooks())["topic_verifiers"] == {}


# -- verifier bindings --------------------------------------------------------


async def test_set_topic_verifier_binds_and_lists(hooks_manager: InMemoryHooksManager, registry) -> None:
    registry.register("prov", RecordingVerifier())
    assert await hooks_ops.set_topic_verifier(topic="events", verifier="prov", config={"k": "v"}) == {
        "topic": "events",
        "verifier": "prov",
    }
    # The bound verifier now rides list_hooks' topic_verifiers.
    listed = await hooks_ops.list_hooks()
    assert listed["topic_verifiers"] == {"events": {"verifier": "prov", "config": {"k": "v"}}}


async def test_listed_trigger_auth_is_derived_from_the_live_verifier_bindings(
    hooks_manager: InMemoryHooksManager, registry
) -> None:
    # ``public`` until a verifier is bound, then ``verifier`` — derived at every read
    # from the bindings just fetched, never stored (the binding mutates independently).
    registry.register("prov", RecordingVerifier())
    await hooks_ops.register_hook(name="h", topic="events", target_kind="tool", target_name="forward", runs_as=None)
    assert (await hooks_ops.list_hooks())["trigger_auth"] == {"events": "public"}

    await hooks_ops.set_topic_verifier(topic="events", verifier="prov")
    assert (await hooks_ops.list_hooks())["trigger_auth"] == {"events": "verifier"}

    # A topic carrying a binding but no hook yet is still reported — the door exists.
    await hooks_ops.set_topic_verifier(topic="alerts", verifier="prov")
    assert (await hooks_ops.list_hooks())["trigger_auth"] == {"alerts": "verifier", "events": "verifier"}

    await hooks_ops.delete_topic_verifier(topic="events")
    assert (await hooks_ops.list_hooks())["trigger_auth"]["events"] == "public"


async def test_set_topic_verifier_unknown_name_is_bad_request(hooks_manager: InMemoryHooksManager, registry) -> None:
    with pytest.raises(BadRequestError, match="unknown webhook verifier"):
        await hooks_ops.set_topic_verifier(topic="events", verifier="nope")


async def test_delete_topic_verifier_removes_and_missing_is_404(hooks_manager: InMemoryHooksManager, registry) -> None:
    registry.register("prov", RecordingVerifier())
    await hooks_ops.set_topic_verifier(topic="events", verifier="prov")
    assert await hooks_ops.delete_topic_verifier(topic="events") == {"removed": True, "topic": "events"}
    with pytest.raises(NotFoundError, match="no verifier bound to topic"):
        await hooks_ops.delete_topic_verifier(topic="events")


async def test_list_verifiers_returns_sorted_names(registry) -> None:
    registry.register("zebra", RecordingVerifier())
    registry.register("alpha", RecordingVerifier())
    assert await hooks_ops.list_verifiers() == ["alpha", "zebra"]


# -- projection ---------------------------------------------------------------


def test_hook_mutations_project_with_destructive_hint() -> None:
    # register_hook and set_topic_verifier are both destructive AND authority_changing,
    # so both are tier-2: default-excluded whatever expose_destructive says, includable
    # by name, and carrying destructiveHint once projected. list_hooks is the read.
    reg = OperationRegistry()
    reg.register(operation_metadata_of(hooks_ops.register_hook))
    reg.register(operation_metadata_of(hooks_ops.set_topic_verifier))
    reg.register(operation_metadata_of(hooks_ops.list_hooks))

    app = SimpleNamespace(tools=ProjectedToolsRecorder())
    names = project_operations(
        app, ApiToolsConfig(expose_destructive=True), registry=reg, routes=routes_serving_every_operation_of(reg)
    )
    assert set(names) == {"list_hooks"}
    # list_hooks is a read — no destructiveHint annotation.
    assert app.tools.registered["list_hooks"]["annotations"] is None

    included = SimpleNamespace(tools=ProjectedToolsRecorder())
    names = project_operations(
        included,
        ApiToolsConfig(expose_destructive=True, include=["register_hook", "set_topic_verifier"]),
        registry=reg,
        routes=routes_serving_every_operation_of(reg),
    )
    assert {"register_hook", "set_topic_verifier"} <= set(names)
    assert included.tools.registered["register_hook"]["annotations"].destructiveHint is True
    assert included.tools.registered["set_topic_verifier"]["annotations"].destructiveHint is True


# -- trigger-link operations --------------------------------------------------


@pytest.fixture
def capture_create(monkeypatch: pytest.MonkeyPatch):
    """Capture the kwargs the op forwards to the trigger-link store, returning a
    canned create result."""
    seen: dict = {}

    async def _create(**kwargs):
        seen.update(kwargs)
        return {
            "name": kwargs["name"] or "trg-link-deadbeef",
            "trigger_path": "/trigger/tok",
            "token": "tok",
            "topic": kwargs["topic"],
            "expires_at": None,
        }

    monkeypatch.setattr(trigger_link_ops.trigger_links, "create_trigger_link", _create)
    return seen


async def test_create_trigger_link_is_owned_by_the_acting_principal_gate_on(monkeypatch, capture_create) -> None:
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={"alice": _ADMIN_POLICY, "k-fire": _owned_by("alice")},
    )
    await trigger_link_ops.create_trigger_link(
        topic="t", runs_as="k-fire", name="n", ttl_seconds=None, tool_kwargs=None
    )
    assert capture_create["ownership"] == {
        "owner": "alice",
        "visibility": "private",
        "shared_with": None,
        "enabled": True,
    }


async def test_create_trigger_link_with_access_control_off_is_owned_by_the_deployment(capture_create) -> None:
    await trigger_link_ops.create_trigger_link(topic="t", runs_as=None, name="n", ttl_seconds=None, tool_kwargs=None)
    assert capture_create["ownership"]["owner"] == "deployment"


async def test_create_trigger_link_gate_on_unset_identity_raises(monkeypatch) -> None:
    _gate_on(monkeypatch, caller_id=None, policies={})
    # A refactor must not quietly return None under gate-on — it RAISES (a typed 500).
    with pytest.raises(OperationFailedError, match="internal authority-resolution failure"):
        await trigger_link_ops.create_trigger_link(
            topic="t", runs_as="k-fire", name="n", ttl_seconds=None, tool_kwargs=None
        )


@pytest.mark.parametrize(
    ("status", "error_name"),
    [(400, "BadRequestError"), (409, "ConflictError"), (501, "NotSupportedError")],
)
async def test_create_trigger_link_status_mapping(monkeypatch, status, error_name) -> None:
    from tai42_skeleton.hooks.trigger_links import TriggerLinkError

    async def _raise(**kwargs):
        raise TriggerLinkError(status, "boom")

    from tai42_contract.errors import OperationError

    monkeypatch.setattr(trigger_link_ops.trigger_links, "create_trigger_link", _raise)
    with pytest.raises(OperationError) as ei:
        await trigger_link_ops.create_trigger_link(
            topic="t", runs_as=None, name="n", ttl_seconds=None, tool_kwargs=None
        )
    assert type(ei.value).__name__ == error_name
    assert ei.value.status == status


async def test_delete_trigger_link_unknown_is_404_and_known_is_removed(monkeypatch) -> None:
    from tai42_skeleton.hooks.trigger_links import TriggerLinkError, TriggerLinkRecord

    async def _raise404(name):
        raise TriggerLinkError(404, "unknown trigger link")

    async def _stored(name):
        return TriggerLinkRecord(
            owner="deployment",
            name=name,
            topic="t",
            require_api_key=False,
            created_at="2026-01-01T00:00:00+00:00",
            runs_as=None,
            runs_as_fingerprint=None,
        )

    monkeypatch.setattr(trigger_link_ops.trigger_links, "get_trigger_link", _stored)
    monkeypatch.setattr(trigger_link_ops.trigger_links, "revoke_trigger_link", _raise404)
    with pytest.raises(NotFoundError):
        await trigger_link_ops.delete_trigger_link(name="x")

    async def _ok(name):
        return None

    monkeypatch.setattr(trigger_link_ops.trigger_links, "revoke_trigger_link", _ok)
    assert await trigger_link_ops.delete_trigger_link(name="x") == {"removed": True, "name": "x"}


def test_mutating_trigger_ops_are_authority_changing_and_excluded_from_projection() -> None:
    from tai42_skeleton.operations.projection import is_tier2

    create_meta = operation_metadata_of(trigger_link_ops.create_trigger_link)
    delete_meta = operation_metadata_of(trigger_link_ops.delete_trigger_link)
    list_meta = operation_metadata_of(trigger_link_ops.list_trigger_links)
    # Direct flag pin (survives any future projection-tier reshuffle).
    assert create_meta.authority_changing is True
    assert delete_meta.authority_changing is True
    assert list_meta.authority_changing is False
    # And the default surface excludes both mutating ops.
    assert is_tier2(create_meta)
    assert is_tier2(delete_meta)

    reg = OperationRegistry()
    reg.register(create_meta)
    reg.register(delete_meta)
    reg.register(list_meta)

    app = SimpleNamespace(tools=ProjectedToolsRecorder())
    names = project_operations(
        app, ApiToolsConfig(expose_destructive=True), registry=reg, routes=routes_serving_every_operation_of(reg)
    )
    assert "create_trigger_link" not in names
    assert "delete_trigger_link" not in names
    assert "list_trigger_links" in names  # an ordinary read tool


# -- the runs_as bind gate ---------------------------------------------
#
# Pass-role (caller owns the key, or is admin) plus a token-free-evaluable scan of the
# key's and its owner's condition. Both run BEFORE the write, so every refusal below
# must also leave the store untouched.


@pytest.fixture
def renderer(request: pytest.FixtureRequest):
    """Bind a minimal app carrying the condition renderer onto ``tai42_app``."""
    from types import SimpleNamespace

    from tai42_contract.app import tai42_app

    templates = getattr(request, "param", {})
    app = SimpleNamespace(storage=SimpleNamespace(resource_manager=FakeTemplateRenderer(templates)))
    with tai42_app.bound(app):
        yield app


async def test_register_hook_non_admin_binding_an_owned_key_is_allowed(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={"alice": AccessPolicy(scopes=["hooks"]), "k-fire": _owned_by("alice")},
    )
    assert await hooks_ops.register_hook(
        name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-fire"
    ) == {
        "registered": True,
        "name": "h",
    }


async def test_register_hook_non_admin_binding_a_key_it_does_not_own_is_forbidden(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={"alice": AccessPolicy(scopes=["hooks"]), "k-bob": _owned_by("bob")},
    )
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-bob")
    # Refused before the upsert: nothing was stored.
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_register_hook_non_admin_binding_an_unknown_key_is_the_same_refusal(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    # Absent key and someone else's key answer the SAME 403 with the SAME message: this
    # door must not be an existence oracle for api keys.
    _gate_on(monkeypatch, caller_id="alice", policies={"alice": AccessPolicy(scopes=["hooks"])})
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="ghost")
    assert (await hooks_ops.list_hooks())["items"] == []


_ACCOUNT_LINE = (
    "runs_as key 'alice' is an account, not an api key; a route, hook, trigger link or schedule runs as an "
    "api key, so set runs_as to an api key instead"
)


async def test_register_hook_binding_an_account_is_a_400_and_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={"alice": AccessPolicy(scopes=["hooks"])},
        accounts=frozenset({"alice"}),
    )
    with pytest.raises(BadRequestError) as refused:
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="alice")
    assert str(refused.value) == _ACCOUNT_LINE
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_create_trigger_link_binding_an_account_is_a_400_and_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, capture_create
) -> None:
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={"alice": AccessPolicy(scopes=["hooks"])},
        accounts=frozenset({"alice"}),
    )
    with pytest.raises(BadRequestError) as refused:
        await trigger_link_ops.create_trigger_link(
            topic="t", runs_as="alice", name="n", ttl_seconds=None, tool_kwargs=None
        )
    assert str(refused.value) == _ACCOUNT_LINE
    assert capture_create == {}


async def test_register_hook_admin_binding_a_key_it_does_not_own_is_refused(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    # An administrator's hook is the administrator's: it runs as a key of its own, never another's.
    _gate_on(
        monkeypatch,
        caller_id="root",
        policies={"root": _ADMIN_POLICY, "k-bob": _owned_by("bob"), "bob": AccessPolicy(scopes=["hooks"])},
    )
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-bob")
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_register_hook_non_admin_binding_its_own_identity_is_allowed(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    # Self-bind is a branch of its own: a top-level key carries no owner claim pointing
    # at itself, so the ownership comparison never admits it.
    _gate_on(monkeypatch, caller_id="alice", policies={"alice": AccessPolicy(scopes=["hooks"])})
    assert (
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="alice")
    )["registered"]


async def test_register_hook_binding_a_provisioned_but_empty_key_is_refused(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    # An empty policy row grants nothing, so every fire under it dies in the identity
    # build; the bind door asks the same question and refuses rather than store it.
    _gate_on(monkeypatch, caller_id="root", policies={"root": _ADMIN_POLICY, "k-empty": AccessPolicy(scopes=[])})
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-empty")
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_register_hook_admin_binding_an_unknown_key_is_the_one_400(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    # Refused for an admin too, the same 400 as a key of another principal.
    _gate_on(monkeypatch, caller_id="root", policies={"root": _ADMIN_POLICY})
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="ghost")
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_register_hook_binding_a_disabled_key_is_refused(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    # A disabled key is neither absent nor empty, and its fires still die: the bind door
    # refuses the whole set the fire refuses, not existence alone.
    _gate_on(
        monkeypatch,
        caller_id="root",
        policies={
            "root": _ADMIN_POLICY,
            "k-off": AccessPolicy(scopes=["hooks"], policy_data={"disabled": True, OWNER_USER_ID_CLAIM: "root"}),
        },
    )
    with pytest.raises(BadRequestError, match="runs_as key 'k-off' is disabled"):
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-off")
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_register_hook_names_the_owner_a_key_acts_as_when_that_owner_lost_its_policy(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    # A key acts as its owner, so the refusal names that owner. Alice was resolved while
    # carol still stood; carol's policy is gone by the time the bind door reads it.
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={"alice": _owned_by("carol"), "carol": AccessPolicy(scopes=[])},
    )
    admitted = authority.Caller(caller_id="alice", policy=_owned_by("carol"), is_admin=False, owner_claim="carol")

    async def _admitted_caller() -> authority.Caller:
        return admitted

    monkeypatch.setattr(hooks_ops, "resolve_caller", _admitted_caller)
    with pytest.raises(BadRequestError) as raised:
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="alice")
    assert str(raised.value) == (
        "owner 'carol' of runs_as key 'alice' has no policy, so no background execution can run under 'alice'"
    )
    assert raised.value.extra == {"field": "runs_as"}
    assert (await hooks_ops.list_hooks())["items"] == []


@pytest.mark.parametrize(
    "condition",
    [
        '.identity.description == "ops"',
        ".identity | keys",
        '.. | select(. == "x")',
        '.["identity"].team',
    ],
)
async def test_register_hook_refuses_a_key_whose_condition_needs_absent_claims(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager, renderer, condition: str
) -> None:
    _gate_on(
        monkeypatch,
        caller_id="root",
        policies={
            "root": _ADMIN_POLICY,
            "k-fire": AccessPolicy(
                scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: "root"}, condition=TemplatedText(content=condition)
            ),
        },
    )
    with pytest.raises(BadRequestError, match="unusable at a fire"):
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-fire")
    assert (await hooks_ops.list_hooks())["items"] == []


@pytest.mark.parametrize(
    "condition",
    ['.identity.owner_user_id == "alice"', '.sub != "banned"', '.request.method == "POST"', '.policy.tier == "gold"'],
)
async def test_register_hook_accepts_a_key_evaluable_without_a_token(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager, renderer, condition: str
) -> None:
    _gate_on(
        monkeypatch,
        caller_id="root",
        policies={
            "root": _ADMIN_POLICY,
            "k-fire": AccessPolicy(
                scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: "root"}, condition=TemplatedText(content=condition)
            ),
        },
    )
    assert (
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-fire")
    )["registered"]


async def test_register_hook_refuses_a_key_whose_OWNER_condition_needs_absent_claims(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager, renderer
) -> None:
    # The owner's condition is a second pass at every fire, so it is scanned too.
    owned = AccessPolicy(scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: "alice"})
    _gate_on(
        monkeypatch,
        caller_id="k-fire",
        policies={
            "root": _ADMIN_POLICY,
            "k-fire": owned,
            "alice": AccessPolicy(scopes=["hooks"], condition=TemplatedText(content='.identity.mfa == "yes"')),
        },
    )
    with pytest.raises(
        RunsAsWriteError, match="the policy condition of 'alice' is not evaluable by a background"
    ) as refused:
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-fire")
    assert refused.value.extra == {"field": "runs_as"}
    assert (await hooks_ops.list_hooks())["items"] == []


@pytest.mark.parametrize("renderer", [{"known": ".sub"}], indirect=True)
async def test_register_hook_refuses_a_key_whose_condition_does_not_render(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager, renderer
) -> None:
    # An unresolvable stored condition must never be read as "no condition".
    _gate_on(
        monkeypatch,
        caller_id="root",
        policies={
            "root": _ADMIN_POLICY,
            "k-fire": AccessPolicy(
                scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: "root"}, condition=TemplatedText(id="missing")
            ),
        },
    )
    with pytest.raises(BadRequestError, match="does not render"):
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-fire")
    assert (await hooks_ops.list_hooks())["items"] == []


# -- what a refusal is allowed to say about a condition -----------------------
#
# A key's stored jq condition is readable by an admin and by the principal owning the key;
# that principal's own condition by an admin alone. The scan's diagnostic quotes it:
# pass-role must be decided FIRST, then disclosure by whose condition it is.

# Unevaluable, and short enough that the scan's bounded excerpt quotes it whole.
_SECRET_CONDITION = '.identity.dept == "classified"'
_SECRET_WORDS = ("dept", "classified")


async def test_register_hook_pass_role_is_decided_before_the_condition_scan(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager, renderer
) -> None:
    # ``k-bob`` is bob's and its condition is unevaluable: a caller that fails pass-role
    # gets the uniform 403 only. Scanning first would quote bob's condition in a 400.
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={
            "alice": AccessPolicy(scopes=["hooks"]),
            "k-bob": _owned_by("bob", condition=_SECRET_CONDITION),
        },
    )
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$") as raised:
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-bob")
    assert not any(word in str(raised.value) for word in _SECRET_WORDS)
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_create_trigger_link_pass_role_is_decided_before_the_condition_scan(
    monkeypatch: pytest.MonkeyPatch, capture_create, renderer
) -> None:
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={
            "alice": AccessPolicy(scopes=["hooks"]),
            "k-bob": _owned_by("bob", condition=_SECRET_CONDITION),
        },
    )
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$") as raised:
        await trigger_link_ops.create_trigger_link(
            topic="t", runs_as="k-bob", name="n", ttl_seconds=None, tool_kwargs=None
        )
    assert not any(word in str(raised.value) for word in _SECRET_WORDS)
    assert capture_create == {}


async def test_register_hook_withholds_the_owners_condition_from_a_non_admin_key(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager, renderer
) -> None:
    # Pass-role admits the self-bind, but the scan reads alice's OWNER's condition: the
    # refusal names the owner and the rule, and quotes no condition text.
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={
            "alice": _owned_by("boss"),
            "boss": AccessPolicy(scopes=["hooks"], condition=TemplatedText(content=_SECRET_CONDITION)),
        },
    )
    with pytest.raises(RunsAsWriteError, match="policy condition of 'boss' is not evaluable") as raised:
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="alice")
    assert raised.value.extra == {"field": "runs_as"}
    assert not any(word in str(raised.value) for word in _SECRET_WORDS)
    assert "'alice' can be set as runs_as" in str(raised.value)
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_register_hook_carries_the_diagnostic_for_a_key_the_caller_owns(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager, renderer
) -> None:
    # Other side of the rule: alice already reads its own key's condition, so the full
    # scan diagnostic is answered.
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={
            "alice": AccessPolicy(scopes=["hooks"]),
            "k-fire": _owned_by("alice", condition=_SECRET_CONDITION),
        },
    )
    with pytest.raises(BadRequestError, match="'k-fire' is unusable at a fire") as raised:
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-fire")
    assert all(word in str(raised.value) for word in _SECRET_WORDS)
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_register_hook_withholds_its_own_condition_from_a_non_admin_account(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager, renderer
) -> None:
    # The owner's own condition is store-secret to all but an admin, the owner included.
    _gate_on(
        monkeypatch,
        caller_id="boss",
        policies={
            "boss": AccessPolicy(scopes=["hooks"], condition=TemplatedText(content=_SECRET_CONDITION)),
            "alice": _owned_by("boss"),
        },
    )
    with pytest.raises(RunsAsWriteError, match="policy condition of 'boss' is not evaluable") as raised:
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="alice")
    assert not any(word in str(raised.value) for word in _SECRET_WORDS)
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_register_hook_carries_the_diagnostic_for_a_sibling_key_to_a_key_caller(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager, renderer
) -> None:
    # A key acts as its owner, which reads its sibling key's condition: the full scan
    # diagnostic is answered.
    _gate_on(
        monkeypatch,
        caller_id="alice-key",
        policies={
            "alice": AccessPolicy(scopes=["hooks"]),
            "alice-key": _owned_by("alice"),
            "k-fire": _owned_by("alice", condition=_SECRET_CONDITION),
        },
    )
    with pytest.raises(BadRequestError, match="'k-fire' is unusable at a fire") as raised:
        await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-fire")
    assert all(word in str(raised.value) for word in _SECRET_WORDS)
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_create_trigger_link_refused_bind_never_reaches_the_store(
    monkeypatch: pytest.MonkeyPatch, capture_create
) -> None:
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={"alice": AccessPolicy(scopes=["hooks"]), "k-bob": _owned_by("bob")},
    )
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
        await trigger_link_ops.create_trigger_link(
            topic="t", runs_as="k-bob", name="n", ttl_seconds=None, tool_kwargs=None
        )
    # No link minted: the gate runs before the store is touched at all.
    assert capture_create == {}


async def test_create_trigger_link_forwards_the_bound_runs_as(monkeypatch: pytest.MonkeyPatch, capture_create) -> None:
    _gate_on(
        monkeypatch,
        caller_id="alice",
        policies={"alice": AccessPolicy(scopes=["hooks"]), "k-fire": _owned_by("alice")},
    )
    await trigger_link_ops.create_trigger_link(
        topic="t", runs_as="k-fire", name="n", ttl_seconds=None, tool_kwargs=None
    )
    assert capture_create["runs_as"] == "k-fire"


# -- the pass-role gate under a background fire ------------------------------
#
# A record writer reached from a fire is decided against the runs_as key, never
# against the principal of whichever request happened to trigger the fire.


async def test_register_hook_under_a_fire_binds_a_key_the_runs_as_key_owns(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    # ``mallory`` rang the door and owns nothing here; the bind is decided against
    # ``k-exec``, which owns the bound key, so it is allowed.
    _gate_on(
        monkeypatch,
        caller_id="mallory",
        policies={
            "mallory": AccessPolicy(scopes=["hooks"]),
            "k-exec": AccessPolicy(scopes=["hooks"]),
            "k-owned": _owned_by("k-exec"),
        },
    )
    async with execution.bind_execution_identity("k-exec", bound_fingerprint="fp", door="schedule", owner=None):
        registered = await hooks_ops.register_hook(
            name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-owned"
        )
    assert registered == {"registered": True, "name": "h"}


async def test_register_hook_under_a_fire_refuses_a_key_the_runs_as_key_does_not_own(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    # The triggering request's principal is an ADMIN; the fire must not inherit that
    # authority — ``k-exec`` does not own ``k-bob``, so the bind is refused.
    _gate_on(
        monkeypatch,
        caller_id="root",
        policies={
            "root": _ADMIN_POLICY,
            "k-exec": AccessPolicy(scopes=["hooks"]),
            "k-bob": _owned_by("bob"),
        },
    )
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
        async with execution.bind_execution_identity("k-exec", bound_fingerprint="fp", door="schedule", owner=None):
            await hooks_ops.register_hook(name="h", topic="t", target_kind="tool", target_name="noop", runs_as="k-bob")
    assert (await hooks_ops.list_hooks())["items"] == []


async def test_create_trigger_link_under_a_fire_is_owned_by_the_runs_as_key_s_principal(
    monkeypatch: pytest.MonkeyPatch, capture_create
) -> None:
    # No request-scope caller at all (the ordinary fire): the acting principal is the
    # runs_as key, so the mint is both decided and stamped against it.
    _gate_on(
        monkeypatch,
        caller_id=None,
        policies={"k-exec": AccessPolicy(scopes=["hooks"]), "k-owned": _owned_by("k-exec")},
    )
    async with execution.bind_execution_identity("k-exec", bound_fingerprint="fp", door="schedule", owner=None):
        await trigger_link_ops.create_trigger_link(
            topic="t", runs_as="k-owned", name="n", ttl_seconds=None, tool_kwargs=None
        )
    assert capture_create["ownership"]["owner"] == "k-exec"


# -- the runs_as write rule ----------------------------------------------------------


async def test_register_without_runs_as_with_access_control_on_is_refused(
    monkeypatch: pytest.MonkeyPatch, hooks_manager: InMemoryHooksManager
) -> None:
    _gate_on(monkeypatch, caller_id="alice", policies={"alice": _ADMIN_POLICY})
    with pytest.raises(BadRequestError) as refused:
        await hooks_ops.register_hook(name="h", topic="events", target_kind="tool", target_name="forward")
    assert str(refused.value) == "a hook needs a key to run as: set runs_as"
    assert await hooks_manager.list_hooks() == {}


async def test_register_naming_runs_as_with_access_control_off_is_refused(hooks_manager: InMemoryHooksManager) -> None:
    with pytest.raises(BadRequestError) as refused:
        await hooks_ops.register_hook(
            name="h", topic="events", target_kind="tool", target_name="forward", runs_as="k-fire"
        )
    assert str(refused.value) == "runs_as names a key the owner does not hold"
    assert await hooks_manager.list_hooks() == {}


async def test_register_naming_no_key_with_access_control_off_stores_none(hooks_manager: InMemoryHooksManager) -> None:
    await hooks_ops.register_hook(name="h", topic="events", target_kind="tool", target_name="forward")
    stored = (await hooks_manager.list_hooks())["h"]
    assert stored.runs_as is None
    assert stored.runs_as_fingerprint is None


async def test_mint_without_runs_as_with_access_control_on_is_refused(monkeypatch, capture_create) -> None:
    _gate_on(monkeypatch, caller_id="alice", policies={"alice": _ADMIN_POLICY})
    with pytest.raises(BadRequestError) as refused:
        await trigger_link_ops.create_trigger_link(
            topic="t", runs_as=None, name="n", ttl_seconds=None, tool_kwargs=None
        )
    assert str(refused.value) == "a trigger link needs a key to run as: set runs_as"
    assert capture_create == {}


async def test_mint_naming_runs_as_with_access_control_off_is_refused(capture_create) -> None:
    with pytest.raises(BadRequestError) as refused:
        await trigger_link_ops.create_trigger_link(
            topic="t", runs_as="k-fire", name="n", ttl_seconds=None, tool_kwargs=None
        )
    assert str(refused.value) == "runs_as names a key the owner does not hold"
    assert capture_create == {}


async def test_mint_naming_no_key_with_access_control_off_stores_none(capture_create) -> None:
    await trigger_link_ops.create_trigger_link(topic="t", runs_as=None, name="n", ttl_seconds=None, tool_kwargs=None)
    assert (capture_create["runs_as"], capture_create["runs_as_fingerprint"]) == (None, None)
