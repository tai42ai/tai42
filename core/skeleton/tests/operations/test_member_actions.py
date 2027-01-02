"""The member-actions seam, proven by a NEUTRAL accounts provider.

A test-only accounts provider — owned by neither shipped implementation — declares one
page action and one row action, implements ``invoke_member_action`` and a ``list_members``
whose rows carry its own action ids and the platform principal ids a person holds. The two
generic operations list the declared actions and invoke one by key with no platform change:
the platform mints opaque routing tokens, renders the labels and the input/result schemas
generically, validates the per-action input the ORDINARY way, and reads nothing inside a
provider result. This neutral consumer IS the proof the seam is usable by any other plugin
as it is.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import partial
from typing import Any, ClassVar, Literal, cast

import pytest
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.access_control.identity import AuthIdentity
from tai42_contract.accounts import (
    AccountsProvider,
    InviteEntry,
    LoginMethod,
    MemberAction,
    MemberEntry,
    MemberListing,
    OwnedChoice,
)
from tai42_contract.accounts.errors import (
    MemberActionBadRequestError,
    MemberActionConflictError,
    MemberActionError,
    MemberActionNotFoundError,
)
from tai42_contract.accounts.models import SessionRevocation
from tai42_contract.errors import CompletionOwedError, OperationError
from tai42_contract.template import TemplatedText
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.access_control import policy_version, principal_lifecycle
from tai42_skeleton.access_control.owed_completions import (
    EnforcementNotRefreshedError,
    OwnedKeysNotRevokedError,
    PolicyHistoryNotWrittenError,
)
from tai42_skeleton.access_control.principal_lifecycle import SkeletonAccountsAdminServices
from tai42_skeleton.access_control.role_surface import seed_default_roles
from tai42_skeleton.app.route_registry.scan import _SpecApp
from tai42_skeleton.operations import member_actions as member_actions_ops
from tai42_skeleton.operations import members as members_ops
from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationRejectedError,
)
from tai42_skeleton.operations.member_actions import (
    _decode_action_key,
    _decode_handle,
    _encode_action_key,
    _encode_handle,
)
from tai42_skeleton.ownership.owed_completion import PrincipalEndNotCompleteError, PrincipalEndNotToldError
from tai42_skeleton.versioning import store as versioning_module

from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.resolved_caller import resolve_caller_as_admin, resolve_caller_as_editor
from .._process_app import record_active_auth_provider
from ..access_control.conftest import FakeAccessControlPg, install_access_control_pg

pytestmark = pytest.mark.usefixtures("active_auth_providers")


class _PingInput(BaseModel):
    """A page action's declared input — one field, pydantic's default extra behaviour."""

    note: str


class _PingResult(BaseModel):
    echo: str


class _PokeInput(BaseModel):
    reason: str


class _PokeResult(BaseModel):
    link: str


class _NeutralActionsProvider(AccountsProvider):
    """An accounts provider owned by neither shipped implementation.

    Declares a page action (``ping``) and a member-row action (``poke``) in its OWN
    vocabulary, labelled by template id, and routes an invoke back to itself through the
    seam.
    """

    def __init__(
        self, listing: MemberListing, *, invoke_error: Exception | None = None, display_name: str = "Alpha"
    ) -> None:
        self._listing = listing
        self._invoke_error = invoke_error
        self._display_name = display_name
        self.invoked: list[tuple[str, str | None, BaseModel]] = []

    async def validate_token(self, token: str) -> AuthIdentity | None:  # pragma: no cover - unused
        return None

    def login_methods(self) -> list[LoginMethod]:  # pragma: no cover - unused
        return []

    def display_name(self) -> str:
        return self._display_name

    async def list_members(self) -> MemberListing:
        return self._listing

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return next((m for m in self._listing.members if principal_id in m.principal_ids), None)

    def member_actions(self) -> list[MemberAction]:
        return [
            MemberAction(
                id="ping",
                label=TemplatedText(content="Ping the member"),
                scope="page",
                input_model=_PingInput,
                result_model=_PingResult,
            ),
            MemberAction(
                id="poke",
                label=TemplatedText(content="Poke member {{ 1 + 1 }}"),
                scope="member_row",
                destructive=True,
                ends_account="member",
                input_model=_PokeInput,
                result_model=_PokeResult,
            ),
        ]

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        self.invoked.append((action_id, target, payload))
        if self._invoke_error is not None:
            raise self._invoke_error
        if action_id == "ping":
            assert isinstance(payload, _PingInput)
            return _PingResult(echo=payload.note)
        assert isinstance(payload, _PokeInput)
        return _PokeResult(link=f"link:{target}:{payload.reason}")

    async def revoke_session(self, token: str) -> SessionRevocation | None:  # pragma: no cover - unused
        return None


def _member(id_: str, *, principal_ids: list[str] | None = None, actions: list[str] | None = None) -> MemberEntry:
    return MemberEntry(
        id=id_,
        email=f"{id_}@x.test",
        created_at=datetime.now(UTC),
        principal_ids=principal_ids or [id_],
        actions=actions if actions is not None else ["poke"],
    )


def _invite(id_: str) -> InviteEntry:
    now = datetime.now(UTC)
    return InviteEntry(id=id_, email=f"{id_}@x.test", role="viewer", created_at=now, expires_at=now, actions=[])


@pytest.fixture
def principal_store(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """A ``{user_id: disabled}`` stand-in for the platform principal records; each holds ``editor``."""
    store: dict[str, bool] = {}

    async def _list_principals() -> list[dict[str, Any]]:
        return [
            {
                "user_id": user_id,
                "kind": "human",
                "display_name": user_id,
                "created_by": None,
                "disabled": disabled,
                "created_at": datetime(2026, 1, 2, tzinfo=UTC),
            }
            for user_id, disabled in store.items()
        ]

    async def _principal_roles(user_ids: list[str]) -> dict[str, str | None]:
        return {user_id: "editor" for user_id in user_ids if user_id in store}

    monkeypatch.setattr(members_ops.management, "list_principals", _list_principals)
    monkeypatch.setattr(members_ops.roles, "principal_roles", _principal_roles)
    return store


def _empty() -> MemberListing:
    return MemberListing(members=[], invites=[])


async def test_catalog_lists_declared_actions_with_opaque_keys_and_schemas(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    record_active_auth_provider("neutral", _NeutralActionsProvider(_empty()))

    catalog = await member_actions_ops.list_member_actions()

    by_action = {_decode_action_key(d.key)[1]: d for d in catalog.actions}
    assert set(by_action) == {"ping", "poke"}
    # Opaque keys route back to the producing provider.
    assert all(_decode_action_key(d.key)[0] == "neutral" for d in catalog.actions)
    ping = by_action["ping"]
    # The label is the provider's inline content, resolved by the REAL resource manager — the
    # content= path a real plugin uses (a plugin cannot seed a stored id=).
    assert ping.label == "Ping the member"
    assert ping.provider_name == "Alpha"
    assert ping.scope == "page"
    assert ping.destructive is False
    assert ping.ends_account is None
    assert ping.input_schema["properties"]["note"]["type"] == "string"
    assert ping.result_schema["properties"]["echo"]["type"] == "string"
    poke = by_action["poke"]
    # Inline Jinja in the content is rendered by the real manager (proving it is not a passthrough).
    assert poke.label == "Poke member 2"
    assert poke.scope == "member_row"
    assert poke.destructive is True
    assert poke.ends_account == "member"


async def test_catalog_tells_apart_same_labelled_actions_by_each_providers_declared_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    record_active_auth_provider("first-registry-name", _NeutralActionsProvider(_empty(), display_name="Alpha"))
    record_active_auth_provider("second-registry-name", _NeutralActionsProvider(_empty(), display_name="Beta"))

    catalog = await member_actions_ops.list_member_actions()

    pings = {_decode_action_key(d.key)[0]: d for d in catalog.actions if _decode_action_key(d.key)[1] == "ping"}
    # Both providers declare the same label; each descriptor carries its own provider's
    # declared name, never the registry name the platform routes by.
    assert {registry: d.label for registry, d in pings.items()} == {
        "first-registry-name": "Ping the member",
        "second-registry-name": "Ping the member",
    }
    assert {registry: d.provider_name for registry, d in pings.items()} == {
        "first-registry-name": "Alpha",
        "second-registry-name": "Beta",
    }


async def test_directory_rows_carry_handle_and_matching_action_keys(
    monkeypatch: pytest.MonkeyPatch, principal_store: dict[str, bool]
) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops, members_ops)
    principal_store["usr-1"] = False
    record_active_auth_provider(
        "neutral", _NeutralActionsProvider(MemberListing(members=[_member("usr-1")], invites=[]))
    )

    directory = await members_ops.list_members()
    catalog = await member_actions_ops.list_member_actions()

    row = directory.members[0]
    assert row.handle is not None
    assert _decode_handle(row.handle) == ("neutral", "usr-1")
    # The row's opaque action keys are exactly the catalog keys for its applicable actions.
    assert row.action_keys == [_encode_action_key("neutral", "poke")]
    catalog_keys = {d.key for d in catalog.actions}
    assert set(row.action_keys) <= catalog_keys


async def test_invoke_happy_path_routes_validates_and_returns_opaque_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    provider = _NeutralActionsProvider(_empty())
    record_active_auth_provider("neutral", provider)

    result = await member_actions_ops.invoke_member_action(
        action_key=_encode_action_key("neutral", "poke"),
        target_handle=_encode_handle("neutral", "usr-1"),
        input={"reason": "because"},
    )

    # Routed to the neutral provider with the decoded target and the validated payload.
    assert provider.invoked[0][0] == "poke"
    assert provider.invoked[0][1] == "usr-1"
    assert isinstance(provider.invoked[0][2], _PokeInput)
    # The platform carries the result opaquely — the provider's result_model dump.
    assert result.result == {"link": "link:usr-1:because"}


async def test_invoke_page_action_has_no_target(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    provider = _NeutralActionsProvider(_empty())
    record_active_auth_provider("neutral", provider)

    result = await member_actions_ops.invoke_member_action(
        action_key=_encode_action_key("neutral", "ping"),
        target_handle=None,
        input={"note": "hi"},
    )

    assert provider.invoked[0][1] is None
    assert result.result == {"echo": "hi"}


async def test_invoke_input_type_error_is_422_with_field_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    record_active_auth_provider("neutral", _NeutralActionsProvider(_empty()))

    with pytest.raises(ValidationRejectedError) as excinfo:
        await member_actions_ops.invoke_member_action(
            action_key=_encode_action_key("neutral", "ping"),
            target_handle=None,
            input={"note": 123, "unexpected": "x"},  # wrong type on a declared field
        )
    # The 422 carries the offending field path, never the rejected value.
    errors = cast("list[dict[str, Any]]", excinfo.value.extra["fields"])
    assert any(entry["loc"] == ["note"] for entry in errors)


async def test_invoke_ignores_unknown_input_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    # The per-action input model uses pydantic's default extra behaviour, so an unknown
    # key is accepted and dropped (never refused).
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    provider = _NeutralActionsProvider(_empty())
    record_active_auth_provider("neutral", provider)

    result = await member_actions_ops.invoke_member_action(
        action_key=_encode_action_key("neutral", "ping"),
        target_handle=None,
        input={"note": "hi", "surprise": "ignored"},
    )

    payload = provider.invoked[0][2]
    assert isinstance(payload, _PingInput)
    assert not hasattr(payload, "surprise")
    assert result.result == {"echo": "hi"}


async def test_invoke_maps_the_providers_contract_error_to_status_never_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A contract-only provider (which cannot import the operations errors) raises the generic
    # member-action error family; the invoke op maps each kind to the matching typed operation
    # error for its status — never a generic 500.
    cases: list[tuple[MemberActionError, type[OperationError], int]] = [
        (MemberActionError("bad input"), ValidationRejectedError, 422),
        (MemberActionNotFoundError("no such target"), NotFoundError, 404),
        (MemberActionConflictError("email already taken"), ConflictError, 409),
        (MemberActionBadRequestError("malformed"), BadRequestError, 400),
    ]
    for raised, expected_type, expected_status in cases:
        resolve_caller_as_admin(monkeypatch, member_actions_ops)
        record_active_auth_provider("neutral", _NeutralActionsProvider(_empty(), invoke_error=raised))

        with pytest.raises(expected_type) as excinfo:
            await member_actions_ops.invoke_member_action(
                action_key=_encode_action_key("neutral", "poke"),
                target_handle=_encode_handle("neutral", "usr-1"),
                input={"reason": "x"},
            )
        # The right status, and the provider's message surfaced unchanged.
        assert excinfo.value.status == expected_status
        assert excinfo.value.status != 500
        assert str(raised) == excinfo.value.message


async def test_invoke_unknown_action_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.operations.errors import NotFoundError

    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    record_active_auth_provider("neutral", _NeutralActionsProvider(_empty()))

    with pytest.raises(NotFoundError):
        await member_actions_ops.invoke_member_action(
            action_key=_encode_action_key("neutral", "nope"),
            target_handle=None,
            input={},
        )


async def test_catalog_and_invoke_refuse_a_non_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve_caller_as_editor(monkeypatch, member_actions_ops)
    record_active_auth_provider("neutral", _NeutralActionsProvider(_empty()))

    with pytest.raises(ForbiddenError):
        await member_actions_ops.list_member_actions()
    with pytest.raises(ForbiddenError):
        await member_actions_ops.invoke_member_action(
            action_key=_encode_action_key("neutral", "ping"), target_handle=None, input={"note": "x"}
        )


async def test_invoke_rejects_a_malformed_token(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    record_active_auth_provider("neutral", _NeutralActionsProvider(_empty()))

    with pytest.raises(BadRequestError):
        await member_actions_ops.invoke_member_action(action_key="not-base64!!", target_handle=None, input={})
    with pytest.raises(BadRequestError):
        await member_actions_ops.invoke_member_action(
            action_key=_encode_action_key("neutral", "ping"), target_handle="also-bad!!", input={"note": "x"}
        )


async def test_invoke_rejects_key_and_handle_naming_different_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    record_active_auth_provider("neutral", _NeutralActionsProvider(_empty()))

    with pytest.raises(BadRequestError):
        await member_actions_ops.invoke_member_action(
            action_key=_encode_action_key("neutral", "poke"),
            target_handle=_encode_handle("other", "usr-1"),
            input={"reason": "x"},
        )


async def test_join_derives_disabled_only_when_every_principal_is_disabled(
    monkeypatch: pytest.MonkeyPatch, principal_store: dict[str, bool]
) -> None:
    resolve_caller_as_admin(monkeypatch, members_ops)
    principal_store.update({"p-all-a": True, "p-all-b": True, "p-mixed-a": True, "p-mixed-b": False})
    record_active_auth_provider(
        "neutral",
        _NeutralActionsProvider(
            MemberListing(
                members=[
                    _member("all-off", principal_ids=["p-all-a", "p-all-b"]),
                    _member("mixed", principal_ids=["p-mixed-a", "p-mixed-b"]),
                ],
                invites=[],
            )
        ),
    )

    directory = await members_ops.list_members()
    by_id = {row.id: row for row in directory.members}

    all_off = by_id["all-off"]
    assert [p.disabled for p in all_off.principals] == [True, True]
    assert all_off.disabled is True
    mixed = by_id["mixed"]
    assert [(p.user_id, p.disabled) for p in mixed.principals] == [("p-mixed-a", True), ("p-mixed-b", False)]
    # A person with any enabled principal can still sign in — the derived badge stays active.
    assert mixed.disabled is False


class _EndingProvider(_NeutralActionsProvider):
    """A provider whose row action ends its target through the platform's admin services, with its own steps.

    A disable passes its steps as the seam's credential write. A removal runs them after the call, whether
    the end completed or owes its completion, which it raises again after them.
    """

    def __init__(
        self, ended: Literal["disabled", "removed"] = "disabled", *, then_raise: Exception | None = None
    ) -> None:
        super().__init__(_empty())
        self._ended = ended
        self._then_raise = then_raise
        self.later_steps: list[str] = []

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        assert target is not None
        admin = SkeletonAccountsAdminServices()
        if self._ended == "disabled":
            await admin.set_user_disabled(target, True, credential_write=partial(self._run_own_steps, target))
        else:
            try:
                await admin.remove_policy(target, None)
            except CompletionOwedError:
                await self._run_own_steps(target)
                raise
            await self._run_own_steps(target)
        return _PokeResult(link=f"{self._ended}:{target}")

    async def _run_own_steps(self, target: str) -> None:
        self.later_steps.append(f"sessions of {target} deleted")
        if self._then_raise is not None:
            raise self._then_raise
        self.later_steps.append(f"{target} marked {self._ended}")


def _ends_landed_owing(monkeypatch: pytest.MonkeyPatch, owed: Callable[[str], CompletionOwedError]) -> None:
    """Both end acts land and raise what their completion owes, a disable after its credential write."""

    async def disabled_owing(
        user_id: str, disabled: bool, *, credential_write: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        if credential_write is not None:
            await credential_write()
        raise owed(user_id)

    async def removed_owing(user_id: str, owned: OwnedChoice | None, *, person: str | None = None) -> None:
        raise owed(user_id)

    monkeypatch.setattr(principal_lifecycle, "set_principal_disabled", disabled_owing)
    monkeypatch.setattr(principal_lifecycle, "delete_principal", removed_owing)


def _end_landed_untold(monkeypatch: pytest.MonkeyPatch) -> None:
    _ends_landed_owing(
        monkeypatch,
        lambda user_id: PrincipalEndNotToldError(user_id, "disabled", "administrator A", RuntimeError("feed down")),
    )


_OWED_COMPLETIONS = [
    pytest.param(
        "disabled",
        lambda user_id: PrincipalEndNotToldError(user_id, "disabled", "administrator A", RuntimeError("feed down")),
        "principal usr-2 was disabled; administrator A is not yet told: feed down",
        id="a disable's reader not told",
    ),
    pytest.param(
        "disabled",
        lambda user_id: PrincipalEndNotCompleteError(user_id, "disabled", TimeoutError("vendor revocation timed out")),
        "principal usr-2 was disabled; its end is not yet complete: vendor revocation timed out",
        id="a disable's step not done",
    ),
    pytest.param(
        "disabled",
        lambda user_id: EnforcementNotRefreshedError(user_id, "disabled", ConnectionError("redis down")),
        "principal usr-2 was disabled; its enforcement is not yet refreshed: redis down",
        id="a disable's enforcement not refreshed",
    ),
    pytest.param(
        "disabled",
        lambda user_id: PolicyHistoryNotWrittenError(user_id, "disabled", ConnectionError("versioned store down")),
        "principal usr-2 was disabled; its policy's version history is not yet written: versioned store down",
        id="a disable's version history not written",
    ),
    pytest.param(
        "removed",
        lambda user_id: PrincipalEndNotToldError(user_id, "removed", "administrator A", RuntimeError("feed down")),
        "principal usr-2 was removed; administrator A is not yet told: feed down",
        id="a removal's reader not told",
    ),
    pytest.param(
        "removed",
        lambda user_id: OwnedKeysNotRevokedError(user_id, RuntimeError("identity provider down")),
        "principal usr-2 was removed; its owned keys are not all revoked: identity provider down",
        id="a removal's owned keys not revoked",
    ),
    pytest.param(
        "removed",
        lambda user_id: EnforcementNotRefreshedError(user_id, "removed", ConnectionError("redis down")),
        "principal usr-2 was removed; its enforcement is not yet refreshed: redis down",
        id="a removal's enforcement not refreshed",
    ),
]


@pytest.mark.parametrize(("ended", "owed", "text"), _OWED_COMPLETIONS)
async def test_invoke_answers_503_for_an_end_that_landed_owing_its_completion_after_the_provider_finished_its_steps(
    monkeypatch: pytest.MonkeyPatch,
    ended: Literal["disabled", "removed"],
    owed: Callable[[str], CompletionOwedError],
    text: str,
) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    _ends_landed_owing(monkeypatch, owed)
    provider = _EndingProvider(ended)
    record_active_auth_provider("neutral", provider)

    with pytest.raises(CompletionOwedError) as raised:
        await member_actions_ops.invoke_member_action(
            action_key=_encode_action_key("neutral", "poke"),
            target_handle=_encode_handle("neutral", "usr-2"),
            input={"reason": "x"},
        )

    assert type(raised.value) is type(owed("usr-2"))
    assert raised.value.status == 503
    assert str(raised.value) == text
    assert provider.later_steps == ["sessions of usr-2 deleted", f"usr-2 marked {ended}"]


async def test_invoke_answers_the_provider_s_own_refusal_over_an_end_that_landed_untold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    _ends_landed_owing(
        monkeypatch,
        lambda user_id: PrincipalEndNotToldError(user_id, "removed", "administrator A", RuntimeError("feed down")),
    )
    provider = _EndingProvider("removed", then_raise=MemberActionConflictError("the row moved"))
    record_active_auth_provider("neutral", provider)

    with pytest.raises(ConflictError, match=r"^the row moved$") as raised:
        await member_actions_ops.invoke_member_action(
            action_key=_encode_action_key("neutral", "poke"),
            target_handle=_encode_handle("neutral", "usr-2"),
            input={"reason": "x"},
        )

    assert raised.value.status == 409
    assert provider.later_steps == ["sessions of usr-2 deleted"]
    provider_refusal = raised.value.__cause__
    assert isinstance(provider_refusal, MemberActionConflictError)
    assert isinstance(provider_refusal.__context__, PrincipalEndNotToldError)
    assert (
        str(provider_refusal.__context__) == "principal usr-2 was removed; administrator A is not yet told: feed down"
    )


def _invoke_request(body: dict[str, Any]) -> Request:
    """A minimal ASGI request carrying ``body`` as JSON, for driving the invoke route's handler."""
    payload = json.dumps(body).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth/member-actions/invoke",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "path_params": {},
    }
    return Request(scope, receive)


def _invoke_route() -> Callable[[Request], Awaitable[Response]]:
    return register_operation_route(
        _SpecApp(),
        operation_metadata_of(member_actions_ops.invoke_member_action),
        path="/api/auth/member-actions/invoke",
        method="POST",
        action="fenced",
        door=TEST_ROUTES_DOOR.name,
    )


async def _poke_member(target: str) -> Response:
    return await _invoke_route()(
        _invoke_request(
            {
                "action_key": _encode_action_key("neutral", "poke"),
                "target_handle": _encode_handle("neutral", target),
                "input": {"reason": "x"},
            }
        )
    )


class _RoleGivingProvider(_NeutralActionsProvider):
    """A provider whose member action gives its target the ``viewer`` role through the platform's seam."""

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        assert target is not None
        await SkeletonAccountsAdminServices().apply_role(target, "viewer")
        return _PokeResult(link=target)


async def test_the_invoke_route_answers_the_marked_503_for_a_role_that_landed_unrefreshed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    store = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: store)
    pg = install_access_control_pg(monkeypatch, FakeAccessControlPg())
    await seed_default_roles()
    pg.add_policy("usr-2", scopes=["read"])

    async def down() -> None:
        raise ConnectionError("redis down")

    monkeypatch.setattr(policy_version, "bump_policy_version", down)
    record_active_auth_provider("neutral", _RoleGivingProvider(_empty()))

    response = await _poke_member("usr-2")

    assert response.status_code == 503
    assert json.loads(bytes(response.body)) == {
        "error": "principal usr-2 was given the role viewer; its enforcement is not yet refreshed: redis down",
        "completion_owed": True,
    }
    assert pg.policy_body("usr-2")["policy_data"]["role"] == "viewer"


class _VendorRefusedError(OperationError):
    """A provider's own failure of the service it delegates to."""

    status: ClassVar[int] = 502


async def test_the_invoke_route_answers_the_declared_502_with_the_providers_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    refused = _VendorRefusedError("the vendor refused: no such organization")
    record_active_auth_provider("neutral", _NeutralActionsProvider(_empty(), invoke_error=refused))

    response = await _poke_member("usr-2")

    assert response.status_code == 502
    assert json.loads(bytes(response.body)) == {"error": "the vendor refused: no such organization"}
    assert response.status_code in {
        error.status for error in operation_metadata_of(member_actions_ops.invoke_member_action).error_classes
    }


async def test_the_invoke_route_answers_the_503_body_for_an_end_that_landed_untold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_caller_as_admin(monkeypatch, member_actions_ops)
    _end_landed_untold(monkeypatch)
    provider = _EndingProvider()
    record_active_auth_provider("neutral", provider)

    response = await _poke_member("usr-2")

    assert response.status_code == 503
    assert json.loads(bytes(response.body)) == {
        "error": "principal usr-2 was disabled; administrator A is not yet told: feed down",
        "completion_owed": True,
    }
    assert provider.later_steps == ["sessions of usr-2 deleted", "usr-2 marked disabled"]
