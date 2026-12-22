"""Where the harness finds the compose file's sandbox engine: the profile compose resolves, and the docker provider's
settings read from it. A command standing in for ``docker`` answers, so no docker is needed."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_e2e.sandbox_engine import E2E_DIR, engine_provider_env, sandbox_profile

pytestmark = pytest.mark.needs("no-stack")


def _docker(directory: Path, script: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put a ``docker`` command that runs ``script`` first on the ``PATH``."""
    command = directory / "docker"
    command.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}:/usr/bin:/bin")


def test_the_profile_is_the_one_compose_resolves_beside_the_compose_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _docker(tmp_path, 'printf \'{"cwd": "%s", "argv": "%s"}\' "$(pwd -P)" "$*"', monkeypatch)
    assert sandbox_profile() == {"cwd": str(E2E_DIR), "argv": "compose --profile sandbox config --format json"}
    assert (E2E_DIR / "compose.yml").is_file()


def test_a_profile_compose_cannot_resolve_is_refused_with_its_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _docker(tmp_path, "echo 'no such profile' >&2; exit 3", monkeypatch)
    with pytest.raises(RuntimeError) as raised:
        sandbox_profile()
    assert str(raised.value) == (
        "`docker compose --profile sandbox config --format json` failed (3): no such profile\n"
    )


def test_the_provider_is_pointed_at_the_engine_s_published_address_its_certificates_and_its_image() -> None:
    engine = {
        "image": "registry.example/engine@sha256:0",
        "ports": [{"host_ip": "127.0.0.1", "target": 2376, "published": "12376"}],
        "volumes": [{"type": "bind", "source": "/certs-of-the-engine", "target": "/certs/client"}],
    }
    profile = {"services": {"sandbox-engine": engine}}
    assert engine_provider_env(profile) == {
        "SANDBOX_DOCKER_HOST": "tcp://127.0.0.1:12376",
        "SANDBOX_DOCKER_NETFILTER_IMAGE": "registry.example/engine@sha256:0",
        "SANDBOX_DOCKER_TLS_CERT_PATH": "/certs-of-the-engine/cert.pem",
        "SANDBOX_DOCKER_TLS_KEY_PATH": "/certs-of-the-engine/key.pem",
        "SANDBOX_DOCKER_TLS_CA_PATH": "/certs-of-the-engine/ca.pem",
    }
