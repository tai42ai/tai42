"""The ``tai backend`` command: its options and the hand-off to the backend runtime.

The command is mounted every time the ``tai`` CLI is built, so this module imports only click at its top;
the backend runtime (:mod:`tai42_skeleton.cli.backend_runtime`) is imported by the command body when it runs.
"""

import click


@click.command("backend", context_settings={"ignore_unknown_options": True})
@click.option(
    "--manifest-path",
    help="Path to a YAML manifest file (file mode only; ignored under a non-file config mode).",
    default=None,
    show_default=True,
)
@click.argument("extra_args", nargs=-1)
@click.pass_context
def main(ctx: click.Context, manifest_path: str | None, extra_args: tuple[str, ...]) -> None:
    """Run a tai execution-backend runtime (worker / beat / dashboard).

    \b
    A backend runtime always registers a task backend, so it requires the worker
    bus — set TAI_BUS_REDIS_URL. The backend-runtime and server processes must
    converge on config reloads, so a busless backend is refused at boot (and again
    on any reload that would leave a backend without the bus). A non-file
    TAI_CONFIG_MODE is likewise refused without the bus.

    \b
    It also requires the shared hooks registry — set HOOKS_REDIS_URL (or
    TAI_DEFAULT_REDIS_URL). The events this process raises are matched against
    its own registry, and an in-memory one holds none of the hooks registered
    through the server, so a backend over it is refused at boot and on reload.

    \b
    A runtime whose engine must patch the interpreter before anything else is
    imported (a green worker pool) starts once, reads its configuration, and then
    restarts itself in place with that patch applied first: same process id, same
    arguments, one "restarting with process prelude" log line.
    """  # noqa: D301 - Click keeps the lines after a real backspace, which a raw text would not hold
    from tai42_skeleton.cli.backend_runtime import launch_backend

    launch_backend(manifest_path, list(ctx.args) + list(extra_args))
