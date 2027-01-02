"""The ``AccountsAdminServices`` seam: a stand-in accounts provider reaches the guarded methods.

The stand-in receives the services as ``settings.admin`` exactly as any accounts-provider
factory does (installed by ``AuthAdapter``), never by importing the application, and
drives the three guarded methods and ``principal_roles``. The last enabled admin
principal is refused with the contract's ``LastAdminError``; nothing is written. Its suspend
passes its own credential write, which runs inside the guarded change.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

import pytest
from tai42_contract.accounts import AccountsAdminServices
from tai42_contract.accounts.errors import LastAdminError

from tai42_skeleton.access_control.adapter import AuthAdapter
from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.role_surface import seed_default_roles
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.versioning import store as versioning_module

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._identity_provider import install_sole_identity_provider
from .conftest import FakeAccessControlPg, FakeRedis, SpyApiKeyProvider, install_access_control_redis


class _StandInDirectory:
    """A neutral accounts provider stand-in: it keeps its people by id and delegates every
    principal change to the services it was handed.

    It keeps its own suspended flag per person, written as the suspend's credential write; the
    write records what ``look`` answers of the person's principal when it runs, and raises
    ``write_fault`` where one is set.
    """

    def __init__(self, settings: Any, look: Callable[[str], Any]) -> None:
        self._admin: AccountsAdminServices = settings.admin
        self._look = look
        self.suspended: set[str] = set()
        self.seen_at_write: list[Any] = []
        self.write_fault: Exception | None = None

    def acting(self) -> str | None:
        return self._admin.acting_principal()

    async def admit(self, person: str, role: str) -> None:
        await self._admin.create_principal(
            person, kind="human", display_name=person, created_by=self.acting(), role=role
        )

    async def change_role(self, person: str, role: str) -> None:
        await self._admin.apply_role(person, role)

    async def suspend(self, person: str) -> None:
        await self._admin.set_user_disabled(person, True, credential_write=partial(self._mark_suspended, person))

    async def _mark_suspended(self, person: str) -> None:
        self.seen_at_write.append(self._look(person))
        if self.write_fault is not None:
            raise self.write_fault
        self.suspended.add(person)

    async def forget(self, person: str) -> None:
        await self._admin.remove_policy(person, None)

    async def roles_of(self, people: list[str]) -> Mapping[str, str | None]:
        return await self._admin.principal_roles(people)


@pytest.fixture(autouse=True)
def _wire(monkeypatch: pytest.MonkeyPatch) -> None:
    mem = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    install_access_control_redis(monkeypatch, FakeRedis(strings={}))

    spy = SpyApiKeyProvider()
    install_sole_identity_provider(spy)


@pytest.fixture
def directory(pg: FakeAccessControlPg) -> _StandInDirectory:
    settings = AccessControlSettings()
    AuthAdapter(settings)
    assert isinstance(settings.admin, AccountsAdminServices)
    return _StandInDirectory(settings, look=lambda person: pg.principal(person)["disabled"])


def _admin_principal(pg: FakeAccessControlPg, user_id: str) -> None:
    pg.add_principal(user_id, kind="human", display_name=user_id)
    pg.add_policy(user_id, scopes=["*"])


async def test_the_last_admin_is_refused_on_every_guarded_method(
    pg: FakeAccessControlPg, directory: _StandInDirectory
) -> None:
    await seed_default_roles()
    _admin_principal(pg, "person-1")
    with pytest.raises(LastAdminError):
        await directory.change_role("person-1", "viewer")
    with pytest.raises(LastAdminError):
        await directory.suspend("person-1")
    with pytest.raises(LastAdminError):
        await directory.forget("person-1")
    assert pg.policy_body("person-1") == {"scopes": ["*"], "policy_data": {}, "condition": None}
    assert pg.principal("person-1")["disabled"] is False
    assert directory.seen_at_write == []


async def test_with_another_admin_every_guarded_method_passes(
    pg: FakeAccessControlPg, directory: _StandInDirectory
) -> None:
    await seed_default_roles()
    for person in ("person-1", "person-2", "person-3", "keeper"):
        _admin_principal(pg, person)
    await directory.change_role("person-1", "viewer")
    await directory.suspend("person-2")
    await directory.forget("person-3")
    assert pg.policy_body("person-1")["policy_data"] == {ROLE_POINTER_KEY: "viewer"}
    assert pg.principal("person-2")["disabled"] is True
    assert pg.principal("person-3") is None


async def test_roles_are_read_through_the_seam(pg: FakeAccessControlPg, directory: _StandInDirectory) -> None:
    await seed_default_roles()
    _admin_principal(pg, "person-1")
    _admin_principal(pg, "person-2")
    await directory.change_role("person-2", "editor")
    assert await directory.roles_of(["person-1", "person-2", "nobody"]) == {"person-1": "admin", "person-2": "editor"}


async def test_a_person_created_through_the_seam_by_an_administrator_s_key_names_the_administrator(
    pg: FakeAccessControlPg, directory: _StandInDirectory
) -> None:
    await seed_default_roles()
    with bound_caller_identity("person-1-key", owner="person-1", is_admin=True):
        await directory.admit("person-2", "viewer")
    assert pg.principal("person-2")["created_by"] == "person-1"


async def test_nobody_acts_where_no_caller_is_bound(directory: _StandInDirectory) -> None:
    assert directory.acting() is None


async def test_the_provider_s_credential_write_runs_after_the_principal_s_change_inside_the_call(
    pg: FakeAccessControlPg, directory: _StandInDirectory
) -> None:
    await seed_default_roles()
    _admin_principal(pg, "keeper")
    _admin_principal(pg, "person-1")
    await directory.suspend("person-1")
    assert directory.seen_at_write == [True]
    assert directory.suspended == {"person-1"}
    assert pg.principal("person-1")["disabled"] is True


async def test_a_raising_credential_write_leaves_the_principal_enabled_and_propagates(
    pg: FakeAccessControlPg, directory: _StandInDirectory
) -> None:
    await seed_default_roles()
    _admin_principal(pg, "keeper")
    _admin_principal(pg, "person-1")
    directory.write_fault = RuntimeError("credential store down")
    with pytest.raises(RuntimeError, match=r"^credential store down$"):
        await directory.suspend("person-1")
    assert directory.seen_at_write == [True]
    assert directory.suspended == set()
    assert pg.principal("person-1")["disabled"] is False
