"""Where this host reaches the container engine of the compose file's ``sandbox`` profile.

The compose profile is the one home of the engine's coordinates, so both the suites that drive the docker sandbox
provider in the pytest process and the stacks that run it in a server read them from it.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

#: The directory the compose file is read from.
E2E_DIR = Path(__file__).resolve().parents[2]

#: The command that acts on the ``sandbox`` profile.
COMPOSE_SANDBOX = ("docker", "compose", "--profile", "sandbox")

#: The profile's container engine.
ENGINE_SERVICE = "sandbox-engine"


def sandbox_profile() -> dict[str, Any]:
    """The ``sandbox`` compose profile as compose resolves it, its variables interpolated."""
    argv = [*COMPOSE_SANDBOX, "config", "--format", "json"]
    result = subprocess.run(argv, cwd=E2E_DIR, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"`{' '.join(argv)}` failed ({result.returncode}): {result.stderr}")
    return json.loads(result.stdout)


def engine_provider_env(profile: dict[str, Any]) -> dict[str, str]:
    """The docker provider's settings that point it at the engine of ``profile``.

    They are its control API published on loopback, its client certificates in the host dir of their bind mount, and
    its own image, which the provider's packet filter runs."""
    engine = profile["services"][ENGINE_SERVICE]
    [control_api] = engine["ports"]
    [cert_mount] = engine["volumes"]
    cert_dir = Path(cert_mount["source"])
    return {
        "SANDBOX_DOCKER_HOST": f"tcp://{control_api['host_ip']}:{control_api['published']}",
        "SANDBOX_DOCKER_NETFILTER_IMAGE": engine["image"],
        "SANDBOX_DOCKER_TLS_CERT_PATH": str(cert_dir / "cert.pem"),
        "SANDBOX_DOCKER_TLS_KEY_PATH": str(cert_dir / "key.pem"),
        "SANDBOX_DOCKER_TLS_CA_PATH": str(cert_dir / "ca.pem"),
    }
