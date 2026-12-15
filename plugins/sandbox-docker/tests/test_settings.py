"""The ``SANDBOX_DOCKER_`` settings group."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tai42_kit.sandbox import SandboxDispatchSettings

from tai42_sandbox_docker.settings import DockerSandboxSettings, docker_sandbox_settings

NETFILTER_IMAGE = "docker:28-dind-rootless@sha256:" + "0" * 64


def test_env_prefix_and_the_required_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_DOCKER_HOST", "tcp://engine:2376")
    monkeypatch.setenv("SANDBOX_DOCKER_NETFILTER_IMAGE", NETFILTER_IMAGE)
    settings = DockerSandboxSettings()  # pyright: ignore[reportCallIssue]  # the required names from env
    assert settings.host == "tcp://engine:2376"
    assert settings.netfilter_image == NETFILTER_IMAGE


@pytest.mark.parametrize("unset", ["SANDBOX_DOCKER_HOST", "SANDBOX_DOCKER_NETFILTER_IMAGE"])
def test_a_required_name_has_no_default(monkeypatch: pytest.MonkeyPatch, unset: str) -> None:
    monkeypatch.setenv("SANDBOX_DOCKER_HOST", "tcp://engine:2376")
    monkeypatch.setenv("SANDBOX_DOCKER_NETFILTER_IMAGE", NETFILTER_IMAGE)
    monkeypatch.delenv(unset)
    field = unset.removeprefix("SANDBOX_DOCKER_").lower()
    with pytest.raises(ValidationError, match=rf"{field}\n  Field required"):
        DockerSandboxSettings()  # pyright: ignore[reportCallIssue]  # one required name is unset


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setenv("SANDBOX_DOCKER_NETFILTER_IMAGE", NETFILTER_IMAGE)
    settings = DockerSandboxSettings()  # pyright: ignore[reportCallIssue]  # the required names from env
    assert settings.tls_verify is True
    assert settings.tls_cert_path == "/certs/client/cert.pem"
    assert settings.tls_key_path == "/certs/client/key.pem"
    assert settings.tls_ca_path == "/certs/client/ca.pem"
    assert settings.default_cpu is None
    assert settings.default_memory_mb is None
    assert settings.pull_policy == "missing"
    # Inherited lifecycle knobs from the kit dispatch mixin.
    assert settings.reap_interval_seconds == 300
    assert settings.exec_default_timeout_seconds == 300


def test_mixes_in_dispatch_settings() -> None:
    assert issubclass(DockerSandboxSettings, SandboxDispatchSettings)


def test_settings_accessor_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_DOCKER_HOST", "tcp://engine:2376")
    monkeypatch.setenv("SANDBOX_DOCKER_NETFILTER_IMAGE", NETFILTER_IMAGE)
    from tai42_kit.settings import reset_all_settings

    reset_all_settings()
    first = docker_sandbox_settings()
    second = docker_sandbox_settings()
    assert first is second
    reset_all_settings()


def test_a_reload_reads_the_netfilter_image_anew(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("SANDBOX_DOCKER_HOST", "tcp://engine:2376")
    monkeypatch.setenv("SANDBOX_DOCKER_NETFILTER_IMAGE", NETFILTER_IMAGE)
    reset_all_settings()
    assert docker_sandbox_settings().netfilter_image == NETFILTER_IMAGE
    changed = "docker:28-dind-rootless@sha256:" + "1" * 64
    monkeypatch.setenv("SANDBOX_DOCKER_NETFILTER_IMAGE", changed)
    reset_all_settings()
    assert docker_sandbox_settings().netfilter_image == changed
    reset_all_settings()
