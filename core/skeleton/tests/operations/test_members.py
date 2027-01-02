"""The directory of every person.

``list_members`` fans out over the CURRENT epoch's recorded accounts providers and
wraps each provider's :class:`MemberListing` into the aggregated :class:`MemberDirectory`,
joining each member principal's display name, access-control ``disabled`` state and the role
it holds from the platform's own records, then lists every ``human`` principal no provider
names as its own person's row. A NEUTRAL accounts provider — neither of the shipped implementations — proves another
accounts provider appears in Members as-is: the aggregation reads only the generic contract
seam, so nothing in the platform names or shapes itself around one provider.

The admin fence (``require_admin``) and its loud propagation of a provider error are
covered here too.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import BaseModel
from tai42_contract.access_control.identity import AuthIdentity
from tai42_contract.accounts import (
    AccountsProvider,
    InviteEntry,
    LoginMethod,
    MemberAction,
    MemberEntry,
    MemberListing,
)
from tai42_contract.accounts.models import SessionRevocation

from tai42_skeleton.operations import members as members_ops
from tai42_skeleton.operations.errors import ForbiddenError

from .._fakes.resolved_caller import resolve_caller_as_admin, resolve_caller_as_editor
from .._process_app import record_active_auth_provider

pytestmark = pytest.mark.usefixtures("active_auth_providers")


class _NeutralAccounts(AccountsProvider):
    """An accounts provider owned by neither shipped implementation.

    It supplies its people and invitations straight through the contract seam, so the
    aggregation can surface them with no platform change — the proof the Members listing
    is agnostic to each accounts implementation.
    """

    def __init__(
        self,
        listing: MemberListing,
        *,
        list_raises: bool = False,
        display_name: str = "Alpha",
        invited: list[MemberEntry] | None = None,
    ) -> None:
        self._listing = listing
        self._invited = invited or []
        self._list_raises = list_raises
        self._display_name = display_name

    async def validate_token(self, token: str) -> AuthIdentity | None:  # pragma: no cover - unused
        return None

    def login_methods(self) -> list[LoginMethod]:  # pragma: no cover - unused
        return []

    async def list_members(self) -> MemberListing:
        if self._list_raises:
            raise RuntimeError("provider store down")
        return self._listing

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        owned = [*self._listing.members, *self._invited]
        return next((m for m in owned if principal_id in m.principal_ids), None)

    def display_name(self) -> str:
        return self._display_name

    def member_actions(self) -> list[MemberAction]:  # pragma: no cover - unused
        return []

    async def invoke_member_action(  # pragma: no cover - unused
        self, action_id: str, *, target: str | None, payload: BaseModel
    ) -> BaseModel:
        raise ValueError(action_id)

    async def revoke_session(self, token: str) -> SessionRevocation | None:  # pragma: no cover - unused
        return None


def _member(id_: str, *, principal_ids: list[str] | None = None) -> MemberEntry:
    return MemberEntry(
        id=id_, email=f"{id_}@x.test", created_at=datetime.now(UTC), principal_ids=principal_ids or [id_]
    )


def _invite(id_: str) -> InviteEntry:
    now = datetime.now(UTC)
    return InviteEntry(id=id_, email=f"{id_}@x.test", role="viewer", created_at=now, expires_at=now)


@pytest.fixture
def principal_roles() -> dict[str, str | None]:
    """A ``{user_id: role}`` stand-in for the role each stored principal holds (``None`` when unset)."""
    return {}


@pytest.fixture
def role_reads() -> list[tuple[str, ...]]:
    """Every ``principal_roles`` call the join makes, as the tuple of ids it asked for."""
    return []


_CREATED = datetime(2026, 1, 2, tzinfo=UTC)


@pytest.fixture
def principal_kinds() -> dict[str, tuple[str, str]]:
    """A ``{user_id: (kind, display_name)}`` stand-in for each stored principal; ``human`` and its id by default."""
    return {}


@pytest.fixture
def principal_store(
    monkeypatch: pytest.MonkeyPatch,
    principal_roles: dict[str, str | None],
    role_reads: list[tuple[str, ...]],
    principal_kinds: dict[str, tuple[str, str]],
) -> dict[str, bool]:
    """A ``{user_id: disabled}`` stand-in for the platform principal store the join reads."""
    store: dict[str, bool] = {}

    async def _list_principals() -> list[dict[str, Any]]:
        return [
            {
                "user_id": user_id,
                "kind": principal_kinds.get(user_id, ("human", user_id))[0],
                "display_name": principal_kinds.get(user_id, ("human", user_id))[1],
                "created_by": None,
                "disabled": disabled,
                "created_at": _CREATED,
            }
            for user_id, disabled in store.items()
        ]

    async def _principal_roles(user_ids: list[str]) -> dict[str, str | None]:
        role_reads.append(tuple(user_ids))
        return {user_id: principal_roles.get(user_id) for user_id in user_ids if user_id in store}

    monkeypatch.setattr(members_ops.management, "list_principals", _list_principals)
    monkeypatch.setattr(members_ops.roles, "principal_roles", _principal_roles)
    return store


@pytest.fixture
def admin_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve_caller_as_admin(monkeypatch, members_ops)


@pytest.fixture
def non_admin_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    resolve_caller_as_editor(monkeypatch, members_ops)


async def test_empty_registry_lists_nothing(admin_caller: None, principal_store: dict[str, bool]) -> None:
    directory = await members_ops.list_members()
    assert directory.members == []
    assert directory.invites == []


async def test_neutral_provider_members_and_invites_appear_as_is(
    admin_caller: None, principal_store: dict[str, bool]
) -> None:
    principal_store["usr-1"] = False
    record_active_auth_provider(
        "neutral",
        _NeutralAccounts(MemberListing(members=[_member("usr-1")], invites=[_invite("usr-2")])),
    )
    directory = await members_ops.list_members()
    assert [m.id for m in directory.members] == ["usr-1"]
    assert [i.id for i in directory.invites] == ["usr-2"]


async def test_two_providers_concatenate_in_name_order(admin_caller: None, principal_store: dict[str, bool]) -> None:
    principal_store.update({"a-mem": False, "b-mem": False})
    record_active_auth_provider(
        "bravo", _NeutralAccounts(MemberListing(members=[_member("b-mem")], invites=[_invite("b-inv")]))
    )
    record_active_auth_provider(
        "alpha", _NeutralAccounts(MemberListing(members=[_member("a-mem")], invites=[_invite("a-inv")]))
    )
    directory = await members_ops.list_members()
    # Name-sorted provider order: alpha before bravo, members and invites kept separate.
    assert [m.id for m in directory.members] == ["a-mem", "b-mem"]
    assert [i.id for i in directory.invites] == ["a-inv", "b-inv"]


async def test_every_row_carries_its_own_providers_declared_name(
    admin_caller: None, principal_store: dict[str, bool]
) -> None:
    principal_store.update({"a-mem": False, "b-mem": False})
    record_active_auth_provider(
        "first",
        _NeutralAccounts(MemberListing(members=[_member("a-mem")], invites=[_invite("a-inv")]), display_name="Alpha"),
    )
    record_active_auth_provider(
        "second",
        _NeutralAccounts(MemberListing(members=[_member("b-mem")], invites=[_invite("b-inv")]), display_name="Beta"),
    )
    directory = await members_ops.list_members()
    # The row carries the provider's declared display name, never its registry name.
    assert [(m.id, m.provider_name) for m in directory.members] == [("a-mem", "Alpha"), ("b-mem", "Beta")]
    assert [(i.id, i.provider_name) for i in directory.invites] == [("a-inv", "Alpha"), ("b-inv", "Beta")]


async def test_provider_error_propagates(admin_caller: None, principal_store: dict[str, bool]) -> None:
    record_active_auth_provider("neutral", _NeutralAccounts(MemberListing(members=[], invites=[]), list_raises=True))
    with pytest.raises(RuntimeError, match="provider store down"):
        await members_ops.list_members()


async def test_non_admin_is_refused(non_admin_caller: None, principal_store: dict[str, bool]) -> None:
    record_active_auth_provider("neutral", _NeutralAccounts(MemberListing(members=[_member("usr-1")], invites=[])))
    with pytest.raises(ForbiddenError):
        await members_ops.list_members()


async def test_a_row_carries_each_principals_role_and_no_row_role_when_they_differ(
    admin_caller: None, principal_store: dict[str, bool], principal_roles: dict[str, str | None]
) -> None:
    principal_store.update({"p-view": False, "p-admin": False})
    principal_roles.update({"p-view": "viewer", "p-admin": "admin"})
    record_active_auth_provider(
        "neutral",
        _NeutralAccounts(MemberListing(members=[_member("split", principal_ids=["p-view", "p-admin"])], invites=[])),
    )

    row = (await members_ops.list_members()).members[0]

    assert [(p.user_id, p.role) for p in row.principals] == [("p-view", "viewer"), ("p-admin", "admin")]
    assert row.role is None


async def test_a_row_role_is_the_one_role_every_principal_holds(
    admin_caller: None, principal_store: dict[str, bool], principal_roles: dict[str, str | None]
) -> None:
    principal_store.update({"p-a": False, "p-b": True})
    principal_roles.update({"p-a": "editor", "p-b": "editor"})
    record_active_auth_provider(
        "neutral", _NeutralAccounts(MemberListing(members=[_member("one", principal_ids=["p-a", "p-b"])], invites=[]))
    )

    row = (await members_ops.list_members()).members[0]

    assert [p.role for p in row.principals] == ["editor", "editor"]
    assert row.role == "editor"


async def test_a_row_role_is_none_when_no_principal_holds_a_role_from_a_template(
    admin_caller: None, principal_store: dict[str, bool], principal_roles: dict[str, str | None]
) -> None:
    principal_store.update({"p-a": False, "p-b": False})
    principal_roles.update({"p-a": None, "p-b": None})
    record_active_auth_provider(
        "neutral", _NeutralAccounts(MemberListing(members=[_member("raw", principal_ids=["p-a", "p-b"])], invites=[]))
    )

    row = (await members_ops.list_members()).members[0]

    assert [p.role for p in row.principals] == [None, None]
    assert row.role is None


async def test_the_roles_of_every_member_principal_are_read_in_one_call(
    admin_caller: None, principal_store: dict[str, bool], role_reads: list[tuple[str, ...]]
) -> None:
    principal_store.update({"a-1": False, "a-2": False, "b-1": False})
    record_active_auth_provider(
        "bravo", _NeutralAccounts(MemberListing(members=[_member("b", principal_ids=["b-1"])], invites=[]))
    )
    record_active_auth_provider(
        "alpha", _NeutralAccounts(MemberListing(members=[_member("a", principal_ids=["a-1", "a-2"])], invites=[]))
    )

    await members_ops.list_members()

    assert role_reads == [("a-1", "a-2", "b-1")]


async def test_a_member_whose_principal_is_gone_keeps_its_row_and_its_actions(
    admin_caller: None, principal_store: dict[str, bool], caplog: pytest.LogCaptureFixture
) -> None:
    principal_store["p-here"] = False
    gone = MemberEntry(
        id="gone", email="gone@x.test", created_at=datetime.now(UTC), principal_ids=["p-gone"], actions=["remove"]
    )
    half = _member("half", principal_ids=["p-here", "p-lost"])
    record_active_auth_provider("neutral", _NeutralAccounts(MemberListing(members=[gone, half], invites=[])))

    rows = {row.id: row for row in (await members_ops.list_members()).members}

    assert (rows["gone"].principals, rows["gone"].disabled, rows["gone"].role) == ([], True, None)
    assert rows["gone"].handle is not None
    assert len(rows["gone"].action_keys) == 1
    assert [p.user_id for p in rows["half"].principals] == ["p-here"]
    assert rows["half"].disabled is False
    assert [r.levelname for r in caplog.records if "holds no such principal" in r.getMessage()] == ["WARNING"] * 2


async def test_a_member_principal_removed_between_the_two_reads_is_left_out(
    admin_caller: None, principal_store: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    principal_store["p-gone"] = False

    async def _no_roles(user_ids: list[str]) -> dict[str, str | None]:
        return {}

    monkeypatch.setattr(members_ops.roles, "principal_roles", _no_roles)
    record_active_auth_provider(
        "neutral", _NeutralAccounts(MemberListing(members=[_member("m", principal_ids=["p-gone"])], invites=[]))
    )

    assert [(row.id, row.principals) for row in (await members_ops.list_members()).members] == [("m", [])]


async def test_every_principal_state_carries_its_display_name(
    admin_caller: None, principal_store: dict[str, bool], principal_kinds: dict[str, tuple[str, str]]
) -> None:
    principal_store.update({"p-a": False, "p-b": False})
    principal_kinds.update({"p-a": ("human", "Ada"), "p-b": ("human", "Bea")})
    record_active_auth_provider(
        "neutral", _NeutralAccounts(MemberListing(members=[_member("m", principal_ids=["p-a", "p-b"])], invites=[]))
    )

    row = (await members_ops.list_members()).members[0]

    assert [(p.user_id, p.display_name) for p in row.principals] == [("p-a", "Ada"), ("p-b", "Bea")]


async def test_a_human_no_provider_lists_has_its_own_row_after_the_providers_rows_in_display_name_order(
    admin_caller: None,
    principal_store: dict[str, bool],
    principal_kinds: dict[str, tuple[str, str]],
    principal_roles: dict[str, str | None],
) -> None:
    principal_store.update({"listed": False, "hand-z": True, "hand-a": False})
    principal_kinds.update({"listed": ("human", "Listed"), "hand-z": ("human", "Zed"), "hand-a": ("human", "Amy")})
    principal_roles.update({"listed": "viewer", "hand-z": None, "hand-a": "editor"})
    record_active_auth_provider(
        "neutral", _NeutralAccounts(MemberListing(members=[_member("m", principal_ids=["listed"])], invites=[]))
    )

    members = (await members_ops.list_members()).members

    assert [row.id for row in members] == ["m", "hand-a", "hand-z"]
    amy = members[1]
    assert amy.model_dump() == {
        "id": "hand-a",
        "email": None,
        "role": "editor",
        "created_at": _CREATED,
        "principals": [{"user_id": "hand-a", "display_name": "Amy", "disabled": False, "role": "editor"}],
        "disabled": False,
        "handle": None,
        "provider_name": None,
        "action_keys": [],
    }
    assert members[2].disabled is True
    assert members[2].role is None


async def test_an_invited_person_whose_principal_exists_has_the_invite_row_alone(
    admin_caller: None, principal_store: dict[str, bool]
) -> None:
    principal_store.update({"usr-invited": False, "hand": False})
    record_active_auth_provider(
        "neutral",
        _NeutralAccounts(MemberListing(members=[], invites=[_invite("usr-invited")]), invited=[_member("usr-invited")]),
    )

    directory = await members_ops.list_members()

    assert [row.id for row in directory.invites] == ["usr-invited"]
    assert [(row.id, row.provider_name) for row in directory.members] == [("hand", None)]


async def test_a_service_principal_and_the_deployment_s_own_have_no_row(
    admin_caller: None, principal_store: dict[str, bool], principal_kinds: dict[str, tuple[str, str]]
) -> None:
    principal_store.update({"svc": False, "deployment": False, "hand": False})
    principal_kinds.update(
        {"svc": ("service", "CI"), "deployment": ("deployment", "Deployment"), "hand": ("human", "H")}
    )

    members = (await members_ops.list_members()).members

    assert [row.id for row in members] == ["hand"]


async def test_the_hand_provisioned_persons_roles_join_the_one_role_read(
    admin_caller: None, principal_store: dict[str, bool], role_reads: list[tuple[str, ...]]
) -> None:
    principal_store.update({"a-1": False, "hand": False})
    record_active_auth_provider(
        "alpha", _NeutralAccounts(MemberListing(members=[_member("a", principal_ids=["a-1"])], invites=[]))
    )

    await members_ops.list_members()

    assert role_reads == [("a-1", "hand")]


async def test_a_hand_provisioned_person_removed_between_the_two_reads_has_no_row(
    admin_caller: None, principal_store: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    principal_store.update({"hand-kept": False, "hand-gone": False})
    read_roles = members_ops.roles.principal_roles

    async def _removed_before_the_role_read(user_ids: list[str]) -> dict[str, str | None]:
        principal_store.pop("hand-gone")
        return await read_roles(user_ids)

    monkeypatch.setattr(members_ops.roles, "principal_roles", _removed_before_the_role_read)

    members = (await members_ops.list_members()).members

    assert [row.id for row in members] == ["hand-kept"]
