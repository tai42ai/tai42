"""The names of a key's engine objects and the neutral spec → engine ContainerCreate payload mapping (no engine)."""

from __future__ import annotations

import re
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    PreparedEnvironmentRef,
    SandboxError,
    SandboxNetwork,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import ComputeMarkers, ReadyEnvironment

from tai42_sandbox_docker.container_config import (
    MARKER_MAC,
    EngineCaps,
    build_container_config,
    container_name,
    effective_caps,
    engine_caps,
    home_volume_name,
    random_mac_address,
    refuse_unheld_by_engine,
    reported_caps,
    session_image,
    workspace_volume_name,
)

from .conftest import CAPLESS_ENGINE_INFO, HOLDING_ENGINE_INFO, session_spec

_MAC = "02:00:5e:10:00:01"


def _config(
    *,
    way_hosts: tuple[str, ...] = (),
    image_user: str = "",
    default_cpu: float | None = None,
    default_memory_mb: int | None = None,
    **fields: Any,
) -> dict[str, Any]:
    spec: SandboxSessionSpec = session_spec(**fields)
    markers = ComputeMarkers.of_session(workspace_key="ws9", row_id="row1", spec=spec, way_hosts=way_hosts)
    return build_container_config(
        spec,
        image=session_image(spec, None),
        image_user=image_user,
        markers=markers,
        mac_address=_MAC,
        default_cpu=default_cpu,
        default_memory_mb=default_memory_mb,
    )


def test_a_persistent_container_is_named_from_its_key_alone() -> None:
    assert container_name("ws9", "persistent") == "tai-sbx.ws9"


def test_an_ephemeral_containers_name_is_drawn_anew() -> None:
    first, second = container_name("ws9", "ephemeral"), container_name("ws9", "ephemeral")
    assert re.fullmatch(r"tai-sbx\.ws9\.[0-9a-f]{8}", first)
    assert first != second


def test_no_two_keys_share_an_object_name() -> None:
    assert workspace_volume_name("ws9") == "tai-sbx.ws9.workspace"
    assert home_volume_name("ws9") == "tai-sbx.ws9.home"
    keys = ("x", "home-x", "x-home", "workspace", "home")
    names = [name(key) for key in keys for name in (workspace_volume_name, home_volume_name)]
    names += [container_name(key, "persistent") for key in keys]
    assert len(set(names)) == len(names)


def test_a_mac_address_is_random_locally_administered_and_unicast() -> None:
    addresses = {random_mac_address() for _ in range(200)}
    assert len(addresses) == 200
    for address in addresses:
        assert re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", address)
        assert int(address[:2], 16) & 0b11 == 0b10


@pytest.mark.parametrize(
    ("tier", "network"), [("none", "tai-sbx-none"), ("internal", "tai-sbx-internal"), ("egress", "tai-sbx-egress")]
)
def test_a_container_joins_its_tiers_network_under_the_given_mac(tier: SandboxNetwork, network: str) -> None:
    config = _config(network=tier)
    assert config["HostConfig"]["NetworkMode"] == network
    assert config["NetworkingConfig"] == {"EndpointsConfig": {network: {"MacAddress": _MAC}}}
    assert config["Labels"][MARKER_MAC] == _MAC


def test_the_labels_are_the_kits_markers_and_the_mac_alone() -> None:
    config = _config(labels={"team": "conf"}, way_hosts=("192.0.2.1/32", "2001:db8::1/128"))
    assert config["Labels"] == {
        "tai42.sandbox": "1",
        "tai42.sandbox.workspace": "ws9",
        "tai42.sandbox.row": "row1",
        "tai42.sandbox.durability": "ephemeral",
        "tai42.sandbox.network": "egress",
        "tai42.sandbox.way_hosts": "192.0.2.1/32,2001:db8::1/128",
        "tai42.sandbox.docker.mac": _MAC,
    }


@pytest.mark.parametrize(("image_user", "named"), [("box:staff", "box:staff"), ("", "0")])
def test_the_container_names_its_image_s_user_or_root_where_the_image_names_none(image_user: str, named: str) -> None:
    assert _config(image_user=image_user)["User"] == named


def test_the_specs_env_is_nowhere_in_the_payload() -> None:
    config = _config(env={"TOKEN": SecretStr("s3cr3t")})
    assert "Env" not in config
    assert "TOKEN" not in repr(config)
    assert "s3cr3t" not in repr(config)


def test_an_ephemeral_session_mounts_one_anonymous_workspace_volume() -> None:
    assert _config(durability="ephemeral")["HostConfig"]["Mounts"] == [
        {"Target": "/workspace", "Source": "", "Type": "volume", "ReadOnly": False}
    ]


def test_a_persistent_session_mounts_its_keys_two_volumes() -> None:
    assert _config(durability="persistent", home_path="/home/agent")["HostConfig"]["Mounts"] == [
        {"Target": "/workspace", "Source": "tai-sbx.ws9.workspace", "Type": "volume", "ReadOnly": False},
        {"Target": "/home/agent", "Source": "tai-sbx.ws9.home", "Type": "volume", "ReadOnly": False},
    ]


def test_a_persistent_home_at_the_workspace_is_rejected() -> None:
    with pytest.raises(SandboxSpecRejectedError, match=r"home_path '/workspace'"):
        _config(durability="persistent", home_path="/workspace")


def test_the_platform_s_private_directory_is_a_tmpfs_apart_from_the_temp_folder() -> None:
    assert _config()["HostConfig"]["Tmpfs"] == {"/run/tai42": "mode=1777"}


def test_the_container_is_hardened_and_idles_under_an_init_whatever_the_image_s_entrypoint() -> None:
    config = _config()
    host = config["HostConfig"]
    assert host["SecurityOpt"] == ["no-new-privileges"]
    assert host["CapDrop"] == ["ALL"]
    assert host["Privileged"] is False
    assert host["ReadonlyRootfs"] is False
    assert host["Init"] is True
    assert "Binds" not in host
    assert config["WorkingDir"] == "/workspace"
    assert (config["Entrypoint"], config["Cmd"]) == (["sleep", "infinity"], [])
    assert config["Image"] == "img:1"


def test_a_specs_caps_win_over_the_defaults() -> None:
    host = _config(cpu=2.0, memory_mb=512, default_cpu=1.0, default_memory_mb=256)["HostConfig"]
    assert (host["NanoCpus"], host["Memory"]) == (2_000_000_000, 512 * 1024 * 1024)


def test_the_defaults_cap_a_spec_that_names_none() -> None:
    host = _config(default_cpu=1.0, default_memory_mb=256)["HostConfig"]
    assert (host["NanoCpus"], host["Memory"]) == (1_000_000_000, 256 * 1024 * 1024)


def test_no_cap_is_set_where_neither_names_one() -> None:
    host = _config()["HostConfig"]
    assert "NanoCpus" not in host
    assert "Memory" not in host


@pytest.mark.parametrize(("fields", "named"), [({"cpu": 0}, "cpu cap"), ({"memory_mb": 0}, "memory_mb cap")])
def test_a_cap_that_is_not_positive_is_rejected(fields: dict[str, Any], named: str) -> None:
    with pytest.raises(SandboxSpecRejectedError, match=named):
        _config(**fields)


@pytest.mark.parametrize(
    ("info", "held"),
    [
        (HOLDING_ENGINE_INFO, EngineCaps(cpu=True, memory=True)),
        (CAPLESS_ENGINE_INFO, EngineCaps(cpu=False, memory=False)),
        ({**HOLDING_ENGINE_INFO, "MemoryLimit": False}, EngineCaps(cpu=True, memory=False)),
    ],
    ids=["both", "neither", "cpu-alone"],
)
def test_the_caps_an_engine_holds_are_read_each_from_its_own_field(info: dict[str, Any], held: EngineCaps) -> None:
    assert engine_caps(info) == held


@pytest.mark.parametrize(
    ("asked", "defaults", "effective"),
    [
        ((1.5, 512), (2.0, 1024), (1.5, 512)),
        ((None, None), (2.0, 1024), (2.0, 1024)),
        ((1.5, None), (None, 1024), (1.5, 1024)),
        ((None, None), (None, None), (None, None)),
    ],
    ids=["asked", "defaults", "one-of-each", "none"],
)
def test_the_caps_in_effect_are_the_asked_ones_then_the_defaults(
    asked: tuple[float | None, int | None],
    defaults: tuple[float | None, int | None],
    effective: tuple[float | None, int | None],
) -> None:
    assert effective_caps(*asked, *defaults) == effective


@pytest.mark.parametrize(
    ("held", "refusal"),
    [
        (
            EngineCaps(cpu=False, memory=False),
            "the Docker engine cannot enforce cpu 1.5 (CpuCfsQuota false), memory_mb 512 (MemoryLimit false)",
        ),
        (EngineCaps(cpu=True, memory=False), "the Docker engine cannot enforce memory_mb 512 (MemoryLimit false)"),
    ],
    ids=["neither", "cpu-alone"],
)
def test_each_cap_the_engine_does_not_hold_is_named_in_the_refusal(held: EngineCaps, refusal: str) -> None:
    with pytest.raises(SandboxSpecRejectedError) as refused:
        refuse_unheld_by_engine(1.5, 512, held=held)
    assert str(refused.value) == refusal


def test_caps_the_engine_holds_or_nobody_names_are_not_refused() -> None:
    refuse_unheld_by_engine(1.5, 512, held=EngineCaps(cpu=True, memory=True))
    refuse_unheld_by_engine(None, None, held=EngineCaps(cpu=False, memory=False))


def test_a_session_runs_its_spec_s_image() -> None:
    assert _config()["Image"] == "img:1"


def test_a_session_on_a_prepared_environment_runs_the_environment_s_image() -> None:
    spec = session_spec(image=None, prepared_environment=PreparedEnvironmentRef(cache_key="sha256:" + "a" * 64))
    environment = ReadyEnvironment(mount="/opt/tai-env", provider_ref={"image": "sha256:built"})
    assert session_image(spec, environment) == "sha256:built"


def test_a_spec_with_no_image_and_no_environment_is_refused() -> None:
    spec = session_spec().model_copy(update={"image": None})
    with pytest.raises(SandboxError, match="no image"):
        session_image(spec, None)


@pytest.mark.parametrize(
    ("host_config", "caps"),
    [
        ({"NanoCpus": 1_500_000_000, "Memory": 512 * 1024 * 1024}, (1.5, 512)),
        ({"NanoCpus": 0, "Memory": 0}, (None, None)),
        ({}, (None, None)),
    ],
    ids=["capped", "reported-as-zero", "absent"],
)
def test_the_caps_a_container_reports_read_in_cores_and_megabytes(
    host_config: dict[str, int], caps: tuple[float | None, float | None]
) -> None:
    assert reported_caps(host_config) == caps
