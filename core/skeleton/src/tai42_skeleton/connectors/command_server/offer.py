"""Whether this deployment offers a command server, read as the deployment stands now."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import Sandbox, SandboxRefusedError

from tai42_skeleton.access_control.management import list_principals
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.connectors.command_server.settings import command_server_settings

NO_SANDBOX = "The deployment runs no sandbox."
NOT_ISOLATED = (
    "The deployment's sandbox does not keep one person's MCP server from another's files; "
    "a command server is offered only while the deployment has one member."
)
NO_COMMAND_IMAGE = "The deployment runs no command servers: CONNECTORS_COMMAND_IMAGE is not set."


async def sandbox_isolates(sandbox: Sandbox) -> bool:
    """Whether ``sandbox`` keeps one session's processes and files from another's."""
    return not (await sandbox.capabilities()).isolation.isdisjoint({"container", "vm"})


async def _has_one_member() -> bool:
    """Whether one person uses the deployment: with access control off itself, else its one enabled human."""
    if not access_control_settings().enable:
        return True
    enabled_people = [row for row in await list_principals() if row["kind"] == "human" and not row["disabled"]]
    return len(enabled_people) == 1


async def command_server_refusal() -> str | None:
    """The line saying why no command server is offered, or ``None`` where one is.

    A provider that isolates needs the command image; one that does not runs the servers on the host,
    reads no image, and serves one member alone.
    """
    sandbox = tai42_app.sandboxes.sandbox
    if sandbox is None:
        return NO_SANDBOX
    if await sandbox_isolates(sandbox):
        return NO_COMMAND_IMAGE if command_server_settings().command_image is None else None
    return None if await _has_one_member() else NOT_ISOLATED


async def refuse_start_where_not_offered() -> None:
    """Refuse a start where the sandbox keeps nobody apart and the deployment offers no command server now."""
    sandbox = tai42_app.sandboxes.sandbox
    if sandbox is not None and await sandbox_isolates(sandbox):
        return
    refusal = await command_server_refusal()
    if refusal is not None:
        raise SandboxRefusedError(refusal)
