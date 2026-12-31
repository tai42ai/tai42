"""Tests for the sandbox contract: the neutral session models, the resolved
:class:`SandboxPolicy` + ordering helpers, the error family, the provider/session
ABCs, and the ``AppSandboxes`` / ``AppInteractions`` facade seams plus the
manifest wiring (kind, binding, ``sandbox_module`` field)."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from ._helpers import protocol_members

if TYPE_CHECKING:
    from tai42_contract.ownership import RecordFrame

# -- Models --------------------------------------------------------------------


def _spec(**overrides: Any):
    from tai42_contract.sandbox import SandboxSessionSpec

    base: dict[str, Any] = {
        "image": "registry.example/img@sha256:abc",
        "workspace_key": "ws-01",
        "durability": "ephemeral",
        "home_path": "/home/user",
        "ttl_seconds": 3600,
    }
    base.update(overrides)
    return SandboxSessionSpec.model_validate(base)


def test_session_spec_minimal_defaults():
    from tai42_contract.sandbox import SandboxSessionSpec

    spec = _spec()
    assert isinstance(spec, SandboxSessionSpec)
    assert spec.env == {}
    assert spec.network == "egress"
    assert spec.prepared_environment is None
    assert spec.isolation is None
    assert spec.cpu is None
    assert spec.memory_mb is None
    assert spec.disk_class is None
    assert spec.labels == {}


def test_a_spec_with_a_field_it_does_not_have_is_refused_naming_the_field():
    with pytest.raises(ValidationError) as refused:
        _spec(engine_host=["engine.example.com"])
    assert [(error["loc"], error["type"]) for error in refused.value.errors()] == [
        (("engine_host",), "extra_forbidden")
    ]


def test_a_persistent_spec_names_a_disk_class_as_a_non_empty_name():
    assert _spec(durability="persistent", disk_class="fast").disk_class == "fast"
    with pytest.raises(ValidationError, match="disk_class"):
        _spec(durability="persistent", disk_class="")


def test_an_ephemeral_spec_naming_a_disk_class_is_refused():
    with pytest.raises(ValidationError, match="disk_class: a disk class names a persistent spec's saved disks"):
        _spec(durability="ephemeral", disk_class="fast")


def test_ttl_seconds_must_be_positive():
    with pytest.raises(ValidationError):
        _spec(ttl_seconds=0)
    with pytest.raises(ValidationError):
        _spec(ttl_seconds=-5)
    assert _spec(ttl_seconds=1).ttl_seconds == 1


def test_ttl_seconds_none_is_a_session_with_no_ttl():
    assert _spec(ttl_seconds=None).ttl_seconds is None


def test_ttl_seconds_is_required():
    from tai42_contract.sandbox import SandboxSessionSpec

    with pytest.raises(ValidationError, match="ttl_seconds"):
        SandboxSessionSpec.model_validate({"image": "img", "durability": "ephemeral", "home_path": "/home/user"})


@pytest.mark.parametrize("durability", ["ephemeral", "persistent"])
def test_home_path_is_required_whatever_the_durability(durability: str):
    from tai42_contract.sandbox import SandboxSessionSpec

    spec = {"image": "img", "workspace_key": "ws-01", "durability": durability, "ttl_seconds": 60}
    with pytest.raises(ValidationError, match="home_path"):
        SandboxSessionSpec.model_validate(spec)
    with pytest.raises(ValidationError, match="home_path"):
        SandboxSessionSpec.model_validate({**spec, "home_path": None})


def test_a_persistent_spec_with_no_workspace_key_is_refused_naming_the_field():
    from tai42_contract.sandbox import SandboxSessionSpec

    with pytest.raises(ValidationError, match="workspace_key"):
        SandboxSessionSpec.model_validate(
            {"image": "img", "durability": "persistent", "home_path": "/home/user", "ttl_seconds": 60}
        )


def test_an_ephemeral_spec_with_no_workspace_key_is_admitted():
    from tai42_contract.sandbox import SandboxSessionSpec

    spec = SandboxSessionSpec.model_validate(
        {"image": "img", "durability": "ephemeral", "home_path": "/home/user", "ttl_seconds": 60}
    )
    assert spec.workspace_key is None


def test_a_spec_names_its_image_or_its_prepared_environment_one_of_the_two():
    from tai42_contract.sandbox import PreparedEnvironmentRef

    ref = PreparedEnvironmentRef(cache_key="sha256:ab")
    assert _spec(image=None, prepared_environment=ref).prepared_environment == ref
    with pytest.raises(ValidationError, match="one of the two"):
        _spec(prepared_environment=ref)
    with pytest.raises(ValidationError, match="one of the two"):
        _spec(image=None)


def test_a_prepared_environment_ref_is_its_cache_key_alone():
    from tai42_contract.sandbox import PreparedEnvironmentRef

    with pytest.raises(ValidationError):
        PreparedEnvironmentRef.model_validate({"cache_key": "sha256:ab", "ref": "built:1"})


@pytest.mark.parametrize("path", ["/home/user", "/root"])
def test_home_path_accepts_a_normalized_absolute_path(path: str):
    assert _spec(home_path=path).home_path == path


@pytest.mark.parametrize("path", ["home/user", "/", "/home/../etc", "/home/user/"])
def test_home_path_rejects_a_relative_root_or_unnormalized_path(path: str):
    with pytest.raises(ValidationError, match="home_path"):
        _spec(home_path=path)


def test_prepared_environment_cache_key_is_the_digest_of_the_definition():
    from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentPackages

    first = PreparedEnvironment(
        base_image="base:1", packages=PreparedEnvironmentPackages(pip=["httpx"]), home_path="/home/user"
    )
    same = PreparedEnvironment.model_validate(
        {"base_image": "base:1", "packages": {"pip": ["httpx"]}, "home_path": "/home/other"}
    )
    changed = PreparedEnvironment(
        base_image="base:1", packages=PreparedEnvironmentPackages(pip=["httpx", "rich"]), home_path="/home/user"
    )
    assert first.cache_key.startswith("sha256:")
    assert first.cache_key == same.cache_key
    assert first.cache_key != changed.cache_key
    assert PreparedEnvironment(image="img@sha256:1", home_path="/home/user").cache_key != first.cache_key


def test_prepared_environment_names_one_definition_and_refuses_a_given_cache_key():
    from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentPackages

    with pytest.raises(ValidationError, match="one of the two"):
        PreparedEnvironment(home_path="/home/user")
    with pytest.raises(ValidationError, match="one of the two"):
        PreparedEnvironment(image="a", base_image="b", home_path="/home/user")
    with pytest.raises(ValidationError, match="used as it is"):
        PreparedEnvironment(image="a", packages=PreparedEnvironmentPackages(apt=["git"]), home_path="/home/user")
    with pytest.raises(ValidationError):
        PreparedEnvironment.model_validate({"image": "a", "cache_key": "sha256:mine", "home_path": "/home/user"})


def test_prepared_environment_carries_the_image_user_s_home():
    from tai42_contract.sandbox import PreparedEnvironment

    assert PreparedEnvironment(image="a", home_path="/home/user").home_path == "/home/user"
    with pytest.raises(ValidationError, match="home_path"):
        PreparedEnvironment.model_validate({"image": "a"})
    with pytest.raises(ValidationError, match="home_path"):
        PreparedEnvironment(image="a", home_path="home/user")


def test_engine_hosts_default_to_none_declared_and_carry_the_kind_s_hosts():
    assert _spec().engine_hosts == []
    assert _spec(engine_hosts=["engine.internal"]).engine_hosts == ["engine.internal"]


def test_way_hosts_default_to_none_and_carry_the_session_s_own_hosts():
    assert _spec().way_hosts == []
    assert _spec(way_hosts=["api.eu.example.test"]).way_hosts == ["api.eu.example.test"]


@pytest.mark.parametrize("key", ["ws-01", "A_b-9", "x" * 64])
def test_workspace_key_accepts_valid_charset(key: str):
    assert _spec(workspace_key=key).workspace_key == key


@pytest.mark.parametrize("key", ["", "x" * 65, "has space", "bad/slash", "dot.dot", "unicodé"])
def test_workspace_key_rejects_out_of_charset(key: str):
    with pytest.raises(ValueError, match="workspace_key"):
        _spec(workspace_key=key)


@pytest.mark.parametrize("tier", ["ephemeral", "persistent"])
def test_durability_literal_accepts_both_tiers(tier: str):
    assert _spec(durability=tier).durability == tier


def test_durability_literal_rejects_unknown_tier():
    with pytest.raises(ValidationError):
        _spec(durability="durable")


def test_the_durable_disks_are_the_workspace_then_the_home():
    from tai42_contract.sandbox import SANDBOX_DISKS

    assert SANDBOX_DISKS == ("workspace", "home")


def test_isolation_accepts_none_and_every_tier():
    assert _spec(isolation=None).isolation is None
    for tier in ("none", "container", "vm"):
        assert _spec(isolation=tier).isolation == tier


def test_isolation_rejects_unknown_tier():
    with pytest.raises(ValidationError):
        _spec(isolation="hypervisor")


@pytest.mark.parametrize("net", ["none", "internal", "egress"])
def test_network_literal_accepts_every_tier(net: str):
    assert _spec(network=net).network == net


def test_network_literal_rejects_unknown_tier():
    with pytest.raises(ValidationError):
        _spec(network="wide-open")


def test_env_values_are_secret_and_masked_in_repr():
    from pydantic import SecretStr

    spec = _spec(env={"API_KEY": "s3cr3t"})
    assert isinstance(spec.env["API_KEY"], SecretStr)
    assert spec.env["API_KEY"].get_secret_value() == "s3cr3t"
    # The secret must never surface in repr/str (its only credential channel is
    # the session, never a log line).
    assert "s3cr3t" not in repr(spec)
    assert "s3cr3t" not in str(spec)


def test_exec_result_carries_streams_and_code():
    from tai42_contract.sandbox import ExecResult

    res = ExecResult(exit_code=0, stdout="ok", stderr="")
    assert (res.exit_code, res.stdout, res.stderr) == (0, "ok", "")
    assert (res.output_truncated, res.output_bytes_dropped) == (False, 0)


def test_truncation_rides_the_exec_result_and_the_stream_exit():
    from tai42_contract.sandbox import ExecResult, SandboxStreamExit

    res = ExecResult(exit_code=-9, stdout="x", stderr="", output_truncated=True, output_bytes_dropped=7)
    exit_item = SandboxStreamExit(exit_code=-9, output_truncated=True, output_bytes_dropped=7)
    assert (res.output_truncated, res.output_bytes_dropped) == (True, 7)
    assert (exit_item.output_truncated, exit_item.output_bytes_dropped) == (True, 7)


def test_a_resource_reading_carries_its_value_or_its_reason():
    from tai42_contract.sandbox import SandboxResourceReading

    assert SandboxResourceReading(value=2.0).value == 2.0
    assert SandboxResourceReading(reason="uncapped").reason == "uncapped"
    with pytest.raises(ValidationError, match="one of the two"):
        SandboxResourceReading()
    with pytest.raises(ValidationError, match="one of the two"):
        SandboxResourceReading(value=1.0, reason="both")


def test_a_dir_entry_carries_name_kind_bytes_and_modified_time():
    from typing import get_args

    from tai42_contract.sandbox import SandboxDirEntry, SandboxDirEntryKind

    now = datetime.now(UTC)
    entry = SandboxDirEntry(name="a.txt", kind="file", bytes=3, modified_at=now)
    assert (entry.name, entry.kind, entry.bytes, entry.modified_at) == ("a.txt", "file", 3, now)
    with pytest.raises(ValidationError):
        SandboxDirEntry.model_validate({"name": "x", "kind": "socket", "bytes": 0, "modified_at": now})
    assert get_args(SandboxDirEntryKind) == ("file", "dir")


def test_session_info_carries_workspace_path_state_and_resources():
    from tai42_contract.sandbox import SandboxResourceReading, SandboxSessionInfo

    now = datetime.now(UTC)
    info = SandboxSessionInfo(
        id="s1",
        image="repo/app@sha256:abc",
        workspace_key="ws-01",
        workspace_path="/workspace",
        durability="persistent",
        state="running",
        created_at=now,
        ttl_seconds=None,
        expires_at=None,
        cpu=SandboxResourceReading(value=1.0),
        memory=SandboxResourceReading(reason="not reported"),
    )
    assert info.workspace_path == "/workspace"
    assert info.image == "repo/app@sha256:abc"
    assert info.state == "running"
    assert info.expires_at is None
    assert info.labels == {}
    assert (info.state_cause, info.state_detail) == (None, None)


def _info(**overrides: Any):
    from tai42_contract.sandbox import SandboxResourceReading, SandboxSessionInfo

    base: dict[str, Any] = {
        "id": "s1",
        "image": "img",
        "workspace_key": "ws-01",
        "workspace_path": "/workspace",
        "durability": "persistent",
        "state": "asleep",
        "created_at": datetime.now(UTC),
        "ttl_seconds": None,
        "expires_at": None,
        "cpu": SandboxResourceReading(reason="asleep"),
        "memory": SandboxResourceReading(reason="asleep"),
    }
    base.update(overrides)
    return SandboxSessionInfo.model_validate(base)


def test_an_asleep_info_carries_its_cause_and_the_recovery_s_finding():
    recovered = _info(state_cause="recovered", state_detail="no object for the running row")
    assert (recovered.state_cause, recovered.state_detail) == ("recovered", "no object for the running row")
    slept = _info(state_cause="sleep")
    assert (slept.state_cause, slept.state_detail) == ("sleep", None)


@pytest.mark.parametrize(
    "overrides",
    [
        {"state": "running", "state_cause": "sleep"},
        {"state": "running", "state_detail": "x"},
        {},
        {"state_cause": "sleep", "state_detail": "x"},
        {"state_cause": "recovered"},
    ],
)
def test_a_state_cause_off_its_shape_is_refused(overrides: dict[str, Any]):
    with pytest.raises(ValidationError, match="state_"):
        _info(**overrides)


def test_stream_chunk_and_exit_shapes():
    from tai42_contract.sandbox import SandboxStreamChunk, SandboxStreamExit

    chunk = SandboxStreamChunk(stream="stdout", data=b"hi")
    assert chunk.stream == "stdout"
    assert chunk.data == b"hi"
    assert SandboxStreamExit(exit_code=3).exit_code == 3
    with pytest.raises(ValidationError):
        SandboxStreamChunk.model_validate({"stream": "both", "data": b""})


# -- Policy --------------------------------------------------------------------


def test_sandbox_policy_has_four_fields():
    from tai42_contract.sandbox import SandboxPolicy

    policy = SandboxPolicy(egress="internal", isolation="container", scrub_transcript=True, durable=False)
    assert set(SandboxPolicy.model_fields) == {"egress", "isolation", "scrub_transcript", "durable"}
    assert policy.egress == "internal"
    assert policy.isolation == "container"
    assert policy.scrub_transcript is True
    assert policy.durable is False


def test_network_openness_orders_none_internal_egress():
    from tai42_contract.sandbox import network_openness

    assert network_openness("none") < network_openness("internal") < network_openness("egress")


def test_isolation_strength_orders_none_container_vm():
    from tai42_contract.sandbox import isolation_strength

    assert isolation_strength("none") < isolation_strength("container") < isolation_strength("vm")


# -- Errors --------------------------------------------------------------------


def test_error_family_all_derive_from_sandbox_error_and_the_class_tells_a_refusal_from_a_failure():
    from tai42_contract.sandbox import (
        SandboxCreateTakenOverError,
        SandboxDiskLostError,
        SandboxDurabilityChangeError,
        SandboxEnvironmentNotReadyError,
        SandboxEphemeralSleepError,
        SandboxError,
        SandboxExecTimeoutError,
        SandboxFileNotFoundError,
        SandboxIsADirectoryError,
        SandboxNotADirectoryError,
        SandboxNotATarStreamError,
        SandboxPathOutsideWorkspaceError,
        SandboxPlatformPathError,
        SandboxPutFileBoundError,
        SandboxRefusedError,
        SandboxSessionBeingCreatedError,
        SandboxSessionHasNoTtlError,
        SandboxSessionNotFoundError,
        SandboxSessionNotRunningError,
        SandboxSpecRejectedError,
        SandboxTarMemberOutsideWorkspaceError,
        SandboxUnavailableError,
        SandboxVerbNotSupportedError,
        SandboxWorkspaceHeldBySessionError,
        SandboxWorkspaceHeldError,
    )

    refusals = (
        SandboxSessionNotFoundError,
        SandboxFileNotFoundError,
        SandboxIsADirectoryError,
        SandboxSpecRejectedError,
        SandboxVerbNotSupportedError,
        SandboxWorkspaceHeldError,
        SandboxWorkspaceHeldBySessionError,
        SandboxDurabilityChangeError,
        SandboxSessionBeingCreatedError,
        SandboxEphemeralSleepError,
        SandboxEnvironmentNotReadyError,
        SandboxSessionHasNoTtlError,
        SandboxSessionNotRunningError,
        SandboxPathOutsideWorkspaceError,
        SandboxTarMemberOutsideWorkspaceError,
        SandboxNotADirectoryError,
        SandboxPlatformPathError,
        SandboxPutFileBoundError,
        SandboxNotATarStreamError,
        SandboxDiskLostError,
    )
    for cls in refusals:
        assert issubclass(cls, SandboxRefusedError)
    assert issubclass(SandboxRefusedError, SandboxError)
    for cls in (SandboxError, SandboxUnavailableError, SandboxExecTimeoutError, SandboxCreateTakenOverError):
        assert issubclass(cls, SandboxError)
        assert not issubclass(cls, SandboxRefusedError)


def test_several_failed_acts_of_a_verb_are_one_failure_of_the_verb_through_every_split():
    from tai42_contract.errors import ErrorKind, error_kind
    from tai42_contract.sandbox import SandboxActsFailedError, SandboxError, SandboxRefusedError

    engine = SandboxError("engine")
    refused = SandboxRefusedError("no")
    failed = SandboxActsFailedError("sandbox reap: 2 act(s) failed", [engine, refused])
    failed.add_note("made: A")

    assert isinstance(failed, ExceptionGroup)
    assert isinstance(failed, SandboxError)
    assert not isinstance(failed, SandboxRefusedError)
    assert error_kind(failed) is ErrorKind.UPSTREAM_ERROR
    refusals, rest = failed.split(SandboxRefusedError)
    assert isinstance(refusals, SandboxActsFailedError)
    assert isinstance(rest, SandboxActsFailedError)
    assert (refusals.exceptions, rest.exceptions) == ((refused,), (engine,))
    assert rest.__notes__ == ["made: A"]
    assert isinstance(failed.subgroup(SandboxRefusedError), SandboxActsFailedError)


def test_the_refusal_texts_are_the_contract_s_words():
    from tai42_contract.sandbox import (
        SandboxDiskLostError,
        SandboxIsADirectoryError,
        SandboxNotATarStreamError,
        SandboxPathOutsideWorkspaceError,
        SandboxPlatformPathError,
        SandboxPutFileBoundError,
        SandboxSessionHasNoTtlError,
        SandboxVerbNotSupportedError,
    )

    refused = SandboxVerbNotSupportedError("sleep_session", "SomeSandbox")
    assert str(refused) == "sleep_session: not supported by SomeSandbox"
    assert (refused.verb, refused.provider) == ("sleep_session", "SomeSandbox")
    assert str(SandboxSessionHasNoTtlError("s1")) == "this session has no TTL"
    outside = SandboxPathOutsideWorkspaceError("../x", "/workspace")
    assert str(outside) == "path ../x leaves the workspace"
    assert (outside.path, outside.root) == ("../x", "/workspace")
    assert str(SandboxPlatformPathError(".tai42-session")) == "path .tai42-session is the platform's"
    a_directory = SandboxIsADirectoryError("skills")
    assert (str(a_directory), a_directory.path) == ("path 'skills' is a directory", "skills")
    bound = SandboxPutFileBoundError(2, 1)
    assert str(bound) == "a put of 2 bytes passes the bound 1"
    assert (bound.size, bound.limit) == (2, 1)
    not_a_tar = SandboxNotATarStreamError("truncated header")
    assert str(not_a_tar) == "the directory transfer is not a tar stream: truncated header"
    assert not_a_tar.reason == "truncated header"
    assert str(SandboxDiskLostError("workspace", None)) == "workspace lost: no marker"
    assert str(SandboxDiskLostError("workspace", "k2")) == "workspace lost: marker of k2"
    assert str(SandboxDiskLostError("home", None)) == "home lost: no marker"
    assert str(SandboxDiskLostError("home", "k2")) == "home lost: marker of k2"


def test_an_act_on_a_session_whose_compute_is_not_up_is_refused_naming_its_state():
    from tai42_contract.sandbox import SandboxSessionNotRunningError

    refused = SandboxSessionNotRunningError("s1", "asleep")
    assert str(refused) == "session s1 is asleep: its compute is not up"
    assert (refused.session_id, refused.state) == ("s1", "asleep")


def test_a_tar_member_outside_the_workspace_is_refused_naming_the_member():
    from tai42_contract.sandbox import SandboxPathOutsideWorkspaceError, SandboxTarMemberOutsideWorkspaceError

    refused = SandboxTarMemberOutsideWorkspaceError("../x")
    assert str(refused) == "tar member ../x leaves the workspace"
    assert refused.member == "../x"
    # A door that answers a path's refusal with its own text still gives this one's.
    assert not isinstance(refused, SandboxPathOutsideWorkspaceError)


def test_a_directory_verb_at_something_else_is_refused_naming_the_path():
    from tai42_contract.sandbox import SandboxNotADirectoryError

    refused = SandboxNotADirectoryError("a.txt")
    assert str(refused) == "path 'a.txt' is not a directory"
    assert refused.path == "a.txt"


def test_a_create_over_a_key_whose_session_is_up_is_refused_naming_the_key():
    from tai42_contract.sandbox import SandboxWorkspaceHeldError

    refused = SandboxWorkspaceHeldError("ws-1")
    assert str(refused) == "a session is up on workspace ws-1"
    assert refused.workspace_key == "ws-1"


def test_a_removal_of_a_held_workspace_is_refused_naming_the_session_that_holds_it():
    from tai42_contract.sandbox import SandboxWorkspaceHeldBySessionError

    refused = SandboxWorkspaceHeldBySessionError("ws-1", "s1")
    assert str(refused) == "workspace ws-1 is held by session s1"
    assert (refused.workspace_key, refused.session_id) == ("ws-1", "s1")


def test_an_ephemeral_spec_over_durable_disks_is_a_rejected_spec():
    from tai42_contract.sandbox import SandboxDurabilityChangeError, SandboxSpecRejectedError

    refused = SandboxDurabilityChangeError("ws-1")
    assert isinstance(refused, SandboxSpecRejectedError)
    assert str(refused) == "workspace ws-1 has durable disks: a wake cannot change durability"
    assert refused.workspace_key == "ws-1"


def test_a_sleep_or_a_destroy_of_a_session_being_created_is_refused_naming_the_key():
    from tai42_contract.sandbox import SandboxSessionBeingCreatedError

    refused = SandboxSessionBeingCreatedError("ws-1")
    assert str(refused) == "a session is being created on workspace ws-1"
    assert refused.workspace_key == "ws-1"


def test_a_sleep_of_an_ephemeral_session_is_refused_with_its_reason():
    from tai42_contract.sandbox import SandboxEphemeralSleepError

    refused = SandboxEphemeralSleepError("s1")
    assert str(refused) == "an ephemeral session cannot sleep: its one disk dies with its compute"
    assert refused.session_id == "s1"


def test_a_create_on_an_environment_that_is_not_ready_is_refused_naming_its_key():
    from tai42_contract.sandbox import SandboxEnvironmentNotReadyError

    refused = SandboxEnvironmentNotReadyError("sha256:ab")
    assert str(refused) == "prepared environment sha256:ab is not ready"
    assert refused.cache_key == "sha256:ab"


def test_a_create_taken_over_by_another_worker_is_a_failure_naming_the_key():
    from tai42_contract.sandbox import SandboxCreateTakenOverError

    failed = SandboxCreateTakenOverError("ws-1")
    assert str(failed) == "the create of workspace ws-1 was taken over by another worker"
    assert failed.workspace_key == "ws-1"


def test_the_marker_file_is_the_contract_s_name():
    from tai42_contract.sandbox import SESSION_MARKER_NAME

    assert SESSION_MARKER_NAME == ".tai42-session"


def test_session_not_found_carries_id():
    from tai42_contract.sandbox import SandboxSessionNotFoundError

    err = SandboxSessionNotFoundError("s9")
    assert err.session_id == "s9"
    assert "s9" in str(err)


def test_file_not_found_carries_path():
    from tai42_contract.sandbox import SandboxError, SandboxFileNotFoundError

    err = SandboxFileNotFoundError("/w/a.txt")
    assert err.path == "/w/a.txt"
    assert "/w/a.txt" in str(err)
    assert isinstance(err, SandboxError)


def test_file_not_found_importable_from_public_path():
    import tai42_contract.sandbox as sandbox

    assert hasattr(sandbox, "SandboxFileNotFoundError")
    assert "SandboxFileNotFoundError" in sandbox.__all__


def test_exec_timeout_carries_lengths_never_content():
    from tai42_contract.sandbox import SandboxExecTimeoutError

    err = SandboxExecTimeoutError(timeout_seconds=2.5, stdout_len=10, stderr_len=4)
    assert err.timeout_seconds == 2.5
    assert err.stdout_len == 10
    assert err.stderr_len == 4
    # Only lengths — the message reports byte counts, never captured output.
    assert "10 bytes" in str(err)
    assert "4 bytes" in str(err)


def test_exec_timeout_names_one_byte_as_one():
    from tai42_contract.sandbox import SandboxExecTimeoutError

    err = SandboxExecTimeoutError(timeout_seconds=2.0, stdout_len=1, stderr_len=1)
    assert str(err) == "sandbox exec exceeded its 2.0s timeout (stdout 1 byte, stderr 1 byte)"


# -- Capabilities --------------------------------------------------------------


def test_a_provider_that_declares_nothing_offers_nothing():
    from tai42_contract.sandbox import ProviderCapabilities

    capabilities = ProviderCapabilities()
    assert capabilities.tiers == frozenset()
    assert capabilities.isolation == frozenset()
    assert capabilities.environment is None
    assert not any(
        (
            capabilities.egress_allow_list,
            capabilities.internal_cidrs,
            capabilities.caps,
            capabilities.create_env,
            capabilities.disk_classes,
        )
    )


def test_an_environment_capability_names_its_form_and_offers_no_more_unsaid():
    from tai42_contract.sandbox import SandboxEnvironmentCapability

    capability = SandboxEnvironmentCapability(form="image")
    assert (capability.apt, capability.custom_image) == (False, False)
    with pytest.raises(ValidationError):
        SandboxEnvironmentCapability.model_validate({"apt": True})


@pytest.mark.parametrize("facet", [{"tiers": ["lan"]}, {"isolation": ["jail"]}, {"home_disk": True}])
def test_a_capability_outside_the_contracts_words_is_refused(facet: dict[str, Any]):
    from tai42_contract.sandbox import ProviderCapabilities

    with pytest.raises(ValidationError):
        ProviderCapabilities.model_validate(facet)


# -- ABCs ----------------------------------------------------------------------


def test_sandbox_abcs_are_abstract():
    from tai42_contract.sandbox import Sandbox, SandboxExecHandle, SandboxSession, SessionSandbox

    for abc_cls in (Sandbox, SandboxSession, SessionSandbox, SandboxExecHandle):
        assert abc_cls.__abstractmethods__, f"{abc_cls.__name__} has no abstract methods"
        with pytest.raises(TypeError):
            abc_cls()  # pyright: ignore[reportAbstractUsage]


def test_sandbox_abstract_methods_pinned_by_name():
    from tai42_contract.sandbox import Sandbox, SandboxExecHandle, SandboxSession, SessionSandbox

    assert Sandbox.__abstractmethods__ == frozenset(
        {
            "create_session",
            "get_session",
            "list_sessions",
            "sleep_session",
            "destroy_session",
            "remove_workspace",
            "reap",
            "recover_orphans",
            "prepare_environment",
            "list_prepared_environments",
            "remove_expired_prepared_environments",
            "capabilities",
            "refuse_unheld_caps",
            "reap_interval_seconds",
        }
    )
    assert SessionSandbox.__abstractmethods__ == frozenset(
        {"workspace_path", "policy", "exec", "exec_start", "put_file", "get_file", "list_dir"}
    )
    assert SandboxSession.__abstractmethods__ == SessionSandbox.__abstractmethods__ | {
        "id",
        "info",
        "touch",
        "destroy",
    }
    assert issubclass(SandboxSession, SessionSandbox)
    assert SandboxExecHandle.__abstractmethods__ == frozenset({"write_stdin", "close_stdin", "output", "kill"})


# -- Facet: AppSandboxes / AppInteractions -------------------------------------


def test_app_sandboxes_protocol_members():
    from tai42_contract.app import AppSandboxes

    assert protocol_members(AppSandboxes) == {
        "register_sandbox",
        "sandbox",
        "require_sandbox",
        "sandbox_policy",
    }


def test_require_sandbox_return_and_raise_types_are_the_contract_types():
    from typing import get_type_hints

    from tai42_contract.app import AppSandboxes
    from tai42_contract.sandbox import Sandbox, SandboxPolicy

    # The raising acquisition chokepoint returns the provider ABC; the read accessor
    # returns the contract-defined policy the plugin imports.
    assert get_type_hints(AppSandboxes.require_sandbox)["return"] is Sandbox
    assert get_type_hints(AppSandboxes.sandbox_policy)["return"] is SandboxPolicy


def test_require_sandbox_raises_the_contract_unavailable_type():
    # ``require_sandbox`` is the single acquisition chokepoint; its declared raise is
    # the ONE contract type every consumer catches when no provider backs the seam.
    from tai42_contract.sandbox import SandboxError, SandboxUnavailableError

    assert issubclass(SandboxUnavailableError, SandboxError)


def test_app_interactions_exposes_ask_typed_by_the_contract_protocol():
    import inspect
    from typing import get_type_hints

    from tai42_contract.app import AppInteractions
    from tai42_contract.interactions import Ask

    assert protocol_members(AppInteractions) == {
        "ask",
        "check_answer",
        "form_shape_errors",
        "question_format",
        "react",
        "visit",
        "hand_over_record_input",
        "hand_over_to_tool",
        "settle_visit_claim",
        "run_answer",
        "normalise_started",
        "list_parked",
        "list_parked_for",
        "resume_parked",
        "cancel_parked",
        "current_fire_identity",
        "current_record_frames",
        "record_frames_bound",
        "note_waited_under",
        "waited_under",
        "run_record_frames",
        "bound_execution_identity_for_fire",
        "continuation_job_frame",
        "assert_resume_authorized",
        "assert_delivery_authorized",
        "claim_follow_up",
        "redelivery_horizon_seconds",
        "callback_url_prefix",
        "chain_keys_admitted",
        "settle_chained_terminal",
        "capture_run_end_record",
        "run_end_record_bound",
        "settle_run_end",
        "record_waiter",
        "keep_waiter",
        "forget_waiter",
        "owe_delivery",
        "waiter_frame",
        "deliver_run_end",
        "caller_questions",
        "kill_park",
        "kill_run_if_pending",
        "abort_parked_step",
        "withdraw_question",
    }
    # ``ask`` is a read property typed as the already-carried Ask Protocol.
    prop = inspect.getattr_static(AppInteractions, "ask")
    assert isinstance(prop, property)
    assert prop.fget is not None
    assert get_type_hints(prop.fget)["return"] is Ask


def test_app_interactions_double_threads_on_mismatch_through_the_typed_facet():
    # A double implementing the AppInteractions facet exposes an Ask callable that
    # ACCEPTS the per-ask ``on_mismatch``/``wording`` kwargs — the settability
    # a caller reaches through the typed protocol. Both protocols are runtime-checkable,
    # and calling the double captures the values, proving the kwargs are part of the
    # contract surface (not merely present on some impl).
    import asyncio
    import inspect

    from tai42_contract.app import AppInteractions
    from tai42_contract.interactions import AnswerMismatchPolicy, Ask, AskAnswer, FormReactionEvent

    # The kwargs a facet double threads must be part of the CONTRACT's own Ask
    # surface — not merely accepted by some impl double — so a caller reaches them
    # through the typed protocol.
    proto_params = inspect.signature(Ask.__call__).parameters
    assert proto_params["on_mismatch"].default is AnswerMismatchPolicy.RETRY
    assert proto_params["wording"].default is None

    captured: dict[str, object] = {}

    class _AskDouble:
        async def __call__(
            self,
            question: str,
            *,
            on_mismatch: AnswerMismatchPolicy = AnswerMismatchPolicy.RETRY,
            wording: object = None,
            **kwargs: object,
        ) -> AskAnswer:
            captured["question"] = question
            captured["on_mismatch"] = on_mismatch
            captured["wording"] = wording
            return AskAnswer(answer="ok", reply_to=None, params=None)

    class _InteractionsDouble:
        def __init__(self) -> None:
            self._ask = _AskDouble()

        @property
        def ask(self) -> Ask:
            return self._ask

        def check_answer(self, question: object, answer: object) -> object:
            return answer

        def form_shape_errors(
            self, question: object, values: object, *, fields: object = None, partial: bool = False
        ) -> list[object]:
            return []

        def question_format(self, answer_format: str, **arguments: object) -> object:
            return None

        async def react(
            self, interaction_id: str, event: FormReactionEvent, partial_values: dict[str, object]
        ) -> dict[str, object]:
            return {}

        @property
        def visit(self) -> object:
            return None

        async def hand_over_record_input(self, fire: object) -> object:
            return None

        async def hand_over_to_tool(self, fire: object) -> object:
            return None

        @property
        def settle_visit_claim(self) -> object:
            return None

        def run_answer(self, outcome: object) -> object:
            return None

        async def normalise_started(self, value: object) -> object:
            return None

        async def list_parked(self) -> list[object]:
            return []

        async def list_parked_for(self, context: object) -> list[object]:
            return []

        async def resume_parked(self, interaction_id: str, payload: object = ...) -> object:
            return None

        async def cancel_parked(self, ids: list[str]) -> object:
            return None

        def current_record_frames(self) -> tuple[RecordFrame, ...]:
            raise AssertionError("not exercised")

        def run_record_frames(self) -> tuple[RecordFrame, ...]:
            raise AssertionError("not exercised")

        def record_frames_bound(self, frames: Sequence[RecordFrame]) -> AbstractContextManager[None]:
            raise AssertionError("not exercised")

        async def note_waited_under(self, key: str, *, for_seconds: int) -> None:
            raise AssertionError("not exercised")

        async def waited_under(self, key: str) -> bool:
            raise AssertionError("not exercised")

        def current_fire_identity(self) -> tuple[str, str] | None:
            return None

        def bound_execution_identity_for_fire(self, runs_as: str | None, fingerprint: str | None) -> object:
            return None

        def continuation_job_frame(self, runs_as: str | None, fingerprint: str | None, context: object) -> object:
            return None

        async def claim_follow_up(self, completion_id: str) -> bool:
            raise AssertionError("not exercised")

        async def assert_resume_authorized(self, interaction_id: str) -> None:
            return None

        def assert_delivery_authorized(self, completion_id: str | None) -> None:
            return None

        def redelivery_horizon_seconds(self) -> int:
            return 0

        def callback_url_prefix(self) -> str | None:
            return None

        def chain_keys_admitted(self, chain_keys: object) -> object:
            return None

        async def settle_chained_terminal(self, chain_key: str, result: object) -> object:
            return result

        def capture_run_end_record(self) -> object:
            return None

        def run_end_record_bound(self, record: object) -> object:
            return None

        async def record_waiter(self, chain_key: str, door: object, *, until: object) -> None:
            return None

        async def keep_waiter(self, chain_key: str, *, until: object) -> None:
            return None

        async def forget_waiter(self, chain_key: str) -> None:
            return None

        def owe_delivery(self) -> None:
            return None

        def waiter_frame(self, chain_key: str, *, unbound: bool = False) -> object:
            return None

        async def caller_questions(self, interaction_ids: object) -> list[str]:
            return []

        async def kill_park(self, interaction_id: str, *, reason: str, terminal: str = "failed") -> bool:
            return False

        async def kill_run_if_pending(self, run_delivery_id: str, *, reason: str, terminal: str = "failed") -> bool:
            return False

        async def abort_parked_step(self, interaction_id: str, *, reason: str) -> bool:
            return False

        async def withdraw_question(self, interaction_id: str) -> bool:
            return False

        async def deliver_run_end(self, end: object, chain_key: str, *, refusal: object = None) -> None:
            return None

        async def settle_run_end(self, result: object) -> object:
            return result

    facet = _InteractionsDouble()
    assert isinstance(facet, AppInteractions)
    assert isinstance(facet.ask, Ask)

    answer = asyncio.run(
        facet.ask(
            "confirm?", on_mismatch=AnswerMismatchPolicy.BRIDGE, wording={"answer": {"rejected": "try again: {reason}"}}
        )
    )
    assert answer == AskAnswer(answer="ok", reply_to=None, params=None)
    assert captured["on_mismatch"] is AnswerMismatchPolicy.BRIDGE
    assert captured["wording"] == {"answer": {"rejected": "try again: {reason}"}}


# -- Manifest wiring: kind, binding, sandbox_module ----------------------------


def test_sandbox_kind_and_binding_mirror_backend():
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS, ManifestBinding, PluginItemKind

    assert PluginItemKind.SANDBOX.value == "sandbox"
    assert KIND_MANIFEST_BINDINGS[PluginItemKind.SANDBOX] == ManifestBinding(
        field="sandbox_module", mode="scalar_module", payload="module"
    )
    # Same wiring shape as BACKEND, the scalar-module sibling.
    assert KIND_MANIFEST_BINDINGS[PluginItemKind.SANDBOX].mode == KIND_MANIFEST_BINDINGS[PluginItemKind.BACKEND].mode


def test_manifest_sandbox_module_field():
    from tai42_contract.manifest import Manifest

    assert "sandbox_module" in Manifest.model_fields
    assert Manifest().sandbox_module is None
    assert Manifest(sandbox_module="tai42_sandbox_docker").sandbox_module == "tai42_sandbox_docker"


def _sandbox(**overrides: object):
    """A provider whose verbs are never called."""
    from tai42_contract.sandbox import Sandbox

    return type("_Sandbox", (Sandbox,), {**dict.fromkeys(Sandbox.__abstractmethods__), **overrides})()


def test_a_provider_that_needs_no_setting_names_none_missing():
    assert _sandbox().missing_settings() == ()


def test_a_provider_names_the_settings_it_lacks():
    def missing_settings(_: object) -> tuple[str, ...]:
        return ("A_VAR",)

    assert _sandbox(missing_settings=missing_settings).missing_settings() == ("A_VAR",)
