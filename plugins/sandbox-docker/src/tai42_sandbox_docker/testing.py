"""The Docker provider's support for the kit's conformance suite: its reader of a session's engine objects.

:func:`session_objects_reader` gives the suite's ``describe``: the engine's own
account of a session's container and of every exec in flight in it, as an operator of the
engine reads them without entering the session. :func:`release_engine` ends what a provider
holds of its engine on the running loop. :data:`CONFORMANCE_ENVIRONMENT_TEMPLATE` is the
environment the suite builds on the engine.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from aiodocker.execs import Exec  # pyright: ignore[reportMissingImports]
from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentPackages, SandboxError
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.sandbox import MARKER_WORKSPACE, EnvironmentTemplate
from tai42_kit.sandbox.ledger import SessionRow

from tai42_sandbox_docker.container_config import label_filter
from tai42_sandbox_docker.engine_connection import EngineConnection
from tai42_sandbox_docker.settings import DockerSandboxSettings

if TYPE_CHECKING:
    from tai42_sandbox_docker.provider import DockerSandbox

# One package per list the image form installs, each found by its command. The base image carries
# ``npm``; ``python`` and its ``venv`` come from the apt packages, installed before the pip ones.
CONFORMANCE_ENVIRONMENT_TEMPLATE = EnvironmentTemplate(
    definition=PreparedEnvironment(
        base_image="node:22-bookworm-slim",
        packages=PreparedEnvironmentPackages(apt=["python3-venv", "python-is-python3"], pip=["wheel"], npm=["semver"]),
        home_path="/root",
    ),
    probes=(("python", "--version"), ("wheel", "version"), ("semver", "1.2.3")),
)


def session_objects_reader(settings: DockerSandboxSettings) -> Callable[[SessionRow], Awaitable[str]]:
    """A reader, on its own client to the engine ``settings`` name, of the container and execs of a row's session.

    The text is the container's inspect followed by the inspect of each exec its ``ExecIDs``
    name; a session no container carries the workspace label of raises :class:`SandboxError`.
    """

    async def describe(row: SessionRow) -> str:
        key = row.workspace_key
        docker = await EngineConnection(lambda: settings).client()
        try:
            containers = await docker.containers.list(all="true", filters=label_filter(f"{MARKER_WORKSPACE}={key}"))
            if not containers:
                raise SandboxError(f"the engine shows no container for workspace {key}")
            texts: list[str] = []
            for container in containers:
                shown = await container.show()
                texts.append(json.dumps(shown, sort_keys=True))
                texts.extend(
                    [
                        json.dumps(await Exec(docker, exec_id).inspect(), sort_keys=True)
                        for exec_id in shown.get("ExecIDs") or []
                    ]
                )
            return "\n".join(texts)
        finally:
            await docker.close()
            await docker.connector.close()

    return describe


async def release_engine(sandbox: DockerSandbox) -> None:
    """End what ``sandbox`` holds of its engine on the running loop: the filter's event stream, then the client.

    The provider has no close of its own; the running loop's kit resources are released, its
    installed filters among them, and the loop's engine client closed.
    """
    await release_loop_bound_resources()
    await sandbox._engine.close_client()
