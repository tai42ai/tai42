"""The spec of a published app's sandbox: where each field comes from, and what is refused in the owner's name."""

from __future__ import annotations

from collections.abc import Collection

import pytest
from tai42_contract.ownership import HeldNameGoneError, RecordDisabledError, RecordOutOfReachError
from tai42_contract.publications import PublicationOwnership, PublicationSettings, PublicationVersionBody
from tai42_contract.sandbox import SandboxRefusedError
from tai42_contract.sandbox.models import PreparedEnvironment, SandboxNetwork
from tai42_contract.versioning.models import ActiveVersion

from tai42_skeleton.operations.limits import effective
from tai42_skeleton.operations.limits.person import Person
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.ownership import check
from tai42_skeleton.publications.app_rows import Lane
from tai42_skeleton.publications.app_spec import app_session_spec
from tai42_skeleton.publications.store import PublicationRecord
from tai42_skeleton.sessions import network_tier

from .._fakes.ownership_check import set_ownership_gate
from .._fakes.person_limits import MemoryPersonLimits, install_person_limits
from .._fakes.sandbox_profiles import profile_of, stand_profiles

_ENVIRONMENT = PreparedEnvironment(image="registry.test/base@sha256:" + "a" * 64, home_path="/home/builder")

pytestmark = pytest.mark.usefixtures("process_app_with_empty_manifest")


def _version(
    *, store: str = "store-1", environment: PreparedEnvironment | None = _ENVIRONMENT
) -> PublicationVersionBody:
    return PublicationVersionBody(kind="app", store=store, environment=environment, start="serve", port=8000)


def _record(*, name: str = "status", owner: str = "alice") -> PublicationRecord:
    return PublicationRecord(7, name, PublicationOwnership(owner=owner), ActiveVersion(7, 1, _version()))


def _under(profile: str | None) -> PublicationSettings:
    return PublicationSettings(sandbox_profile=profile)


@pytest.fixture(autouse=True)
def limits(monkeypatch: pytest.MonkeyPatch) -> MemoryPersonLimits:
    """The profiles alice's apps may name, the ceiling at ``egress`` and every person's limits the deployment's."""

    async def readable(_principal: str, tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags) & {"sandbox"}

    async def person_of(principal: str) -> Person:
        return Person(key=principal, principal_ids=(principal,))

    async def display_name(principal: str) -> str:
        return principal.capitalize()

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setenv("TAI_MCP_SANDBOX_EGRESS", "egress")
    monkeypatch.setattr(check, "principal_readable_feature_tags", readable)
    monkeypatch.setattr(effective, "person_of_principal", person_of)
    monkeypatch.setattr(network_tier, "principal_display_name", display_name)
    stand_profiles(
        monkeypatch,
        profile_of("small", owner="alice", network="internal", cpu=0.5, memory_mb=256, disk_class="fast"),
        profile_of("off", owner="alice", enabled=False),
    )
    return install_person_limits(monkeypatch, MemoryPersonLimits())


async def test_every_field_comes_from_the_record_the_version_the_settings_and_the_lane() -> None:
    spec = await app_session_spec(_record(), _version(), _under("small"), "live")
    assert spec.model_dump(exclude_unset=True) == {
        "prepared_environment": {"cache_key": _ENVIRONMENT.cache_key},
        "home_path": "/home/builder",
        "workspace_key": "publication-7",
        "durability": "persistent",
        "disk_class": "fast",
        "network": "internal",
        "cpu": 0.5,
        "memory_mb": 256,
        "labels": {"publication": "7", "owner": "alice", "lane": "live"},
        "ttl_seconds": 60,
    }


@pytest.mark.parametrize(("lane", "key"), [("live", "publication-7"), ("test", "publication-7-test")])
async def test_a_lane_keeps_its_key_across_a_rename_and_versions_of_another_store(lane: Lane, key: str) -> None:
    first = await app_session_spec(_record(), _version(), _under(None), lane)
    later = await app_session_spec(_record(name="alerts"), _version(store="store-2"), _under(None), lane)
    assert (first.workspace_key, later.workspace_key) == (key, key)
    assert first.labels["lane"] == lane


async def test_the_home_is_the_version_s_environment_s_own() -> None:
    moved = _ENVIRONMENT.model_copy(update={"home_path": "/home/other"})
    spec = await app_session_spec(_record(), _version(environment=moved), _under(None), "live")
    assert moved.cache_key == _ENVIRONMENT.cache_key
    assert spec.home_path == "/home/other"


async def test_settings_naming_no_profile_take_the_deployment_s_default() -> None:
    spec = await app_session_spec(_record(), _version(), _under(None), "live")
    assert (spec.cpu, spec.memory_mb, spec.disk_class, spec.ttl_seconds) == (None, None, None, 1800)


@pytest.mark.parametrize(
    ("owner", "profile", "refused", "text"),
    [
        ("bob", "small", RecordOutOfReachError, r"^sandbox profile small is not yours or does not exist$"),
        ("alice", "off", RecordDisabledError, r"^sandbox profile off is disabled$"),
        ("alice", "old", HeldNameGoneError, r"^sandbox profile old does not exist \(deleted\)$"),
    ],
)
async def test_a_profile_its_owner_cannot_use_is_refused(
    owner: str, profile: str, refused: type[Exception], text: str
) -> None:
    with pytest.raises(refused, match=text):
        await app_session_spec(_record(owner=owner), _version(), _under(profile), "live")


async def test_a_network_beyond_the_owner_s_reach_is_refused_and_an_unnamed_one_opens_within_it(
    limits: MemoryPersonLimits,
) -> None:
    limits.rows["alice"] = PersonLimitsOverride(network_reach="tools-only")
    with pytest.raises(SandboxRefusedError) as refused:
        await app_session_spec(_record(), _version(), _under("small"), "live")
    assert str(refused.value) == (
        "Alice's network reach is platform tools only; publication status asks for network internal"
    )
    assert (await app_session_spec(_record(), _version(), _under(None), "live")).network == "none"


@pytest.mark.parametrize("ceiling", ["none", "internal"])
async def test_an_unnamed_network_opens_on_the_deployment_ceiling(
    monkeypatch: pytest.MonkeyPatch, ceiling: SandboxNetwork
) -> None:
    monkeypatch.setenv("TAI_MCP_SANDBOX_EGRESS", ceiling)
    assert (await app_session_spec(_record(), _version(), _under(None), "live")).network == ceiling


async def test_a_network_above_the_deployment_ceiling_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_MCP_SANDBOX_EGRESS", "none")
    with pytest.raises(SandboxRefusedError, match=r"^network internal is above the deployment ceiling none$"):
        await app_session_spec(_record(), _version(), _under("small"), "live")


async def test_a_version_with_no_environment_is_refused() -> None:
    with pytest.raises(ValueError, match=r"^the version of publication status names no environment$"):
        await app_session_spec(_record(), _version(environment=None), _under(None), "live")
