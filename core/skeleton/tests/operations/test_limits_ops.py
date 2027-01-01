"""The per-person settings: the person a principal belongs to, the one read every seam makes, and the limits doors.

A NEUTRAL accounts provider — neither shipped implementation — holds a member of two principals
and a member of one, so the person join is proven on the contract seam alone.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError
from tai42_contract.access_control.identity import AuthIdentity, IdentityProvider
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.accounts import AccountsProvider, LoginMethod, MemberAction, MemberEntry, MemberListing
from tai42_contract.accounts.models import SessionRevocation
from tai42_contract.errors import UnavailableError
from tai42_kit.settings import reset_all_settings
from tests._fakes.person_limits import MemoryPersonLimits

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.principal_lifecycle import SkeletonAccountsAdminServices
from tai42_skeleton.operations._authority import Caller
from tai42_skeleton.operations.errors import BadRequestError, ForbiddenError, OperationFailedError
from tai42_skeleton.operations.limits import doors as doors_module
from tai42_skeleton.operations.limits import person as person_module
from tai42_skeleton.operations.limits import usage as usage_module
from tai42_skeleton.operations.limits.defaults import LIFETIME_SECONDS_MAX, person_settings_defaults
from tai42_skeleton.operations.limits.effective import effective_limits
from tai42_skeleton.operations.limits.person import PersonNotFoundError
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.operations.limits.usage import CountedLimit

pytestmark = pytest.mark.usefixtures("active_auth_providers")


class _NeutralMembers(AccountsProvider):
    """An accounts provider owning the members it is given; counts every ``member_of`` it answers."""

    def __init__(self, *members: MemberEntry) -> None:
        self._members = list(members)
        self.asked: list[str] = []

    async def validate_token(self, token: str) -> AuthIdentity | None:  # pragma: no cover - unused
        return None

    def login_methods(self) -> list[LoginMethod]:  # pragma: no cover - unused
        return []

    def display_name(self) -> str:  # pragma: no cover - unused
        return "Neutral"

    async def list_members(self) -> MemberListing:
        return MemberListing(members=self._members, invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        self.asked.append(principal_id)
        return next((member for member in self._members if principal_id in member.principal_ids), None)

    def member_actions(self) -> list[MemberAction]:  # pragma: no cover - unused
        return []

    async def invoke_member_action(
        self, action_id: str, *, target: str | None, payload: BaseModel
    ) -> BaseModel:  # pragma: no cover - unused
        raise ValueError(action_id)

    async def revoke_session(self, token: str) -> SessionRevocation | None:  # pragma: no cover - unused
        return None


def _member(member_id: str, *principal_ids: str) -> MemberEntry:
    return MemberEntry(
        id=member_id, email=f"{member_id}@x.test", created_at=datetime.now(UTC), principal_ids=list(principal_ids)
    )


TWO = _member("m-two", "p-a", "p-b")
ONE = _member("m-one", "p-c")


class _PrincipalRows:
    """The principal store's rows the person join reads, ``{user_id: kind}``."""

    def __init__(self, rows: dict[str, str]) -> None:
        self._rows = rows

    async def get_principal(self, user_id: str) -> dict[str, Any] | None:
        kind = self._rows.get(user_id)
        return None if kind is None else {"user_id": user_id, "kind": kind}


@pytest.fixture
def neutral(active_auth_providers: dict[str, IdentityProvider]) -> _NeutralMembers:
    provider = _NeutralMembers(TWO, ONE)
    active_auth_providers["neutral"] = provider
    return provider


@pytest.fixture(autouse=True)
def principals(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    rows = {"p-a": "human", "p-b": "human", "p-c": "human", "hand": "human", "svc": "service"}
    monkeypatch.setattr(person_module, "access_control_store", lambda: _PrincipalRows(rows))
    return rows


@pytest.fixture
def admin(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _admin() -> Caller:
        return Caller(caller_id="root", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    monkeypatch.setattr(doors_module, "resolve_caller", _admin)


#: How many of each counted limit's things the ``counts`` fixture answers for one principal.
_PER_PRINCIPAL: dict[CountedLimit, int] = {
    "max_open_sessions": 1,
    "max_agents": 2,
    "max_publications": 3,
    "max_apps": 4,
}


@pytest.fixture
def counts(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[tuple[str, ...]]]:
    """Registered counts that answer the number of principals counted over, recording each call."""
    calls: dict[str, list[tuple[str, ...]]] = {limit: [] for limit in _PER_PRINCIPAL}

    def _count(limit: str, per_principal: int):
        async def count(principal_ids: Sequence[str]) -> int:
            calls[limit].append(tuple(principal_ids))
            return per_principal * len(principal_ids)

        return count

    monkeypatch.setattr(usage_module, "_COUNTS", {})
    for limit, per_principal in _PER_PRINCIPAL.items():
        usage_module.register_usage_count(limit, _count(limit, per_principal))
    return calls


# -- the person and the one read --------------------------------------------------


async def test_a_member_s_principals_share_one_person_and_the_defaults(neutral: _NeutralMembers) -> None:
    for principal in ("p-a", "p-b"):
        limits = await effective_limits(principal)
        assert limits.person.key == "m-two"
        assert limits.person.principal_ids == ("p-a", "p-b")
        assert limits.values.model_dump() == {
            "max_open_sessions": 5,
            "max_agents": 20,
            "max_lifetime_seconds": 604800,
            "network_reach": "open",
            "environment_reach": "custom",
            "share_with_everyone": True,
            "max_publications": 20,
            "max_apps": 5,
            "max_publication_version_bytes": 268435456,
            "publish_not_live": False,
        }


async def test_the_override_overrides_field_by_field(
    neutral: _NeutralMembers, person_limits: MemoryPersonLimits
) -> None:
    person_limits.rows["m-two"] = PersonLimitsOverride(
        max_open_sessions=2, network_reach="tools-only", environment_reach="base"
    )
    values = (await effective_limits("p-b")).values
    assert (values.max_open_sessions, values.network_reach, values.max_agents) == (2, "tools-only", 20)
    assert values.environment_reach == "base"
    others = (await effective_limits("p-c")).values
    assert (others.network_reach, others.environment_reach) == ("open", "custom")


async def test_the_defaults_are_read_at_each_use(monkeypatch: pytest.MonkeyPatch, neutral: _NeutralMembers) -> None:
    monkeypatch.setenv("TAI_SESSIONS_NETWORK_REACH", "tools-only")
    monkeypatch.setenv("TAI_SESSIONS_MAX_OPEN_PER_PERSON", "9")
    monkeypatch.setenv("TAI_AGENTS_ENVIRONMENT_REACH", "base")
    reset_all_settings()
    values = (await effective_limits("p-c")).values
    assert (values.network_reach, values.max_open_sessions) == ("tools-only", 9)
    assert values.environment_reach == "base"


async def test_the_publication_defaults_are_read_from_their_settings(
    monkeypatch: pytest.MonkeyPatch, neutral: _NeutralMembers
) -> None:
    monkeypatch.setenv("TAI_PUBLICATIONS_MAX_PER_PERSON", "8")
    monkeypatch.setenv("TAI_PUBLICATIONS_MAX_APPS_PER_PERSON", "2")
    monkeypatch.setenv("TAI_PUBLICATIONS_MAX_VERSION_BYTES", "1000")
    monkeypatch.setenv("TAI_PUBLICATIONS_NOT_LIVE_PER_PERSON", "true")
    reset_all_settings()
    values = (await effective_limits("p-c")).values
    assert (values.max_publications, values.max_apps) == (8, 2)
    assert (values.max_publication_version_bytes, values.publish_not_live) == (1000, True)


def test_a_default_environment_reach_the_setting_does_not_admit_is_refused_at_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAI_AGENTS_ENVIRONMENT_REACH", "open")
    reset_all_settings()
    with pytest.raises(ValidationError):
        person_settings_defaults()


async def test_every_active_provider_is_asked_once_per_read(
    active_auth_providers: dict[str, IdentityProvider], neutral: _NeutralMembers
) -> None:
    other = _NeutralMembers()
    active_auth_providers["other"] = other
    await effective_limits("p-a")
    assert neutral.asked == ["p-a"]
    assert other.asked == ["p-a"]


async def test_twoproviders_claiming_one_principal_are_refused(
    active_auth_providers: dict[str, IdentityProvider], neutral: _NeutralMembers
) -> None:
    active_auth_providers["rival"] = _NeutralMembers(_member("m-rival", "p-a"))
    with pytest.raises(UnavailableError) as caught:
        await effective_limits("p-a")
    assert str(caught.value) == "principal p-a is claimed by two accounts providers: neutral, rival"


async def test_an_unclaimed_human_is_a_person_of_one(person_limits: MemoryPersonLimits) -> None:
    person_limits.rows["hand"] = PersonLimitsOverride(max_agents=1)
    limits = await effective_limits("hand")
    assert (limits.person.key, limits.person.principal_ids, limits.values.max_agents) == ("hand", ("hand",), 1)


@pytest.mark.parametrize("principal", ["svc", DEPLOYMENT_PRINCIPAL])
async def test_a_principal_that_is_no_person_s_takes_the_defaults(
    principal: str, person_limits: MemoryPersonLimits
) -> None:
    person_limits.rows[principal] = PersonLimitsOverride(max_agents=1)
    limits = await effective_limits(principal)
    assert (limits.person.key, limits.person.principal_ids, limits.values.max_agents) == (None, (principal,), 20)


async def test_an_id_no_principal_bears_is_refused() -> None:
    with pytest.raises(PersonNotFoundError) as caught:
        await effective_limits("ghost")
    assert str(caught.value) == "person ghost does not exist"


# -- GET /api/me/limits -------------------------------------------------------------


async def test_my_limits_carry_the_person_s_counts_and_network_reach(
    monkeypatch: pytest.MonkeyPatch,
    neutral: _NeutralMembers,
    person_limits: MemoryPersonLimits,
    counts: dict[str, list[tuple[str, ...]]],
) -> None:
    person_limits.rows["m-two"] = PersonLimitsOverride(
        max_agents=7, network_reach="tools-only", share_with_everyone=False, max_apps=9, publish_not_live=True
    )
    monkeypatch.setattr(doors_module, "acting_principal", lambda: "p-b")
    mine = await doors_module.get_my_limits()
    assert mine.model_dump() == {
        "max_open_sessions": {"limit": 5, "used": 2},
        "max_agents": {"limit": 7, "used": 4},
        "max_lifetime_seconds": 604800,
        "network_reach": "tools-only",
        "environment_reach": "custom",
        "share_with_everyone": False,
        "max_publications": {"limit": 20, "used": 6},
        "max_apps": {"limit": 9, "used": 8},
        "max_publication_version_bytes": 268435456,
        "publish_not_live": True,
    }
    assert counts == {limit: [("p-a", "p-b")] for limit in _PER_PRINCIPAL}
    assert neutral.asked == ["p-b"]


async def test_my_limits_refuse_a_count_no_module_registered(
    monkeypatch: pytest.MonkeyPatch, neutral: _NeutralMembers
) -> None:
    monkeypatch.setattr(usage_module, "_COUNTS", {})
    monkeypatch.setattr(doors_module, "acting_principal", lambda: "p-c")
    with pytest.raises(OperationFailedError) as caught:
        await doors_module.get_my_limits()
    assert str(caught.value) == "no count of max_open_sessions is registered"


async def test_my_limits_need_an_acting_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doors_module, "acting_principal", lambda: None)
    with pytest.raises(OperationFailedError) as caught:
        await doors_module.get_my_limits()
    assert str(caught.value) == "no principal acts, so no person's limits apply"


# -- GET / PUT /api/limits/{person} -----------------------------------------------


@pytest.mark.parametrize("named", ["m-two", "p-a", "p-b"])
async def test_a_person_is_named_by_its_member_id_or_either_principal(
    named: str, admin: None, neutral: _NeutralMembers, person_limits: MemoryPersonLimits
) -> None:
    person_limits.rows["m-two"] = PersonLimitsOverride(max_lifetime_seconds=60)
    answer = await doors_module.get_person_limits(person=named)
    assert answer["person"] == "m-two"
    assert answer["override"] == {"max_lifetime_seconds": 60}
    assert answer["effective"]["max_lifetime_seconds"] == 60
    assert answer["effective"]["max_open_sessions"] == 5


@pytest.mark.parametrize("named", ["svc", DEPLOYMENT_PRINCIPAL, "ghost"])
async def test_an_id_that_names_no_person_is_404(named: str, admin: None, neutral: _NeutralMembers) -> None:
    with pytest.raises(PersonNotFoundError) as caught:
        await doors_module.get_person_limits(person=named)
    assert str(caught.value) == f"person {named} does not exist"


async def test_a_member_id_twoproviders_list_is_refused(
    admin: None, active_auth_providers: dict[str, IdentityProvider], neutral: _NeutralMembers
) -> None:
    active_auth_providers["rival"] = _NeutralMembers(_member("m-two", "p-z"))
    with pytest.raises(UnavailableError) as caught:
        await doors_module.get_person_limits(person="m-two")
    assert str(caught.value) == "member m-two is listed by two accounts providers: neutral, rival"


async def test_the_limits_doors_are_admin_only(monkeypatch: pytest.MonkeyPatch, neutral: _NeutralMembers) -> None:
    async def _editor() -> Caller:
        return Caller(caller_id="ed", policy=AccessPolicy(scopes=["read"]), is_admin=False, owner_claim=None)

    monkeypatch.setattr(doors_module, "resolve_caller", _editor)
    with pytest.raises(ForbiddenError):
        await doors_module.get_person_limits(person="m-two")
    with pytest.raises(ForbiddenError):
        await doors_module.set_person_limits(person="m-two", patch={"max_agents": 3})


async def test_a_write_sets_clears_and_leaves_fields(
    admin: None, neutral: _NeutralMembers, person_limits: MemoryPersonLimits
) -> None:
    person_limits.rows["m-two"] = PersonLimitsOverride(max_agents=3, network_reach="tools-only")
    answer = await doors_module.set_person_limits(person="p-a", patch={"max_open_sessions": 2, "network_reach": None})
    assert answer["person"] == "m-two"
    assert answer["override"] == {"max_open_sessions": 2, "max_agents": 3}
    assert answer["effective"]["network_reach"] == "open"
    assert person_limits.rows["m-two"] == PersonLimitsOverride(max_open_sessions=2, max_agents=3)


async def test_a_write_sets_and_clears_the_environment_reach(
    admin: None, neutral: _NeutralMembers, person_limits: MemoryPersonLimits
) -> None:
    answer = await doors_module.set_person_limits(person="m-one", patch={"environment_reach": "base"})
    assert answer["override"] == {"environment_reach": "base"}
    assert answer["effective"]["environment_reach"] == "base"
    assert person_limits.rows["m-one"] == PersonLimitsOverride(environment_reach="base")
    cleared = await doors_module.set_person_limits(person="m-one", patch={"environment_reach": None})
    assert cleared["override"] == {}
    assert cleared["effective"]["environment_reach"] == "custom"
    assert "m-one" not in person_limits.rows


async def test_a_write_turns_sharing_with_everyone_off_and_clears_it(
    admin: None, neutral: _NeutralMembers, person_limits: MemoryPersonLimits
) -> None:
    answer = await doors_module.set_person_limits(person="m-one", patch={"share_with_everyone": False})
    assert (answer["override"], answer["effective"]["share_with_everyone"]) == ({"share_with_everyone": False}, False)
    assert person_limits.rows["m-one"] == PersonLimitsOverride(share_with_everyone=False)
    cleared = await doors_module.set_person_limits(person="m-one", patch={"share_with_everyone": None})
    assert (cleared["override"], cleared["effective"]["share_with_everyone"]) == ({}, True)


async def test_a_write_sets_and_clears_the_publication_limits(
    admin: None, neutral: _NeutralMembers, person_limits: MemoryPersonLimits
) -> None:
    patch = {
        "max_publications": 3,
        "max_apps": 1,
        "max_publication_version_bytes": 268435456,
        "publish_not_live": True,
    }
    answer = await doors_module.set_person_limits(person="m-one", patch=patch)
    assert answer["override"] == patch
    assert answer["effective"] == {**answer["defaults"], **patch}
    assert person_limits.rows["m-one"] == PersonLimitsOverride.model_validate(patch)
    cleared = await doors_module.set_person_limits(person="m-one", patch=dict.fromkeys(patch))
    assert (cleared["override"], cleared["effective"]) == ({}, cleared["defaults"])
    assert "m-one" not in person_limits.rows


@pytest.mark.parametrize("value", [1001, 2**63])
async def test_a_version_size_above_the_deployment_s_largest_is_refused_and_writes_nothing(
    value: int,
    monkeypatch: pytest.MonkeyPatch,
    admin: None,
    neutral: _NeutralMembers,
    person_limits: MemoryPersonLimits,
) -> None:
    monkeypatch.setenv("TAI_PUBLICATIONS_MAX_VERSION_BYTES", "1000")
    reset_all_settings()
    with pytest.raises(BadRequestError) as caught:
        await doors_module.set_person_limits(person="m-one", patch={"max_publication_version_bytes": value})
    assert str(caught.value) == ("max_publication_version_bytes must be at most 1000, the deployment's largest version")
    assert person_limits.rows == {}


async def test_the_longest_lifetime_a_write_takes_still_gives_a_session_an_end(
    admin: None, neutral: _NeutralMembers, person_limits: MemoryPersonLimits
) -> None:
    await doors_module.set_person_limits(person="m-one", patch={"max_lifetime_seconds": LIFETIME_SECONDS_MAX})
    lifetime = (await effective_limits("p-c")).values.max_lifetime_seconds
    assert lifetime == LIFETIME_SECONDS_MAX
    assert datetime.now(UTC) + timedelta(seconds=lifetime) < datetime.max.replace(tzinfo=UTC)


def test_a_default_lifetime_past_the_longest_is_refused_at_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_SESSIONS_MAX_LIFETIME_SECONDS", str(LIFETIME_SECONDS_MAX + 1))
    reset_all_settings()
    with pytest.raises(ValidationError):
        person_settings_defaults()


async def test_the_read_and_the_write_answer_the_deployment_defaults_now(
    monkeypatch: pytest.MonkeyPatch, admin: None, neutral: _NeutralMembers, person_limits: MemoryPersonLimits
) -> None:
    person_limits.rows["m-two"] = PersonLimitsOverride(max_agents=3)
    monkeypatch.setenv("TAI_SESSIONS_MAX_OPEN_PER_PERSON", "9")
    monkeypatch.setenv("TAI_SESSIONS_NETWORK_REACH", "tools-only")
    reset_all_settings()
    defaults = {
        "max_open_sessions": 9,
        "max_agents": 20,
        "max_lifetime_seconds": 604800,
        "network_reach": "tools-only",
        "environment_reach": "custom",
        "share_with_everyone": True,
        "max_publications": 20,
        "max_apps": 5,
        "max_publication_version_bytes": 268435456,
        "publish_not_live": False,
    }
    read = await doors_module.get_person_limits(person="m-two")
    assert read["defaults"] == defaults
    assert read["effective"] == {**defaults, "max_agents": 3}
    written = await doors_module.set_person_limits(person="m-two", patch={"max_open_sessions": 2})
    assert written["defaults"] == defaults
    assert written["effective"] == {**defaults, "max_open_sessions": 2, "max_agents": 3}


async def test_a_write_clearing_every_field_leaves_no_row(
    admin: None, neutral: _NeutralMembers, person_limits: MemoryPersonLimits
) -> None:
    person_limits.rows["m-one"] = PersonLimitsOverride(max_agents=3)
    answer = await doors_module.set_person_limits(person="m-one", patch={"max_agents": None})
    assert answer["override"] == {}
    assert "m-one" not in person_limits.rows


async def test_an_unclaimed_human_s_override_is_written_by_its_principal_id(
    admin: None, person_limits: MemoryPersonLimits
) -> None:
    await doors_module.set_person_limits(person="hand", patch={"network_reach": "tools-only"})
    assert person_limits.rows["hand"] == PersonLimitsOverride(network_reach="tools-only")


@pytest.mark.parametrize(
    ("patch", "text"),
    [
        ({"max_open_sessions": 0}, "max_open_sessions must be a positive integer"),
        ({"max_agents": -1}, "max_agents must be a positive integer"),
        ({"max_lifetime_seconds": True}, "max_lifetime_seconds must be a positive integer"),
        ({"max_lifetime_seconds": "60"}, "max_lifetime_seconds must be a positive integer"),
        ({"max_agents": 1.5}, "max_agents must be a positive integer"),
        ({"max_agents": 2**63}, "max_agents must be at most 9223372036854775807"),
        ({"max_lifetime_seconds": 2**63}, "max_lifetime_seconds must be at most 3153600000"),
        ({"max_lifetime_seconds": 3_153_600_001}, "max_lifetime_seconds must be at most 3153600000"),
        ({"network_reach": "closed"}, "network_reach must be open or tools-only"),
        ({"environment_reach": "open"}, "environment_reach must be base or custom"),
        ({"share_with_everyone": "off"}, "share_with_everyone must be true or false"),
        ({"share_with_everyone": 0}, "share_with_everyone must be true or false"),
        ({"max_publications": 0}, "max_publications must be a positive integer"),
        ({"max_apps": 2**63}, "max_apps must be at most 9223372036854775807"),
        ({"max_publication_version_bytes": 0}, "max_publication_version_bytes must be a positive integer"),
        ({"max_publication_version_bytes": "1"}, "max_publication_version_bytes must be a positive integer"),
        ({"publish_not_live": 1}, "publish_not_live must be true or false"),
        ({"mcp": None}, "mcp is not a per-person setting"),
        ({"mcp": False}, "mcp is not a per-person setting"),
    ],
)
async def test_a_write_the_settings_do_not_admit_is_refused_and_writes_nothing(
    patch: dict[str, Any], text: str, admin: None, neutral: _NeutralMembers, person_limits: MemoryPersonLimits
) -> None:
    with pytest.raises(BadRequestError) as caught:
        await doors_module.set_person_limits(person="m-one", patch=patch)
    assert str(caught.value) == text
    assert person_limits.rows == {}


async def test_a_write_naming_no_person_is_404_and_writes_nothing(
    admin: None, person_limits: MemoryPersonLimits
) -> None:
    with pytest.raises(PersonNotFoundError):
        await doors_module.set_person_limits(person="svc", patch={"max_agents": 3})
    assert person_limits.rows == {}


# -- the removal the accounts providers call -------------------------------------


async def test_the_admin_services_remove_a_person_s_row(person_limits: MemoryPersonLimits) -> None:
    person_limits.rows["m-one"] = PersonLimitsOverride(max_agents=3)
    services = SkeletonAccountsAdminServices()
    await services.remove_person_limits("m-one")
    await services.remove_person_limits("m-none")
    assert person_limits.rows == {}
    assert person_limits.removed == ["m-one", "m-none"]
