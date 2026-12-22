"""A prepared environment as an image the engine builds: its Dockerfile, its tag, the build's request and its output.

A base image and its packages become a Dockerfile installing every package as root, since the base
image's user owns neither the interpreter's site-packages nor npm's global prefix, then switching
back to that user. The engine's image store is the cache: the image is tagged from the key alone.
"""

from __future__ import annotations

import io
import json
import re
import tarfile
from collections import deque
from collections.abc import AsyncIterable

from tai42_contract.sandbox import PreparedEnvironment, SandboxError
from tai42_kit.sandbox import ClaimRenewal, EnvironmentMarkers
from tai42_kit.sandbox.environment import MaterialisationCommand, materialisation_commands

# Where a built image holds its environment: outside the home, which a persistent session's home disk mounts over.
ENVIRONMENT_MOUNT = "/opt/tai-env"

# The repository every built environment image is tagged in.
ENVIRONMENT_REPOSITORY = "tai-env"

_DIGEST_ALGORITHM = "sha256"

# How many of a failed build's last output lines its error carries.
_FAILED_BUILD_LINES = 20

# The colour codes the engine wraps a step's stderr in.
_COLOUR_CODE = re.compile(r"\x1b\[[0-9;]*m")

# The engine's build output opens each instruction with this.
_STEP_PREFIX = "Step "


def environment_tag(cache_key: str) -> str:
    """The one name of the image built for ``cache_key``: the key's digest, which is a valid tag."""
    algorithm, _, digest = cache_key.partition(":")
    if algorithm != _DIGEST_ALGORITHM or not digest:
        raise SandboxError(f"a prepared environment's key is a {_DIGEST_ALGORITHM} digest, not {cache_key!r}")
    return f"{ENVIRONMENT_REPOSITORY}:{digest}"


def environment_mount(definition: PreparedEnvironment) -> str | None:
    """Where a session finds ``definition``'s packages; ``None`` where it installs none there."""
    packages = definition.packages
    return ENVIRONMENT_MOUNT if packages.pip or packages.npm else None


def environment_dockerfile(definition: PreparedEnvironment, base_user: str) -> str:
    """The Dockerfile building ``definition`` on its base image, whose user is ``base_user`` (``""`` for root)."""
    lines = [f"FROM {definition.base_image}", "USER root"]
    apt = definition.packages.apt
    if apt:
        # A slim base image ships with no package lists.
        lines.append(_run(MaterialisationCommand(("apt-get", "update"))))
        install = ("apt-get", "install", "-y", "--no-install-recommends", *apt)
        lines.append(_run(MaterialisationCommand(install, {"DEBIAN_FRONTEND": "noninteractive"})))
    lines += [_run(command) for command in materialisation_commands(definition, ENVIRONMENT_MOUNT)]
    lines.append(f"USER {base_user or 'root'}")
    return "\n".join(lines) + "\n"


def build_context(dockerfile: str) -> bytes:
    """The build context holding ``dockerfile`` alone, as the uncompressed tar the build endpoint reads."""
    data = dockerfile.encode()
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        member = tarfile.TarInfo("Dockerfile")
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    return archive.getvalue()


def build_params(cache_key: str, network: str) -> dict[str, str]:
    """The build endpoint's query: the key's tag, the kit's markers as labels, ``network`` for every ``RUN`` step.

    Every intermediate container is removed, the build's failure included.
    """
    return {
        "t": environment_tag(cache_key),
        "labels": json.dumps(EnvironmentMarkers(cache_key=cache_key).as_text()),
        "networkmode": network,
        "rm": "1",
        "forcerm": "1",
    }


async def read_build_output(lines: AsyncIterable[bytes], cache_key: str, renew: ClaimRenewal) -> None:
    """Read the build's output ``lines`` to their end, calling ``renew`` at each step; a build error raises.

    The error carries the build's last output lines.
    """
    tail: deque[str] = deque(maxlen=_FAILED_BUILD_LINES)
    async for line in lines:
        if not line.strip():
            continue
        message = json.loads(line)
        text = message.get("stream")
        if text:
            if text.startswith(_STEP_PREFIX):
                await renew()
            tail.extend(shown for shown in _COLOUR_CODE.sub("", text).splitlines() if shown.strip())
        if "error" in message:
            raise SandboxError(
                f"the prepared environment {cache_key} could not be built: {message['error']}; "
                "the build's last output lines:\n" + "\n".join(tail)
            )


def _run(command: MaterialisationCommand) -> str:
    # The exec form keeps each argument one, whatever it holds; with no shell, ``env`` sets the step's variables.
    assignments = [f"{name}={value}" for name, value in command.env.items()]
    argv = ["env", *assignments, *command.argv] if assignments else list(command.argv)
    return f"RUN {json.dumps(argv)}"
