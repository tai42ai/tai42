"""The Docker provider's support for the kit's conformance suite: its reader of a session's engine objects.

:func:`session_objects_reader` gives the suite's ``describe_session_objects``: the engine's own
account of a session's container and of every exec in flight in it, as an operator of the
engine reads them without entering the session.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from aiodocker.execs import Exec  # pyright: ignore[reportMissingImports]
from tai42_contract.sandbox import SandboxError, SandboxSession
from tai42_kit.sandbox import MARKER_WORKSPACE

from tai42_sandbox_docker.provider import DockerSandbox
from tai42_sandbox_docker.settings import DockerSandboxSettings


def session_objects_reader(settings: DockerSandboxSettings) -> Callable[[SandboxSession], Awaitable[str]]:
    """A reader, on its own client to the engine ``settings`` name, of a session's container and execs.

    The text is the container's inspect followed by the inspect of each exec its ``ExecIDs``
    name; a session no container carries the workspace label of raises :class:`SandboxError`.
    """

    async def describe(session: SandboxSession) -> str:
        key = (await session.info()).workspace_key
        docker = DockerSandbox(settings=settings)._create_engine()
        try:
            filters = json.dumps({"label": [f"{MARKER_WORKSPACE}={key}"]})
            containers = await docker.containers.list(all="true", filters=filters)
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
