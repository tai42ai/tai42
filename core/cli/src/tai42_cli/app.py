"""The unified ``tai`` command.

One Typer app exposes the remote command groups — thin clients over a tai42
server's ``/api/*`` routes — plus the CLI-native ``completion`` and ``version``
commands. ``app`` is the compiled click group that the ``tai`` entry
(:mod:`tai42_cli.main`) runs.

Server-side and local commands (``serve``, ``db``, ``doctor``, ``backend`` …)
are contributed by the server package through the ``tai.commands`` entry-point
group: each entry point loads to a ``register(group: click.Group) -> None``
callable that mounts its commands onto the compiled root group. When only this
client is installed those commands are simply absent; the remote surface stands
on its own.

Registration lives here so each remote command module only fills its own Typer
app without editing this file. An extension's ``register`` receives the compiled
click group and may use click's own API on it, plus the two exported helpers:
:func:`inject_json_flag` (give a Typer-backed leaf the trailing ``--json`` form)
and :func:`mount_launcher` (mount a click launcher command under a name). The
seams the command bodies build on are the
:class:`~tai42_cli.context.AppContext` on the Typer context (for a configured
client), :class:`~tai42_cli.client.ApiClient`, and the
:mod:`tai42_cli.render` helpers.
"""

import copy
import functools
import os
from importlib.metadata import entry_points
from typing import Annotated, Any, cast

import click
import httpx
import typer
from dotenv import find_dotenv
from tai42_contract.config.manager import CONFIG_MODE_ENV, CONFIG_MODE_PATTERN, FILE_CONFIG_MODE
from typer.core import TyperGroup
from typer.main import get_command

from tai42_cli import completion, version
from tai42_cli.boot_env import load_boot_dotenv
from tai42_cli.client import ApiError
from tai42_cli.commands import (
    agents,
    auth,
    backup,
    channels,
    checkpoints,
    config,
    connections,
    connectors,
    conversations,
    doors,
    extensions,
    fleet,
    hooks,
    interactions,
    jq_library,
    keys,
    limits,
    manifest,
    marketplace,
    mcp,
    media_formats,
    model,
    notifications,
    obs,
    ownership,
    presets,
    principals,
    publications,
    resources,
    roles,
    runs,
    sandbox,
    schedules,
    scopes,
    session,
    setup,
    state_templates,
    states,
    storage,
    sub_mcp,
    system,
    templates,
    tool_meta,
    tools,
    traces,
    variables,
)
from tai42_cli.context import AppContext
from tai42_cli.render import write_text

# The entry-point group a server package publishes to contribute its local and
# runtime commands (``serve``/``db``/``doctor``/``backend`` …) to this CLI.
_EXTENSION_GROUP = "tai.commands"


class TaiCLIGroup(TyperGroup):
    """Root group that bridges standard-``click`` outcomes into Typer's runner.

    Typer bundles its own vendored copy of click, so Typer's runner only
    recognises its vendored exception types. Contributed launcher commands (and
    the native command modules) raise standard-``click`` exceptions, and remote
    commands raise :class:`ApiError`, or ``httpx.TransportError`` when the server
    cannot be reached. This override translates all of those into Typer's own
    control-flow exceptions so they render cleanly — a usage message, a server
    message with its HTTP status, or the transport's error text, on stderr and a
    non-zero exit — instead of a traceback.
    """

    def invoke(self, ctx: Any) -> Any:
        """Run the command, translating click, API and transport exceptions into Typer's own."""
        try:
            return super().invoke(ctx)
        except ApiError as exc:
            write_text(f"Error (HTTP {exc.status_code}): {exc}", err=True)
            raise typer.Exit(1) from exc
        except httpx.TransportError as exc:
            write_text(f"Error: {exc}", err=True)
            raise typer.Exit(1) from exc
        except click.exceptions.Exit as exc:
            raise typer.Exit(exc.exit_code) from exc
        except click.exceptions.Abort as exc:
            raise typer.Abort() from exc
        except click.ClickException as exc:
            write_text(f"Error: {exc.format_message()}", err=True)
            raise typer.Exit(exc.exit_code) from exc


def _apply_json_flag(ctx: click.Context, _param: click.Parameter, value: bool | None) -> bool | None:
    """Merge a per-subcommand ``--json/--no-json`` into the shared context.

    The root callback owns the flag-first form (``tai --json <cmd>``); this lets the
    same flag ride AFTER the subcommand (``tai <cmd> --json``). ``value`` is ``None``
    unless the flag was actually passed, so the root callback's setting stands when
    the trailing flag is absent.
    """
    if value is not None and isinstance(ctx.obj, AppContext):
        ctx.obj.json_output = value
    return value


def _json_flag_option() -> click.Parameter:
    """A fresh copy of the trailing ``--json/--no-json`` flag, for one command."""
    return copy.copy(_compiled_json_flag_option())


@functools.cache
def _compiled_json_flag_option() -> click.Parameter:
    """The trailing ``--json/--no-json`` flag that merges into the context, compiled once.

    The flag is declared on a one-command probe app and compiled through
    :func:`typer.main.get_command`, so it is the option Typer itself builds: the
    installed Typer's own option class, with the parse handling the Typer context the
    compiled commands run under expects (a raw ``click.Option`` reads a context
    attribute Typer's vendored context does not carry).
    """

    def probe(
        json: Annotated[
            bool | None,
            typer.Option(
                "--json/--no-json",
                callback=_apply_json_flag,
                expose_value=False,
                help="Emit raw JSON instead of human tables.",
            ),
        ] = None,
    ) -> None:  # pragma: no cover - only its compiled parameter is used
        pass

    probe_app = typer.Typer(add_completion=False)
    probe_app.command()(probe)
    (param,) = [p for p in get_command(probe_app).params if p.name == "json"]
    return cast(click.Parameter, param)


def inject_json_flag(command: click.Command) -> None:
    """Give a compiled command the trailing ``--json/--no-json`` form.

    A group recurses into every subcommand so a leaf reached as ``tai <group> <cmd>``
    accepts the flag in its own right (``tai tools list --json``), matching the root
    callback's flag-first form; a single leaf command gets the flag directly. The flag
    is only meaningful once, so groups keep the root form and only leaf commands carry
    the trailing one.

    A group is detected by its ``commands`` mapping rather than by ``isinstance`` —
    Typer's compiled sub-groups are its own vendored ``Group`` type, not a
    :class:`click.Group` subclass. Extensions apply this to their own Typer-backed
    leaves after mounting them.
    """
    subcommands = getattr(command, "commands", None)
    if subcommands is not None:
        for sub in subcommands.values():
            inject_json_flag(cast(click.Command, sub))
    else:
        command.params.append(_json_flag_option())


def mount_launcher(group: click.Group, launcher: click.Command, name: str) -> None:
    """Mount a click launcher command under its ``tai`` subcommand name.

    The command's own ``name`` is the canonical subcommand name now, so it is set
    here (the rich help lists commands by that name, not by the registration key).
    Extensions use this to mount their raw click launcher commands onto the root
    group.
    """
    launcher.name = name
    group.add_command(launcher)


cli_app = typer.Typer(
    name="tai",
    cls=TaiCLIGroup,
    help="Operate a tai42 server from the terminal.",
    no_args_is_help=True,
    add_completion=False,
)


@cli_app.callback()
def main(
    ctx: typer.Context,
    json_output: bool = typer.Option(
        False,
        "--json/--no-json",
        help="Emit raw JSON instead of human tables.",
    ),
    server: str | None = typer.Option(
        None,
        "--server",
        metavar="URL",
        help="Server base URL. Resolved: this flag -> TAI_SERVER_URL -> config.toml -> local default.",
    ),
    api_key_stdin: bool = typer.Option(
        False,
        "--api-key-stdin",
        help=(
            "Read the API key as one line from stdin. Resolved: this flag -> TAI_API_KEY -> "
            "config.toml -> interactive prompt. There is no --api-key VALUE flag (a value leaks "
            "via ps and shell history)."
        ),
    ),
    timeout: float | None = typer.Option(
        None,
        "--timeout",
        metavar="SECONDS",
        help="Read-timeout window in seconds. Resolved: this flag -> TAI_CLI_TIMEOUT_SECONDS -> default.",
    ),
) -> None:
    """Resolve shared CLI options and bootstrap config for every subcommand.

    Args:
        ctx: Typer context carrying the resolved settings to subcommands.
        json_output: Emit raw JSON instead of human-readable tables.
        server: Server base URL override.
        api_key_stdin: Read the API key as one line from stdin.
        timeout: Read-timeout window in seconds.
    """
    # Bootstrap a local ``.env`` once for the whole CLI so every subcommand — the
    # remote client and any contributed launcher alike — sees it. ``TAI_CONFIG_MODE``
    # is read straight from the environment (default ``file``) and validated here, so
    # this client needs no server settings module. It is used verbatim (no
    # normalization) to stay in step with the server's provider-naming convention.
    # Only the built-in ``file`` mode reads a local ``.env``; any external provider
    # injects env directly and a local ``.env`` must not shadow it, so the load is skipped.
    # The ``file`` provider's own stored env is never loaded here (``load_boot_dotenv``).
    config_mode = os.environ.get(CONFIG_MODE_ENV, FILE_CONFIG_MODE)
    if CONFIG_MODE_PATTERN.fullmatch(config_mode) is None:
        raise typer.BadParameter(
            f"Invalid {CONFIG_MODE_ENV}={config_mode!r}: expected {FILE_CONFIG_MODE!r} (built-in) or a "
            f"config-provider mode name matching {CONFIG_MODE_PATTERN.pattern}.",
            param_hint=CONFIG_MODE_ENV,
        )
    if config_mode == FILE_CONFIG_MODE:
        load_boot_dotenv(find_dotenv())
    ctx.obj = AppContext(
        json_output=json_output,
        server_override=server,
        api_key_stdin=api_key_stdin,
        timeout_override=timeout,
    )


# Remote command groups — thin clients over the ``/api/*`` routes.
_REMOTE_GROUPS: list[tuple[typer.Typer, str]] = [
    (tools.app, "tools"),
    (presets.app, "presets"),
    (agents.app, "agents"),
    (model.app, "model"),
    (extensions.app, "extensions"),
    (connections.app, "connections"),
    (connectors.app, "connectors"),
    (conversations.app, "conversations"),
    (hooks.app, "hooks"),
    (channels.app, "channels"),
    (doors.app, "doors"),
    (checkpoints.app, "checkpoints"),
    (notifications.app, "notifications"),
    (storage.app, "storage"),
    (sandbox.app, "sandbox"),
    (publications.app, "publications"),
    (variables.app, "variables"),
    (resources.app, "resources"),
    (fleet.app, "fleet"),
    (manifest.app, "manifest"),
    (mcp.app, "mcp"),
    (media_formats.app, "media-formats"),
    (sub_mcp.app, "sub-mcp"),
    (templates.app, "templates"),
    (config.app, "config"),
    (setup.app, "setup"),
    (keys.app, "keys"),
    (principals.app, "principals"),
    (limits.app, "limits"),
    (ownership.app, "ownership"),
    (scopes.app, "scopes"),
    (roles.app, "roles"),
    (runs.app, "runs"),
    (auth.app, "auth"),
    (backup.app, "backup"),
    (schedules.app, "schedules"),
    (session.app, "session"),
    (states.app, "states"),
    (state_templates.app, "state-templates"),
    (jq_library.app, "jq-library"),
    (obs.app, "obs"),
    (marketplace.app, "marketplace"),
    (traces.app, "traces"),
    (interactions.app, "interactions"),
    (system.app, "system"),
    (tool_meta.app, "tool-meta"),
]
for group_app, group_name in _REMOTE_GROUPS:
    cli_app.add_typer(group_app, name=group_name)

# CLI-native pieces the remote client owns outright.
cli_app.add_typer(completion.app, name="completion")
cli_app.command(name="version")(version.version)


def _discover_extensions(root: click.Group) -> None:
    """Load every ``tai.commands`` entry point and let it register its commands.

    Each entry point loads to a ``register(group: click.Group) -> None`` callable and
    is invoked with the compiled root group. Entry points are processed in sorted
    entry-point-name order so contributed help order is deterministic. A failing load
    or a failing ``register`` propagates — a broken contribution is never swallowed.
    """
    discovered = sorted(entry_points(group=_EXTENSION_GROUP), key=lambda ep: ep.name)
    for ep in discovered:
        register = ep.load()
        register(root)


def _build_app() -> click.Group:
    """Compile the Typer app to a click group and wire in every command form.

    Gives every native leaf the trailing ``--json`` form, then lets installed
    extensions contribute their commands.
    """
    command = cast(click.Group, get_command(cli_app))
    # Inject the trailing ``--json`` form onto the native tree BEFORE extensions run;
    # each extension applies :func:`inject_json_flag` to its own Typer-backed leaves.
    inject_json_flag(command)
    _discover_extensions(command)
    return command


app = _build_app()
