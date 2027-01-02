"""The stacks a command connector's server runs on, its image, a case's acts on its connector and the live engine
as a case reads it."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.sandbox import MARKER_WORKSPACE
from tai42_skeleton.connectors.command_server.session_identity import command_workspace_key

from tai42_e2e.booting import boot_stack, connector_keys
from tai42_e2e.child_env import child_path, host_program_dirs
from tai42_e2e.connections import NO_CREDENTIAL
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import CHANNEL_CONNECTOR, KEYED_CONNECTOR, build_discovered_connectors_stack
from tai42_e2e.manifests.connectors import FIXTURE_IDP_BASE_PLACEHOLDER
from tai42_e2e.principals import remove_principal
from tai42_e2e.sandbox_engine import engine_provider_env, sandbox_profile
from tai42_e2e.seeding import ROOT_KEY_ID, ROOT_OWNER_ID, SeededKey
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing
from tai42_e2e.tool_calls import call_as, refusal_text, result_text, wait_served
from tai42_e2e.topology import Infra, StackConfig, StackResources
from tai42_e2e.variants import Variants
from tai42_e2e_waiting import wait_for_async

from ._support import build_sandbox, label_filter

#: The published command image, by a reference that names its newest release.
IMAGE_REF_VARIABLE = "TAI_E2E_COMMAND_IMAGE_REF"

#: The program of :mod:`._command_server`, as one argument of ``python3 -c``: an argument is one line.
COMMAND_SERVER = f"exec({Path(__file__).with_name('_command_server.py').read_text(encoding='utf-8')!r})"

# How long a connect or a write waits for a server's tools: the first start of a sandbox, and a launcher's fetch.
_START_BUDGET_SECONDS = 60

# The bound of each command that puts a server's files in place. A sandbox's idle time starts at the latest moment a
# command may run to, so this bound and the idle time together lie inside the wait for its sleep.
_PLACING_BOUND_SECONDS = 30

#: An idle time longer than the calls of one case are apart, short enough for the case to wait it out.
SHORT_IDLE_SECONDS = 15

#: Why a deployment whose provider keeps nobody apart offers no command server.
NOT_ISOLATED = (
    "The deployment's sandbox does not keep one person's MCP server from another's files; "
    "a command server is offered only while the deployment has one member."
)

#: Why a deployment naming no command image offers none.
NO_COMMAND_IMAGE = "The deployment runs no command servers: CONNECTORS_COMMAND_IMAGE is not set."

#: A change of owner of the ``(kind, name)`` things of the former owner, the new owner its answer.
Move = Callable[[TaiStack, SeededKey, list[tuple[str, str]], SeededKey], Awaitable[SeededKey]]

# Bounds a sandbox's idle end, which is seconds once its idle time is over.
_SLEEP_DEADLINE = 90.0

_ROUTERS = [
    f"tai42_skeleton.routers.{name}" for name in ("backup", "limits", "ownership", "sandbox_profiles", "variables")
]


def stack_resources() -> dict[str, str]:
    """What a stack of this set is allocated with: its connector keys, and an address no case dials."""
    return {"oauth_mcp_base_url": FIXTURE_IDP_BASE_PLACEHOLDER, **connector_keys()}


def _command_stack(
    res: StackResources, variants: Variants, *, name: str, module: str, env: dict[str, str]
) -> StackConfig:
    """Two replicas with people signed in, on the sandbox provider ``module``; no connector here needs a sign-in."""
    base = build_discovered_connectors_stack(res, variants)
    manifest = {
        **base.manifest,
        "connectors": [
            row for row in base.manifest["connectors"] if row["item"] in (KEYED_CONNECTOR, CHANNEL_CONNECTOR)
        ],
        "routers_modules": [*base.manifest["routers_modules"], *_ROUTERS],
        "sandbox_module": module,
    }
    env = {
        **base.env,
        "TAI_MCP_SANDBOX_EGRESS": "egress",
        "TAI_MCP_MCP_PROBE_TIMEOUT": str(_START_BUDGET_SECONDS),
        **env,
    }
    return replace(base, name=name, manifest=manifest, env=env)


def _docker_command_stack(res: StackResources, variants: Variants, *, name: str, env: dict[str, str]) -> StackConfig:
    env = {**engine_provider_env(sandbox_profile()), **env}
    return _command_stack(res, variants, name=name, module="tai42_sandbox_docker.provider", env=env)


def docker_command_stack(image: str, settings: Mapping[str, str]) -> Callable[[StackResources, Variants], StackConfig]:
    """The builder of the stack on the docker provider, its command servers in ``image``, ``settings`` set on it."""

    def build(res: StackResources, variants: Variants) -> StackConfig:
        env = {
            "CONNECTORS_COMMAND_IMAGE": image,
            "SANDBOX_DOCKER_REAP_INTERVAL_SECONDS": "1",
            "TAI_SANDBOX_FILE_TRANSFER_TIMEOUT_SECONDS": str(_PLACING_BOUND_SECONDS),
            **settings,
        }
        return _docker_command_stack(res, variants, name="command-docker", env=env)

    return build


def imageless_command_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The stack on the docker provider, which names no image for its command servers."""
    return _docker_command_stack(res, variants, name="command-imageless", env={})


def host_command_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The stack on the fixture provider, which runs a session on the host and isolates nobody.

    A code tool is locked and served by the host's ``uv``."""
    module = "tai42_e2e_fixtures.sandbox_provider"
    env = {"PATH": child_path(*host_program_dirs("uv"))}
    return _command_stack(res, variants, name="command-host", module=module, env=env)


@contextlib.asynccontextmanager
async def engine() -> AsyncIterator[Any]:
    """The live engine's client."""
    try:
        yield await build_sandbox()._engine.client()
    finally:
        await release_loop_bound_resources()


async def pull_command_image() -> str:
    """Pull the command image into the engine; the image it is now, by digest."""
    reference = os.environ.get(IMAGE_REF_VARIABLE)
    if not reference:
        raise RuntimeError(f"{IMAGE_REF_VARIABLE} is not set: it names the published command image")
    async with engine() as docker:
        await docker.images.pull(from_image=reference)
        [digest, *_] = (await docker.images.inspect(reference))["RepoDigests"]
    return str(digest)


async def sandbox_of(person: str, profile: str = "default") -> dict[str, Any] | None:
    """The container of ``person``'s command sandbox under ``profile`` as the engine shows it, ``None`` with none."""
    label = f"{MARKER_WORKSPACE}={command_workspace_key(person, profile)}"
    async with engine() as docker:
        containers = await docker.containers.list(all="true", filters=label_filter(label))
        return await containers[0].show() if containers else None


async def remove_command_sandboxes() -> None:
    """Remove every command sandbox the engine holds, with its disks."""
    async with engine() as docker:
        for container in await docker.containers.list(all="true", filters=label_filter(MARKER_WORKSPACE)):
            if container["Labels"][MARKER_WORKSPACE].startswith("connectors-"):
                await container.delete(force=True, v=True)
        listed = await docker.volumes.list(filters=json.loads(label_filter(MARKER_WORKSPACE)))
        for volume in listed["Volumes"] or []:
            if volume["Labels"][MARKER_WORKSPACE].startswith("connectors-"):
                await (await docker.volumes.get(volume["Name"])).delete()


def booted_docker_command_stack(infra: Infra, root: Path, **settings: str) -> Iterator[TaiStack]:
    """The stack on the docker provider with the published command image and the environment ``settings``.

    Every command sandbox is removed after it.
    """
    builder = docker_command_stack(asyncio.run(pull_command_image()), settings)
    try:
        yield from boot_stack(infra, root, builder, resource_kwargs=stack_resources(), seed_auth=True)
    finally:
        asyncio.run(remove_command_sandboxes())


def api_of(stack: TaiStack, key: SeededKey) -> ApiClient:
    """A client of ``stack``'s first replica authenticated as ``key``."""
    return key.api(stack.base_url())


def command_body(name: str, **fields: Any) -> dict[str, Any]:
    """A connector ``name`` whose command runs the set's server, connected with no credential."""
    return {
        "name": name,
        "display_name": f"Server {name}",
        "type": "mcp-command",
        "definition": {"command": "python3", "args": ["-c", COMMAND_SERVER]},
        "credential": NO_CREDENTIAL,
        **fields,
    }


async def make_connector(api: ApiClient, body: dict[str, Any]) -> str:
    """The connector ``body`` makes, ``api``'s caller's; its id."""
    return str((await api.post("/api/connectors", json=body, expect=201))["id"])


async def served(stack: TaiStack, tool: str, token: str, *, port: int | None = None) -> None:
    """Wait until ``token``'s caller is served ``tool`` on the replica at ``port``, the first by default."""
    await wait_served(stack, tool, token=token, ports=(port or stack.port_a,))


async def ask(
    stack: TaiStack, tool: str, token: str, *, replica_port: int | None = None, **arguments: Any
) -> dict[str, Any]:
    """What ``tool`` answers ``token``'s caller on the replica at ``replica_port``, which must not be a refusal."""
    result = await call_as(stack, token, tool, arguments, port=replica_port)
    assert not result.is_error, f"the tool call failed: {result.content}"
    return json.loads(result_text(result))


async def call_refusal(
    stack: TaiStack, tool: str, token: str, *, replica_port: int | None = None, **arguments: Any
) -> str:
    """The text of the refusal ``tool`` answers ``token``'s caller on the replica at ``replica_port``."""
    return refusal_text(await call_as(stack, token, tool, arguments, port=replica_port))


async def asleep(person: str, profile: str) -> None:
    """Wait until ``person``'s sandbox under ``profile`` has no container."""

    async def gone() -> bool:
        return await sandbox_of(person, profile) is None

    await wait_for_async(
        gone, deadline=_SLEEP_DEADLINE, interval=1.0, message=f"the sandbox under {profile} never slept"
    )


async def sandbox_host(person: str, profile: str = "default") -> str:
    """The host name a process in ``person``'s sandbox under ``profile`` reads."""
    container = await sandbox_of(person, profile)
    assert container is not None, f"{person} has no sandbox under {profile}"
    return container["Config"]["Hostname"]


def root_key(stack: TaiStack) -> SeededKey:
    """The administrator ``stack`` is seeded with, by its root key."""
    return SeededKey(owner_id=ROOT_OWNER_ID, key_id=ROOT_KEY_ID, token=str(stack.auth_token))


async def transferred(stack: TaiStack, former: SeededKey, things: list[tuple[str, str]], to: SeededKey) -> SeededKey:
    """An administrator transfers each of ``things`` to ``to``."""
    for kind, name in things:
        await act_on_team_thing(stack.api(), kind, name, "transfer", to=to.owner_id)
    return to


async def kept(stack: TaiStack, former: SeededKey, things: list[tuple[str, str]], to: SeededKey) -> SeededKey:
    """The removal passes what ``former`` owned to the administrator who removes them."""
    await remove_principal(stack.api(), former.owner_id, owned="keep")
    return root_key(stack)
