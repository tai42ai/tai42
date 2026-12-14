"""The Docker provider's support for the kit's conformance suite: its reader of a session's engine objects.

:func:`session_objects_reader` gives the suite's ``describe``: the engine's own
account of a session's container and of every exec in flight in it, as an operator of the
engine reads them without entering the session.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from aiodocker.execs import Exec  # pyright: ignore[reportMissingImports]
from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox import MARKER_WORKSPACE
from tai42_kit.sandbox.ledger import SessionRow

from tai42_sandbox_docker.container_config import label_filter
from tai42_sandbox_docker.engine_connection import EngineConnection
from tai42_sandbox_docker.settings import DockerSandboxSettings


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
