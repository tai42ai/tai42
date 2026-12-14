"""Where the harness finds the compose file's sandbox engine: its address and its client certificates."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_e2e.sandbox_engine import engine_provider_env, engine_tls_paths

pytestmark = pytest.mark.needs("no-stack")

_E2E_DIR = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in (
        "SANDBOX_DOCKER_TEST_HOST",
        "TAI_E2E_SANDBOX_CERT_DIR",
        "SANDBOX_DOCKER_TLS_CERT_PATH",
        "SANDBOX_DOCKER_TLS_KEY_PATH",
        "SANDBOX_DOCKER_TLS_CA_PATH",
    ):
        monkeypatch.delenv(variable, raising=False)


def test_the_certificates_are_where_the_compose_file_mounts_them_by_default() -> None:
    assert engine_tls_paths() == {
        "tls_cert_path": str(_E2E_DIR / ".sandbox-certs" / "cert.pem"),
        "tls_key_path": str(_E2E_DIR / ".sandbox-certs" / "key.pem"),
        "tls_ca_path": str(_E2E_DIR / ".sandbox-certs" / "ca.pem"),
    }


def test_the_certificate_dir_is_the_configured_one_and_a_named_file_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_E2E_SANDBOX_CERT_DIR", str(tmp_path))
    monkeypatch.setenv("SANDBOX_DOCKER_TLS_KEY_PATH", "/keys/engine.pem")
    assert engine_tls_paths() == {
        "tls_cert_path": str(tmp_path / "cert.pem"),
        "tls_key_path": "/keys/engine.pem",
        "tls_ca_path": str(tmp_path / "ca.pem"),
    }


def test_a_server_is_given_the_engine_s_address_and_its_certificates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANDBOX_DOCKER_TEST_HOST", "tcp://127.0.0.1:2376")
    monkeypatch.setenv("TAI_E2E_SANDBOX_CERT_DIR", str(tmp_path))
    assert engine_provider_env() == {
        "SANDBOX_DOCKER_HOST": "tcp://127.0.0.1:2376",
        "SANDBOX_DOCKER_TLS_CERT_PATH": str(tmp_path / "cert.pem"),
        "SANDBOX_DOCKER_TLS_KEY_PATH": str(tmp_path / "key.pem"),
        "SANDBOX_DOCKER_TLS_CA_PATH": str(tmp_path / "ca.pem"),
    }


def test_no_address_is_refused_naming_its_variable() -> None:
    with pytest.raises(RuntimeError) as raised:
        engine_provider_env()
    assert str(raised.value) == (
        "SANDBOX_DOCKER_TEST_HOST is unset: a stack on the docker sandbox provider needs the engine of the compose "
        "file's `sandbox` profile"
    )
