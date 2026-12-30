"""The spec of a person's command sandbox: the sandbox profile's limits, bounded by the person's network reach."""

from __future__ import annotations

from typing import Final

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import Sandbox, SandboxIsolation, SandboxRefusedError, SandboxSessionSpec
from tai42_contract.sandbox.models import SandboxNetwork

from tai42_skeleton.access_control.management import principal_display_name
from tai42_skeleton.connectors.command_server.asking import CommandServer
from tai42_skeleton.connectors.command_server.offer import NO_COMMAND_IMAGE, sandbox_isolates
from tai42_skeleton.connectors.command_server.session_identity import command_session_labels, command_workspace_key
from tai42_skeleton.connectors.command_server.settings import command_server_settings
from tai42_skeleton.operations.limits.effective import effective_limits
from tai42_skeleton.sandbox_profiles.resolve import resolve_sandbox_profile
from tai42_skeleton.sessions.network_tier import network_refusal, opened_network

#: The home of the command image's user, where the session's home disk is mounted.
_HOME: Final = "/home/sandbox"


async def command_session_spec(person: str, server: CommandServer) -> SandboxSessionSpec:
    """The spec ``person``'s session for ``server`` is created or woken with, as the records stand now.

    The profile is read in the reach of the server's owner, the network reach is ``person``'s. A profile
    out of that reach, disabled or gone raises :func:`resolve_sandbox_profile`'s refusal, and a network
    above ``person``'s reach :class:`SandboxRefusedError`.
    """
    sandbox = tai42_app.sandboxes.require_sandbox()
    isolates = await sandbox_isolates(sandbox)
    profile = await resolve_sandbox_profile(server.profile, owner=server.owner)
    return SandboxSessionSpec(
        image=_image(sandbox, isolates=isolates),
        home_path=_HOME,
        workspace_key=command_workspace_key(person, profile.name),
        durability="persistent",
        disk_class=profile.disk_class,
        network=await _network(profile.network, person, server),
        cpu=profile.cpu,
        memory_mb=profile.memory_mb,
        isolation=_isolation(isolates=isolates),
        labels=command_session_labels(person, profile.name),
        ttl_seconds=profile.idle_seconds,
    )


def _image(sandbox: Sandbox, *, isolates: bool) -> str:
    image = command_server_settings().command_image
    if image is not None:
        return image
    if isolates:
        raise SandboxRefusedError(NO_COMMAND_IMAGE)
    # A spec names an image; a provider that runs its sessions on the host reads none.
    return type(sandbox).__name__


def _isolation(*, isolates: bool) -> SandboxIsolation:
    if not isolates:
        return "none"
    return "vm" if tai42_app.sandboxes.sandbox_policy().isolation == "vm" else "container"


async def _network(asked: SandboxNetwork | None, person: str, server: CommandServer) -> SandboxNetwork:
    reach = (await effective_limits(person)).values.network_reach
    if asked is None:
        return opened_network(None, reach)
    refusal = network_refusal(
        asked, reach, asker=f"connector {server.display_name}", person=f"{await principal_display_name(person)}'s"
    )
    if refusal is not None:
        raise SandboxRefusedError(refusal)
    return asked
