"""The session create: what it refuses, the order of its acts on each way its key is found, and the disk markers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Sequence
from datetime import timedelta
from ipaddress import ip_network
from typing import Any, cast

import pytest
from pydantic import SecretStr
from tai42_contract import ErrorKind, error_kind
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    ExecResult,
    PreparedEnvironment,
    PreparedEnvironmentRef,
    ProviderCapabilities,
    SandboxDiskLostError,
    SandboxDurabilityChangeError,
    SandboxEnvironmentNotReadyError,
    SandboxError,
    SandboxExecTimeoutError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    SandboxWorkspaceHeldError,
)

from tai42_kit.sandbox import ClaimLostError, ReadyEnvironment, SandboxDiskGoneError
from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.conformance_harness import (
    followed_by,
    overridden_settings,
    permissive_policy,
    raising,
    renewed_after,
    with_permissive_policy,
    wrapped_primitive,
)
from tai42_kit.sandbox.disk_marker import disk_marker_paths, marker_read_command, marker_write_command
from tai42_kit.sandbox.exec_channels import base_env_write_command
from tai42_kit.sandbox.ledger import CreateOutcome
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy
from tai42_kit.sandbox.reach_in_force import put_reach_in_force
from tai42_kit.time_testing import in_virtual_time

from .fakes import FakeSandbox, FakeSandboxSession, session_spec
from .session_ways import KEPT_FILE, KEY, arrange, kept_disks_recorded, persistent_spec, put_asleep, row_of

_PATHS = disk_marker_paths(workspace_path=f"/ws/{KEY}", home_path="/home/user")
_ENV_WRITE = ("exec", base_env_write_command("/private/tai-env"))
_OVER_KEPT_DISKS = [CreateOutcome.ADOPTION, CreateOutcome.WAKE]
_UNPREPARED = PreparedEnvironmentRef(cache_key="sha256:abc")
_EVERY_FACET = ProviderCapabilities(
    tiers=frozenset({"none", "internal", "egress"}),
    isolation=frozenset({"none", "container", "vm"}),
    egress_allow_list=True,
    caps=True,
    create_env=True,
    disk_classes=True,
)


class _OfferingSandbox(FakeSandbox):
    """The fake offering ``offered``."""

    offered = _EVERY_FACET

    async def capabilities(self) -> ProviderCapabilities:
        return self.offered


# -- the facets ---------------------------------------------------------------------------------


def _put_a_list_in_force() -> None:
    allowed = ReachEntry("192.0.2.0/24", (ip_network("192.0.2.0/24"),))
    put_reach_in_force(ReachPolicy(allow_list=(allowed,), engine_hosts=(), unread_kinds=()))


@pytest.mark.parametrize(
    ("lacking", "facet", "refusal"),
    [
        (
            {"tiers": frozenset({"egress"})},
            {"network": "internal"},
            "this provider does not enforce the network tier internal",
        ),
        ({"egress_allow_list": False}, {"network": "egress"}, "this provider cannot enforce an egress allow-list"),
        (
            {"isolation": frozenset({"container"})},
            {"isolation": "vm"},
            "this provider does not reach the isolation vm",
        ),
        ({"caps": False}, {"cpu": 1.0}, "this provider does not enforce the resource caps cpu"),
        (
            {"caps": False},
            {"cpu": 1.0, "memory_mb": 64},
            "this provider does not enforce the resource caps cpu, memory_mb",
        ),
        ({"create_env": False}, {"env": {"A": SecretStr("b")}}, "this provider does not carry a session's env"),
        (
            {"disk_classes": False},
            {"disk_class": "fast"},
            "this provider runs one disk class; a disk class is not a facet it can honour",
        ),
        (
            {"caps": False, "disk_classes": False},
            {"cpu": 1.0, "memory_mb": 64, "disk_class": "fast"},
            "this provider does not enforce the resource caps cpu, memory_mb",
        ),
        (
            {},
            {"image": None, "prepared_environment": _UNPREPARED},
            "provider cannot honor prepared_environment: it prepares no environment",
        ),
    ],
    ids=[
        "tier",
        "allow-list",
        "isolation",
        "one-cap",
        "both-caps",
        "env",
        "disk-class",
        "caps-before-disk-class",
        "environment",
    ],
)
async def test_a_facet_the_provider_does_not_offer_is_refused_before_anything_is_written(
    lacking: dict[str, object], facet: dict[str, object], refusal: str
) -> None:
    sandbox = with_permissive_policy(_OfferingSandbox())
    sandbox.offered = _EVERY_FACET.model_copy(update=lacking)
    _put_a_list_in_force()
    with pytest.raises(SandboxSpecRejectedError) as refused:
        await sandbox.create_session(persistent_spec(**facet))
    assert str(refused.value) == refusal
    assert sandbox.acts == []
    assert await sandbox.session_ledger.list_rows() == []


@pytest.mark.parametrize(
    ("caps", "refusal"),
    [
        ({"cpu": 1.0, "memory_mb": None}, "this provider does not enforce the resource caps cpu"),
        ({"cpu": 1.0, "memory_mb": 64}, "this provider does not enforce the resource caps cpu, memory_mb"),
    ],
    ids=["one-cap", "both-caps"],
)
async def test_the_question_of_the_caps_alone_is_refused_as_the_create_is(caps: dict[str, Any], refusal: str) -> None:
    with pytest.raises(SandboxSpecRejectedError) as refused:
        await FakeSandbox(reject_caps=True).refuse_unheld_caps(**caps)
    assert str(refused.value) == refusal
    await FakeSandbox(reject_caps=False).refuse_unheld_caps(**caps)


@pytest.mark.parametrize("reject_caps", [True, False])
async def test_the_question_of_no_cap_is_refused_by_no_provider(reject_caps: bool) -> None:
    await FakeSandbox(reject_caps=reject_caps).refuse_unheld_caps(cpu=None, memory_mb=None)


async def test_a_disk_class_reaches_a_provider_offering_the_facet_on_the_spec_it_creates_from() -> None:
    sandbox = with_permissive_policy(_OfferingSandbox())
    session = await sandbox.create_session(persistent_spec(disk_class="fast"))
    assert (await session.info()).state == "running"
    assert [spec.disk_class for spec in sandbox.created_specs] == ["fast"]


async def test_an_egress_session_needs_no_allow_list_offered_where_none_is_set() -> None:
    sandbox = with_permissive_policy(_OfferingSandbox())
    sandbox.offered = _EVERY_FACET.model_copy(update={"egress_allow_list": False})
    session = await sandbox.create_session(persistent_spec(network="egress"))
    assert (await session.info()).state == "running"


@pytest.mark.parametrize("network", ["none", "internal"])
async def test_a_session_off_the_egress_tier_needs_no_allow_list_offered_where_one_is_set(network: str) -> None:
    sandbox = with_permissive_policy(_OfferingSandbox())
    sandbox.offered = _EVERY_FACET.model_copy(update={"egress_allow_list": False})
    _put_a_list_in_force()
    session = await sandbox.create_session(persistent_spec(network=network))
    assert (await session.info()).state == "running"


# -- the take -----------------------------------------------------------------------------------


async def test_a_create_over_a_running_session_is_refused_at_once_and_makes_nothing() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await sandbox.create_session(persistent_spec())
    sandbox.acts.clear()
    with pytest.raises(SandboxWorkspaceHeldError, match=f"^a session is up on workspace {KEY}$"):
        await sandbox.create_session(persistent_spec())
    assert sandbox.acts == []


@pytest.mark.parametrize(
    ("spec", "refusal"),
    [
        ({"network": "egress"}, "policy refused: network 'egress' is looser than the egress ceiling 'internal'"),
        ({"network": "none", "cpu": 1.0}, "this provider does not enforce the resource caps cpu"),
    ],
    ids=["by-the-policy", "for-a-facet"],
)
async def test_a_spec_that_is_rejected_is_rejected_over_a_running_session_too(
    spec: dict[str, object], refusal: str
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await sandbox.create_session(persistent_spec(network="none"))
    sandbox.bind_policy(permissive_policy().model_copy(update={"egress": "internal"}))
    with pytest.raises(SandboxSpecRejectedError) as refused:
        await sandbox.create_session(persistent_spec(**spec))
    assert str(refused.value) == refusal


async def test_of_two_creates_of_one_key_one_is_refused_while_the_other_comes_up() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    peer = with_permissive_policy(sandbox.peer())
    done = await asyncio.gather(
        sandbox.create_session(persistent_spec()), peer.create_session(persistent_spec()), return_exceptions=True
    )
    assert sorted(type(one).__name__ for one in done) == ["KitSandboxSession", "SandboxWorkspaceHeldError"]
    assert len(sandbox.objects_of(KEY)) == 1


@pytest.mark.parametrize("way", _OVER_KEPT_DISKS)
async def test_an_ephemeral_create_over_kept_disks_is_refused_and_leaves_the_key_as_it_was(way: CreateOutcome) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    with pytest.raises(SandboxDurabilityChangeError) as refused:
        await sandbox.create_session(session_spec(workspace_key=KEY))
    assert str(refused.value) == f"workspace {KEY} has durable disks: a wake cannot change durability"
    assert sandbox.acts == []
    assert await row_of(sandbox) == found


# -- the acts of each way -----------------------------------------------------------------------


async def test_a_first_persistent_create_makes_its_disks_then_its_compute_and_marks_the_disks_first() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await sandbox.create_session(persistent_spec())
    [compute] = sandbox.objects_of(KEY)
    compute_id = compute.provider_ref["id"]
    assert sandbox.acts == [
        ("make disk", (KEY, "workspace")),
        ("make disk", (KEY, "home")),
        ("create compute", compute_id),
        ("exec", marker_write_command(KEY, _PATHS)),
        _ENV_WRITE,
        ("materialise", compute_id),
    ]
    workspace, home = sandbox.disks_of(KEY)
    assert (workspace[_PATHS[0]], home[SESSION_MARKER_NAME]) == (b"the-key\n", b"the-key\n")


@pytest.mark.parametrize("way", _OVER_KEPT_DISKS)
async def test_a_create_over_kept_disks_makes_none_and_reads_their_markers_first(way: CreateOutcome) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await arrange(sandbox, way)
    session = await sandbox.create_session(persistent_spec())
    [compute] = sandbox.objects_of(KEY)
    compute_id = compute.provider_ref["id"]
    assert sandbox.acts == [
        ("create compute", compute_id),
        ("exec", marker_read_command(_PATHS)),
        _ENV_WRITE,
        ("materialise", compute_id),
    ]
    assert await session.get_file(KEPT_FILE) == b"kept"


async def test_an_ephemeral_create_makes_no_disk_and_runs_no_marker_command() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await sandbox.create_session(session_spec(workspace_key=KEY))
    [compute] = sandbox.objects_of(KEY)
    compute_id = compute.provider_ref["id"]
    assert sandbox.acts == [("create compute", compute_id), _ENV_WRITE, ("materialise", compute_id)]


async def test_a_wake_finds_the_home_s_marker_where_its_new_spec_mounts_the_home() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, CreateOutcome.WAKE)
    assert found is not None
    woken = await sandbox.create_session(persistent_spec(home_path="/root"))
    assert woken.id == found.id


# -- the row ------------------------------------------------------------------------------------


@pytest.mark.parametrize("way", [CreateOutcome.FIRST, *_OVER_KEPT_DISKS])
async def test_the_row_is_creating_while_the_compute_is_made_and_running_once_it_serves(way: CreateOutcome) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    sandbox.clock += timedelta(hours=1)
    session = await sandbox.create_session(persistent_spec(image="img:2", labels={"team": "x"}, ttl_seconds=60))
    [creating] = sandbox.created_rows
    [compute] = sandbox.objects_of(KEY)
    row = await row_of(sandbox)
    assert row is not None
    assert (creating.state, creating.id, compute.row_id) == ("creating", session.id, session.id)
    assert (row.id, row.state, row.state_cause, row.state_detail) == (session.id, "running", None, None)
    assert row.provider_ref == compute.provider_ref
    assert (row.image, row.labels, row.workspace_path) == ("img:2", {"team": "x"}, f"/ws/{KEY}")
    assert row.expires_at_datetime() == sandbox.clock + timedelta(seconds=60)
    assert not await kept_disks_recorded(sandbox)
    if way is CreateOutcome.WAKE:
        assert found is not None
        assert (row.id, row.created_at) == (found.id, found.created_at)
    else:
        assert row.created_at == sandbox.clock.isoformat()


async def test_a_session_with_no_ttl_has_no_expiry() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(persistent_spec(ttl_seconds=None))
    assert (await session.info()).expires_at is None


async def test_a_session_s_env_is_in_no_field_of_its_row() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await sandbox.create_session(persistent_spec(env={"TOKEN": SecretStr("a-secret-value")}))
    row = await row_of(sandbox)
    assert "a-secret-value" not in repr(row)


async def test_a_row_s_spec_digest_holds_its_env_by_keys_alone() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    digests = []
    for env in ({"TOKEN": "one"}, {"TOKEN": "two"}, {"OTHER": "one"}):
        spec = persistent_spec(env={name: SecretStr(value) for name, value in env.items()})
        session = await sandbox.create_session(spec)
        digests.append((await sandbox.read_session(session.id)).spec_digest)
        await session.destroy()
    one, two, other = digests
    assert one == two != other


async def test_the_recorded_kept_disks_stand_from_the_disks_making_to_the_running_write() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    recorded: list[bool] = []
    original = sandbox._create_compute

    async def _create_compute(*args: object) -> object:
        recorded.append(await kept_disks_recorded(sandbox))
        return await original(*args)  # pyright: ignore[reportArgumentType]

    with wrapped_primitive(sandbox, "_create_compute", lambda _original: _create_compute):
        await sandbox.create_session(persistent_spec())
    assert recorded == [True]
    assert not await kept_disks_recorded(sandbox)


# -- the disk markers ---------------------------------------------------------------------------


@pytest.mark.parametrize("way", _OVER_KEPT_DISKS)
@pytest.mark.parametrize(
    ("disk", "line", "cause"),
    [
        ("workspace", None, "workspace lost: no marker"),
        ("workspace", b"", "workspace lost: no marker"),
        ("workspace", b"other\n", "workspace lost: marker of other"),
        ("home", None, "home lost: no marker"),
        ("home", b"", "home lost: no marker"),
        ("home", b"other\n", "home lost: marker of other"),
    ],
)
async def test_a_disk_that_is_not_the_session_s_own_refuses_the_create_each_time_and_the_disks_stay(
    way: CreateOutcome, disk: str, line: bytes | None, cause: str
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    workspace, home = sandbox.disks_of(KEY)
    files, path = (workspace, _PATHS[0]) if disk == "workspace" else (home, SESSION_MARKER_NAME)
    if line is None:
        del files[path]
    else:
        files[path] = line
    for _ in range(2):
        with pytest.raises(SandboxDiskLostError) as refused:
            await sandbox.create_session(persistent_spec())
        assert str(refused.value) == cause
        assert sandbox.objects_of(KEY) == []
        assert await row_of(sandbox) == found
        assert await kept_disks_recorded(sandbox) is (way is CreateOutcome.ADOPTION)
        assert workspace[f"/ws/{KEY}/{KEPT_FILE}"] == b"kept"
        assert "materialise" not in {name for name, _ in sandbox.acts}


@pytest.mark.parametrize("way", _OVER_KEPT_DISKS)
@pytest.mark.parametrize("disk", ["workspace", "home"])
async def test_a_kept_disk_that_does_not_stand_is_lost_with_no_marker(way: CreateOutcome, disk: str) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    del (sandbox._persistent if disk == "workspace" else sandbox.homes)[KEY]
    with pytest.raises(SandboxDiskLostError) as refused:
        await sandbox.create_session(persistent_spec())
    assert str(refused.value) == f"{disk} lost: no marker"
    assert isinstance(refused.value.__cause__, SandboxDiskGoneError)
    assert sandbox.objects_of(KEY) == []
    assert await row_of(sandbox) == found


async def test_a_disk_gone_under_a_first_create_is_a_failure_and_no_lost_disk() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with (
        wrapped_primitive(sandbox, "_create_compute", raising(SandboxDiskGoneError("home"))),
        pytest.raises(SandboxDiskGoneError),
    ):
        await sandbox.create_session(persistent_spec())


@pytest.mark.parametrize(
    ("way", "verb"), [(CreateOutcome.FIRST, "write"), (CreateOutcome.ADOPTION, "read"), (CreateOutcome.WAKE, "read")]
)
async def test_a_marker_command_that_exits_non_zero_fails_the_create_and_is_no_lost_disk(
    way: CreateOutcome, verb: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await arrange(sandbox, way)

    async def _failing(_session: object, _argv: object, **_kwargs: object) -> ExecResult:
        return ExecResult(exit_code=1, stdout="", stderr="no space left")

    monkeypatch.setattr(FakeSandboxSession, "_exec", _failing)
    with pytest.raises(
        SandboxError, match=f"^the disk marker {verb} of sandbox session sbx-.* failed with exit code 1: no space left$"
    ) as failed:
        await sandbox.create_session(persistent_spec())
    assert type(failed.value) is SandboxError
    assert error_kind(failed.value) is ErrorKind.UPSTREAM_ERROR


@pytest.mark.parametrize(
    ("way", "command"),
    [
        (CreateOutcome.FIRST, marker_write_command(KEY, _PATHS)),
        (CreateOutcome.ADOPTION, marker_read_command(_PATHS)),
        (CreateOutcome.WAKE, marker_read_command(_PATHS)),
        (CreateOutcome.FIRST, _ENV_WRITE[1]),
    ],
)
@in_virtual_time
async def test_the_create_s_own_commands_time_out_at_the_transfer_timeout(
    way: CreateOutcome, command: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await arrange(sandbox, way)
    answering = FakeSandboxSession._exec

    async def _hanging(
        session: FakeSandboxSession,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        if list(argv) != command:
            return await answering(
                session, argv, cwd=cwd, stdin=stdin, timeout_seconds=timeout_seconds, max_output_bytes=max_output_bytes
            )
        await asyncio.sleep(timeout_seconds)
        raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)

    monkeypatch.setattr(FakeSandboxSession, "_exec", _hanging)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with (
        overridden_settings(sandbox, file_transfer_timeout_seconds=7.0),
        pytest.raises(SandboxExecTimeoutError) as timed_out,
    ):
        await sandbox.create_session(persistent_spec())
    assert timed_out.value.timeout_seconds == 7.0
    assert loop.time() - started == pytest.approx(7.0)


async def test_a_create_that_stopped_before_its_markers_leaves_disks_no_later_create_accepts() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with (
        wrapped_primitive(sandbox, "_create_compute", raising(SandboxError("engine refused"))),
        pytest.raises(SandboxError, match="engine refused"),
    ):
        await sandbox.create_session(persistent_spec())
    with pytest.raises(SandboxDiskLostError, match=r"^workspace lost: no marker$"):
        await sandbox.create_session(persistent_spec())


async def test_a_create_that_stopped_before_its_disks_were_made_is_followed_by_a_first_create() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with (
        wrapped_primitive(sandbox, "_ensure_disks", raising(SandboxError("no disk"))),
        pytest.raises(SandboxError, match="no disk"),
    ):
        await sandbox.create_session(persistent_spec())
    assert not await kept_disks_recorded(sandbox)
    await sandbox.create_session(persistent_spec())
    assert ("exec", marker_write_command(KEY, _PATHS)) in sandbox.acts


# -- the prepared environment -------------------------------------------------------------------


def _prepared_spec(cache_key: str) -> SandboxSessionSpec:
    return persistent_spec(image=None, prepared_environment=PreparedEnvironmentRef(cache_key=cache_key))


def _made(tag: str) -> ReadyEnvironment:
    return ReadyEnvironment(mount=f"/opt/{tag}", provider_ref={"volume": tag})


async def _ready_environment(sandbox: FakeSandbox, tag: str = "1") -> str:
    """Write a ready environment's row, as the prepare of ``tag`` made it; return its cache key."""
    cache_key = PreparedEnvironment(image=f"img:{tag}", home_path="/home/user").cache_key
    claim = Claim.new(60)
    assert await sandbox.environment_ledger.take_free(cache_key, claim)
    assert await sandbox.environment_ledger.write_ready(cache_key, claim, environment=_made(tag))
    return cache_key


@pytest.mark.parametrize("way", [CreateOutcome.FIRST, *_OVER_KEPT_DISKS])
@pytest.mark.parametrize("claimed", [False, True], ids=["no-row", "preparing"])
async def test_an_environment_that_is_not_ready_refuses_the_create_at_once_and_nothing_is_made(
    way: CreateOutcome, claimed: bool
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    if claimed:
        assert await sandbox.environment_ledger.take_free("sha256:abc", Claim.new(60))
    with pytest.raises(SandboxEnvironmentNotReadyError) as refused:
        await sandbox.create_session(_prepared_spec("sha256:abc"))
    assert str(refused.value) == "prepared environment sha256:abc is not ready"
    assert sandbox.acts == []
    assert await row_of(sandbox) == found


@pytest.mark.parametrize("way", [CreateOutcome.FIRST, *_OVER_KEPT_DISKS])
async def test_a_mount_path_cannot_carry_refuses_the_create_before_anything_is_made(way: CreateOutcome) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    found = await arrange(sandbox, way)
    cache_key = await _ready_environment(sandbox, "sha256:ab")
    with pytest.raises(SandboxError, match=r"/opt/sha256:ab.*PATH"):
        await sandbox.create_session(_prepared_spec(cache_key))
    assert sandbox.acts == []
    assert await row_of(sandbox) == found


async def test_a_create_moves_its_environment_s_last_use_and_its_row_names_it() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    cache_key = await _ready_environment(sandbox)
    sandbox.clock += timedelta(days=1)
    await sandbox.create_session(_prepared_spec(cache_key))
    [environment] = await sandbox.environment_ledger.list_rows()
    row = await row_of(sandbox)
    assert row is not None
    assert row.cache_key == cache_key
    [spec] = sandbox.created_specs
    assert spec.prepared_environment is not None
    assert spec.prepared_environment.cache_key == cache_key
    assert environment.last_used_at == sandbox.clock.isoformat()


# -- the renewal a primitive is handed ----------------------------------------------------------

_RENEWING_PRIMITIVES = pytest.mark.parametrize("primitive", ["_create_compute", "_materialise_environment"])


async def _set_on_the_row(sandbox: FakeSandbox, field: str, value: str) -> None:
    row = await sandbox.session_ledger.read_workspace_row(KEY)
    assert row is not None
    async with sandbox._store.client() as redis:
        await cast("Awaitable[int]", redis.hset(sandbox.session_ledger._row_key(row.id), field, value))


@_RENEWING_PRIMITIVES
async def test_the_renewal_a_create_hands_its_primitive_renews_the_create_s_claim(primitive: str) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    claim_untils: list[int | None] = []

    async def _lapse_the_claim() -> None:
        await _set_on_the_row(sandbox, "claim_until", "0")

    async def _claim_until() -> None:
        row = await sandbox.session_ledger.read_workspace_row(KEY)
        assert row is not None
        claim_untils.append(row.claim_until)

    with wrapped_primitive(
        sandbox, primitive, lambda original: followed_by(_claim_until)(renewed_after(_lapse_the_claim)(original))
    ):
        await sandbox.create_session(persistent_spec())

    [claim_until] = claim_untils
    assert claim_until is not None
    assert claim_until > 0


@_RENEWING_PRIMITIVES
async def test_a_create_whose_claim_another_took_stops_at_its_primitive_s_renewal(primitive: str) -> None:
    sandbox = with_permissive_policy(FakeSandbox())

    async def _taken_by_another() -> None:
        await _set_on_the_row(sandbox, "claim", "another-worker")

    with (
        wrapped_primitive(sandbox, primitive, renewed_after(_taken_by_another)),
        pytest.raises(ClaimLostError, match=r"^the claim of the create of sbx-[0-9a-f]+ was lost at its renewal$"),
    ):
        await sandbox.create_session(persistent_spec())

    row = await row_of(sandbox)
    assert row is not None
    assert (row.state, row.claim) == ("creating", "another-worker")
    assert sandbox.objects == {}


async def test_a_create_hands_both_its_primitives_what_the_prepare_of_its_environment_made() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await sandbox.create_session(_prepared_spec(await _ready_environment(sandbox)))
    assert sandbox.created_environments == [_made("1")]
    assert sandbox.materialised_environments == [_made("1")]


async def test_a_wake_onto_another_environment_gets_that_one_and_a_wake_onto_an_image_none() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(_prepared_spec(await _ready_environment(sandbox, "1")))
    await put_asleep(sandbox, session.id)
    await sandbox.create_session(_prepared_spec(await _ready_environment(sandbox, "2")))
    await put_asleep(sandbox, session.id)
    await sandbox.create_session(persistent_spec())
    assert sandbox.created_environments == [_made("1"), _made("2"), None]
    assert sandbox.materialised_environments == [_made("1"), _made("2"), None]


async def _path_on_a_peer(sandbox: FakeSandbox, session_id: str) -> str | None:
    """The PATH an exec of the session finds, run through another worker over the same ledger."""
    peer = with_permissive_policy(sandbox.peer())
    done = await (await peer.get_session(session_id)).exec(["printenv", "PATH"], timeout_seconds=5)
    return done.stdout.removesuffix("\n") if done.exit_code == 0 else None


async def test_an_exec_on_any_worker_finds_the_mounted_environment_s_commands_ahead_on_path() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(_prepared_spec(await _ready_environment(sandbox)))
    assert await _path_on_a_peer(sandbox, session.id) == "/opt/1/venv/bin:/opt/1/node/bin"
    home = await session.exec(["printenv", "HOME"], timeout_seconds=5)
    assert home.stdout == "/home/user\n"


async def test_a_wake_onto_another_environment_finds_its_commands_and_one_onto_an_image_none() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(_prepared_spec(await _ready_environment(sandbox, "1")))
    await put_asleep(sandbox, session.id)
    await sandbox.create_session(_prepared_spec(await _ready_environment(sandbox, "2")))
    assert await _path_on_a_peer(sandbox, session.id) == "/opt/2/venv/bin:/opt/2/node/bin"
    await put_asleep(sandbox, session.id)
    await sandbox.create_session(persistent_spec())
    assert await _path_on_a_peer(sandbox, session.id) is None


async def test_an_environment_with_nothing_mounted_puts_nothing_on_path() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    cache_key = PreparedEnvironment(image="img:bare", home_path="/home/user").cache_key
    claim = Claim.new(60)
    assert await sandbox.environment_ledger.take_free(cache_key, claim)
    bare = ReadyEnvironment(mount=None, provider_ref={"image": "img:bare"})
    assert await sandbox.environment_ledger.write_ready(cache_key, claim, environment=bare)
    session = await sandbox.create_session(_prepared_spec(cache_key))
    assert await _path_on_a_peer(sandbox, session.id) is None


async def test_a_spec_s_path_stays_behind_the_environment_s_entries() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    spec = _prepared_spec(await _ready_environment(sandbox)).model_copy(
        update={"env": {"PATH": SecretStr("/spec/bin")}}
    )
    session = await sandbox.create_session(spec)
    assert await _path_on_a_peer(sandbox, session.id) == "/opt/1/venv/bin:/opt/1/node/bin:/spec/bin"


# -- the handle ---------------------------------------------------------------------------------


async def test_a_handle_works_alike_on_another_worker_and_after_a_wake() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(persistent_spec())
    peer = with_permissive_policy(sandbox.peer())
    theirs = await peer.get_session(session.id)
    await theirs.put_file("note.txt", b"note")
    assert await session.get_file("note.txt") == b"note"
    assert (await theirs.exec(["pwd"], timeout_seconds=5)).stdout == f"/ws/{KEY}\n"

    await put_asleep(sandbox, session.id)
    await peer.create_session(persistent_spec())

    assert await session.get_file("note.txt") == b"note"
