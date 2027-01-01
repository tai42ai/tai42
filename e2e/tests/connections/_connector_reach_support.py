"""What the suites of a custom connector's reach share: a stack booted for one module, a connector over a server a test
can stop, its maker's connection, and a tool called and listed as one principal on one replica.

The server asks for no credential, yet a person still connects to it: the connection's act lists its tools. Named
``_connector_reach_support`` so its basename never collides with another suite's helper module under prepend import
mode.
"""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tai42_contract.backend import SCHEDULE_BRANCH_SUFFIX, SCHEDULE_EXTENSION

from tai42_e2e.booting import boot_seeded_stack, connector_keys
from tai42_e2e.connections import create_connector, start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.managed_mcp import ManagedHttpMcpServer
from tai42_e2e.manifests import OWNERSHIP_MEMBERS
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.principals import ensure_members_principals
from tai42_e2e.seeding import SeededKey, seed_bootstrap_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import BIND_DEADLINE, call_as, refusal_text, result_text
from tai42_e2e.topology import Infra, StackConfig, StackResources
from tai42_e2e.variants import Variants
from tai42_e2e_waiting import wait_for_async

#: What the server's ``ping`` answers.
PONG = {"ok": "pong"}

#: The extensions of a tool a schedule on a cadence may name.
SCHEDULABLE = [[SCHEDULE_EXTENSION]]

#: The way of a connector whose server asks for no credential.
_WAY = "connect"


def booted_reach_stack(
    infra: Infra,
    root: Path,
    builder: Callable[[StackResources, Variants], StackConfig],
    oauth_idp: OAuthIdp,
    *,
    llm_base_url: str | None = None,
) -> Iterator[TaiStack]:
    """``builder``'s stack, seeded with a root key and holding the principals its neutral accounts provider lists.

    ``llm_base_url`` is the scripted model's; a stack with one keeps its threads on the checkpoint Redis.
    """
    kwargs: dict[str, Any] = {"idp_base_url": oauth_idp.base_url, **connector_keys()}
    if llm_base_url is not None:
        kwargs["llm_base_url"] = llm_base_url
    with boot_seeded_stack(
        infra,
        root,
        builder,
        functools.partial(seed_bootstrap_key, infra),
        resource_kwargs=kwargs,
        allocate_checkpoint_db=llm_base_url is not None,
    ) as (stack, _):
        asyncio.run(ensure_members_principals(stack.api(), OWNERSHIP_MEMBERS))
        yield stack


def replicas(stack: TaiStack) -> tuple[int, int]:
    """The ports of the stack's two workers."""
    return stack.port_a, stack.port_b


def as_key(stack: TaiStack, key: SeededKey, port: int | None = None) -> ApiClient:
    """A client of the replica on ``port``, the first by default, acting as ``key``."""
    return key.api(stack.base_url(port))


@dataclass(frozen=True)
class Connector:
    """A custom connector as its maker made it: its id and the name its tools are served under."""

    id: str
    name: str

    @property
    def path(self) -> str:
        """The connector's own route."""
        return f"/api/connectors/{self.id}"

    def tool(self, own: str) -> str:
        """The served name of the server's tool ``own``."""
        return f"{self.name}__{own}"

    @property
    def ping(self) -> str:
        """The served name of the server's ``ping``."""
        return self.tool("ping")


async def make_connector(api: ApiClient, name: str, url: str, **fields: Any) -> Connector:
    """The connector ``name`` over the server at ``url``, made by ``api``'s caller, no connection of it yet."""
    created = await create_connector(api, name, url, **fields)
    return Connector(id=str(created["id"]), name=name)


async def connect(api: ApiClient, connector: Connector) -> str:
    """``api``'s caller's connection of ``connector``, whose act lists the server's tools; its id."""
    return str((await start_connect(api, connector.id, way=_WAY))["connection_id"])


async def connected_connector(
    stack: TaiStack, maker: SeededKey, name: str, server: ManagedHttpMcpServer, **fields: Any
) -> Connector:
    """The connector ``name`` over ``server``, made and connected by ``maker``, its tools served on both replicas."""
    await server.wait_serving()
    api = as_key(stack, maker)
    connector = await make_connector(api, name, server.url, **fields)
    await connect(api, connector)
    await tools_settled(stack, maker, present={connector.ping})
    return connector


async def schedulable(stack: TaiStack, maker: SeededKey, connector: Connector) -> None:
    """Give ``connector``'s ``ping``, ``maker``'s, the branch a schedule on a cadence fires; served on both replicas."""
    await make_schedulable(as_key(stack, maker), connector.ping)
    await tools_settled(stack, maker, present={schedule_branch(connector.ping)})


async def share(api: ApiClient, path: str, *principals: SeededKey) -> None:
    """Share the thing served at ``path`` with ``principals``, its owner's act."""
    await api.post(f"{path}/share", json={"with": [principal.owner_id for principal in principals]})


async def unshare(api: ApiClient, path: str) -> None:
    """Return the thing served at ``path`` to private, its owner's act."""
    await api.post(f"{path}/unshare")


async def make_preset(api: ApiClient, name: str, base_tool: str, fixed: dict[str, Any], **fields: Any) -> str:
    """The preset ``name`` over ``base_tool`` holding ``fixed``, made by ``api``'s caller; its name."""
    body = {"name": name, "base_tool": base_tool, "description": "a saved call", "fixed_kwargs": fixed, **fields}
    await api.post("/api/presets", json=body)
    return name


def schedule_branch(tool: str) -> str:
    """The served name of the branch a schedule on a cadence fires ``tool`` through."""
    return f"{tool}{SCHEDULE_BRANCH_SUFFIX}"


async def make_schedulable(api: ApiClient, tool: str) -> None:
    """Attach the scheduling extension to ``tool``, ``api``'s caller's."""
    await api.post(f"/api/tools/{tool}/extensions", json={"combos": SCHEDULABLE})


async def listed_tools(stack: TaiStack, key: SeededKey, port: int | None = None) -> set[str]:
    """The names the MCP edge of the replica on ``port`` lists to ``key``."""
    async with stack.mcp(port=port, auth=key.token) as mcp:
        return set(await mcp.tool_names())


async def tools_settled(
    stack: TaiStack, key: SeededKey, *, present: set[str] | None = None, absent: set[str] | None = None
) -> None:
    """Wait until each replica lists every tool of ``present`` to ``key`` and none of ``absent``."""
    wanted, unwanted = present or set(), absent or set()
    for port in replicas(stack):

        async def settled(port: int = port) -> bool:
            names = await listed_tools(stack, key, port)
            return wanted <= names and not unwanted & names

        await wait_for_async(
            settled, deadline=BIND_DEADLINE, message=f"port {port} never listed {wanted} without {unwanted}"
        )


async def answered(
    stack: TaiStack, key: SeededKey, tool: str, arguments: dict[str, Any] | None = None, *, port: int | None = None
) -> Any:
    """The answer of ``tool`` called over MCP as ``key``, which must not be a refusal: its text, decoded where JSON."""
    result = await call_as(stack, key.token, tool, arguments, port=port)
    text = result_text(result)
    assert not result.is_error, text
    try:
        return json.loads(text)
    except ValueError:
        return text


async def refused(
    stack: TaiStack, key: SeededKey, tool: str, arguments: dict[str, Any] | None = None, *, port: int | None = None
) -> str:
    """The text ``tool`` called over MCP as ``key`` is refused with."""
    return refusal_text(await call_as(stack, key.token, tool, arguments, port=port))


def unknown(tool: str) -> str:
    """The call door's one answer to a name the call may not use."""
    return f"unknown tool: {tool}"


def gone(tool: str) -> str:
    """The words of a held tool name nothing stands under."""
    return f"tool {tool} does not exist (deleted)"


__all__ = [
    "PONG",
    "SCHEDULABLE",
    "Connector",
    "answered",
    "as_key",
    "booted_reach_stack",
    "connect",
    "connected_connector",
    "gone",
    "listed_tools",
    "make_connector",
    "make_preset",
    "make_schedulable",
    "refused",
    "replicas",
    "schedulable",
    "schedule_branch",
    "share",
    "tools_settled",
    "unknown",
    "unshare",
]
