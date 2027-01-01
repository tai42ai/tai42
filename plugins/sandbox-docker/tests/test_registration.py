"""Import-time registration: the provider class is registered on ``tai42_app``."""

from __future__ import annotations

import pytest

from tai42_sandbox_docker.provider import DockerSandbox
from tai42_sandbox_docker.settings import DockerSandboxSettings


def test_provider_class_registered(stub_app) -> None:
    assert stub_app.sandboxes.registered_cls is DockerSandbox


def test_registration_keeps_concrete_class() -> None:
    # The registration is a plain call, not a decorator, so the class type is intact.
    assert isinstance(DockerSandbox, type)
    assert DockerSandbox.__name__ == "DockerSandbox"


_HOST = "SANDBOX_DOCKER_HOST"
_IMAGE = "SANDBOX_DOCKER_NETFILTER_IMAGE"


@pytest.mark.parametrize(
    ("present", "missing"), [((), (_HOST, _IMAGE)), ((_HOST,), (_IMAGE,)), ((_IMAGE,), (_HOST,)), ((_HOST, _IMAGE), ())]
)
def test_the_unset_required_settings_are_named_as_missing(
    monkeypatch: pytest.MonkeyPatch, present: tuple[str, ...], missing: tuple[str, ...]
) -> None:
    for name in (_HOST, _IMAGE):
        monkeypatch.delenv(name, raising=False)
    for name in present:
        monkeypatch.setenv(name, "set")
    assert DockerSandbox().missing_settings() == missing


def test_injected_settings_leave_nothing_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (_HOST, _IMAGE):
        monkeypatch.delenv(name, raising=False)
    settings = DockerSandboxSettings(host="tcp://engine:2376", netfilter_image="engine@sha256:0")
    assert DockerSandbox(settings=settings).missing_settings() == ()
