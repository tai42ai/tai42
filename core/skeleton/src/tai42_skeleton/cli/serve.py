"""The ``tai serve`` command: its options, the launch defaults, and the hand-off to the serve runtime.

The command is mounted every time the ``tai`` CLI is built, so this module imports only
click at its top; the serve runtime (:mod:`tai42_skeleton.cli.mcp_app`) and the settings
are imported by the command body when it runs.
"""

import logging
import sys

import click

logger = logging.getLogger(__name__)


def _launch_arguments(
    transport: str | None, host: str | None, port: int | None, uds: str | None
) -> tuple[str, str, int, str | None]:
    """Fill each launch argument the command line left unset from the app-args settings.

    Read here (not at option-decoration time, which runs at import): ``main`` has
    already bootstrapped the env, so a local ``.env`` is in effect. Only the values
    leave this call, so the serving command keeps no settings instance alive while
    the server runs and config reloads retire settings generations.
    """
    from tai42_skeleton.settings.cache import app_args_settings

    defaults = app_args_settings()
    return (
        transport if transport is not None else defaults.transport,
        host if host is not None else defaults.host,
        port if port is not None else defaults.port,
        uds if uds is not None else defaults.uds,
    )


@click.command("tai-mcp-server", context_settings={"ignore_unknown_options": True})
@click.option(
    "--manifest-path",
    help="Path to a YAML manifest file.",
    default=None,
)
@click.option(
    "-t",
    "--transport",
    type=click.Choice(["stdio", "http", "sse", "streamable-http"], case_sensitive=False),
    default=None,
    help="Transport mechanism.",
)
@click.option(
    "--host",
    default=None,
    help="Host to bind the server to.",
)
@click.option(
    "--port",
    type=int,
    default=None,
    help="Port number to bind the server to.",
)
@click.option(
    "--uds",
    type=str,
    default=None,
    help="Unix Domain Socket path.",
)
@click.option(
    "-w",
    "--workers",
    type=int,
    default=1,
    help=(
        "Number of worker processes. More than one requires the worker bus (set TAI_BUS_REDIS_URL) "
        "and shared sub-MCP and hooks stores (set SUB_MCP_REDIS_URL and HOOKS_REDIS_URL, or "
        "TAI_DEFAULT_REDIS_URL for all three; each worker checks them at boot, after the stored env "
        "is applied)."
    ),
    show_default=True,
)
@click.option(
    "--stateless-http/--no-stateless-http",
    default=False,
    show_default=True,
    help=(
        "Run an http/streamable-http transport in fastmcp's stateless mode, which lifts the "
        "single-worker restriction for those transports. Refused with 'sse'/'stdio'."
    ),
)
@click.argument("extra_args", nargs=-1, type=click.UNPROCESSED)
def cli(
    manifest_path: str | None,
    transport: str | None,
    host: str | None,
    port: int | None,
    uds: str | None,
    workers: int,
    stateless_http: bool,
    extra_args: tuple[str, ...],
) -> None:
    """Run the tai MCP server (FastMCP + Starlette), serving the Studio SPA too.

    \b
    Worker / transport combinations:
      | transport              | workers=1                | workers>1                          |
      |------------------------|--------------------------|------------------------------------|
      | stdio                  | ok (no --stateless-http) | refused                            |
      | sse                    | ok (no --stateless-http) | refused                            |
      | http / streamable-http | ok (stateful default)    | refused unless --stateless-http    |

    \b
    Worker-bus boot rules (set TAI_BUS_REDIS_URL to enable the bus):
      - with more than one worker, each worker refuses to boot without the bus —
        sibling workers would serve stale config after a reload with no channel to
        converge on;
      - a non-file TAI_CONFIG_MODE is refused without the bus — an external config
        provider serves shared config and one instance cannot see its sibling count;
      - a manifest that registers a task backend is refused without the bus — the
        backend-runtime and server processes must converge on reloads.

    Store boot rules: with more than one worker, each worker refuses to boot while
    the sub-MCP registration store is in-memory (set SUB_MCP_REDIS_URL or
    TAI_DEFAULT_REDIS_URL), because a sub-MCP app registered through one worker would
    not be served by its siblings, and while the hooks registry is in-memory (set
    HOOKS_REDIS_URL or TAI_DEFAULT_REDIS_URL), because a hook registered through one
    worker would not run for the events its siblings accept. The workers check these
    and the workers bus rule after the stored env is applied, so a bus or store URL
    kept only in the config-dir .env or an external provider counts; a config reload
    and a config write that would leave a multi-worker server without the bus or with
    a store in-memory are refused the same way. A manifest that registers a task
    backend is refused over an in-memory hooks registry at any worker count,
    because the backend process matches the events it raises against its own
    registry.

    The worker count reaches these rules only through this CLI: an external process
    manager driving the ASGI factory with its own --workers counts each process as
    one worker for the workers bus and store rules, so set TAI_BUS_REDIS_URL,
    SUB_MCP_REDIS_URL and HOOKS_REDIS_URL in any multi-process deployment.
    """  # noqa: D301 - Click keeps the examples' lines after a real backspace, which a raw text would not hold
    from tai42_kit.utils.runtime.uvicorn_util import parse_and_validate_uvicorn_args

    from tai42_skeleton.authz.refusals import IdentityBindError
    from tai42_skeleton.cli.mcp_app import run_mcp_app
    from tai42_skeleton.exceptions.exceptions import TaiValidationError
    from tai42_skeleton.settings.cache import manifest_path as default_manifest_path

    manifest_path = manifest_path if manifest_path is not None else default_manifest_path()
    if manifest_path is None:
        raise click.BadParameter("A manifest path is required.", param_hint="'--manifest-path'")
    transport, host, port, uds = _launch_arguments(transport, host, port, uds)

    uvicorn_kwargs = parse_and_validate_uvicorn_args(extra_args)

    try:
        run_mcp_app(
            manifest_path=manifest_path,
            transport=transport.lower(),
            host=host,
            port=port,
            workers=workers,
            uds=uds,
            stateless_http=stateless_http,
            uvicorn_kwargs=uvicorn_kwargs,
        )
    except KeyboardInterrupt:
        logger.info("KeyboardInterrupt")
        sys.exit(130)
    except (
        TaiValidationError,
        IdentityBindError,
        FileNotFoundError,
        RuntimeError,
        TimeoutError,
        OSError,
        ImportError,
    ) as e:
        logger.exception("MCP app command failed")
        raise click.ClickException(str(e)) from e


def main() -> None:
    """The process entry point: bootstrap env and logging, then run the ``tai serve`` CLI."""
    from dotenv import find_dotenv
    from tai42_cli.boot_env import load_boot_dotenv
    from tai42_kit.logging import logging_settings, setup_logging

    from tai42_skeleton.config.config_mode import ConfigMode, config_mode

    if config_mode() == ConfigMode.file:
        load_boot_dotenv(find_dotenv())

    # Configure the root logger at process start, right after the env bootstrap, so
    # ``TAI_LOG_LEVEL`` from a local ``.env`` takes effect. Covers the master process,
    # the ``stdio`` path (``run_stdio``), and the debug path (``run_debug``);
    # ``basicConfig``'s default handler writes to stderr, never the stdout protocol
    # stream. In a non-file config mode the ``.env`` load is skipped but this still runs
    # — the settings read the environment directly.
    setup_logging(logging_settings())

    cli()


if __name__ == "__main__":
    main()
