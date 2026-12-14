"""Where this host reaches the container engine of the compose file's ``sandbox`` profile.

The engine publishes its control API on loopback and shares its client certificates through a bind mount, so both
the suites that drive the docker sandbox provider in the pytest process and the stacks that run it in a server read
the same address and the same files.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TypedDict

#: The variable that holds the engine's ``tcp://`` address.
ENGINE_HOST_VARIABLE = "SANDBOX_DOCKER_TEST_HOST"

_E2E_DIR = Path(__file__).resolve().parents[2]


class EngineTlsPaths(TypedDict):
    """The client certificate files, each under the docker provider's own name for it."""

    tls_cert_path: str
    tls_key_path: str
    tls_ca_path: str


def engine_tls_paths() -> EngineTlsPaths:
    """The engine's client certificates on this host.

    They are in ``TAI_E2E_SANDBOX_CERT_DIR`` as the compose file mounts it, ``e2e/.sandbox-certs`` where it is unset;
    a ``SANDBOX_DOCKER_TLS_*_PATH`` the environment names wins over its file."""
    configured = os.environ.get("TAI_E2E_SANDBOX_CERT_DIR", "")
    cert_dir = (Path(configured).expanduser() if configured else _E2E_DIR / ".sandbox-certs").resolve()
    return EngineTlsPaths(
        tls_cert_path=os.environ.get("SANDBOX_DOCKER_TLS_CERT_PATH", str(cert_dir / "cert.pem")),
        tls_key_path=os.environ.get("SANDBOX_DOCKER_TLS_KEY_PATH", str(cert_dir / "key.pem")),
        tls_ca_path=os.environ.get("SANDBOX_DOCKER_TLS_CA_PATH", str(cert_dir / "ca.pem")),
    )


def engine_provider_env() -> dict[str, str]:
    """The docker provider's settings that point a server at the engine."""
    host = os.environ.get(ENGINE_HOST_VARIABLE)
    if not host:
        raise RuntimeError(
            f"{ENGINE_HOST_VARIABLE} is unset: a stack on the docker sandbox provider needs the engine of the compose "
            "file's `sandbox` profile"
        )
    paths = {f"SANDBOX_DOCKER_{name.upper()}": str(path) for name, path in engine_tls_paths().items()}
    return {"SANDBOX_DOCKER_HOST": host, **paths}
