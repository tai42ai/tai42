"""``tai config`` — read and update server configuration.

``env`` and ``mode`` and ``settings-schema`` are thin wrappers over the
``/api/config/*`` routes; the settings-profiles subcommands wrap
``/api/config/profiles*``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from tai42_contract.settings_profiles import RESERVED_PROFILE_PREFIX

from tai42_cli.commands._common import (
    app_context,
    covers,
    emit_records,
    emit_result,
    merge_assignments,
    parse_assignment_arg,
    parse_env_lines,
    read_stdin_text,
    read_text_file,
    seg,
)
from tai42_cli.commands._reload_roll_help import RELOAD_ROLL_HELP

app = typer.Typer(
    name="config",
    help="Read and update server configuration.",
    no_args_is_help=True,
)

env_app = typer.Typer(name="env", help="Read and update the stored env.", no_args_is_help=True)
app.add_typer(env_app, name="env")

profile_app = typer.Typer(name="profile", help="Manage versioned settings profiles.", no_args_is_help=True)
app.add_typer(profile_app, name="profile")


@env_app.command("get")
@covers(("GET", "/api/config/env"))
def get_env(ctx: typer.Context) -> None:
    """Read the stored env config, the operator's secret-key marks and the stored keys the deployment sets.

    A stored key the deployment sets (``deployment_keys``) keeps the deployment's value; a write
    may remove it, never set it to a new value.

    Example: ``tai config env get``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/config/env")
    emit_result(ctx_obj, data)


@env_app.command("set")
@covers(("POST", "/api/config/env"))
def set_env(
    ctx: typer.Context,
    assignment: Annotated[
        list[str] | None,
        typer.Argument(help="KEY=VALUE pairs to merge into the stored env (composable with --env-file/--stdin)."),
    ] = None,
    env_file: Annotated[
        Path | None,
        typer.Option(
            "--env-file",
            dir_okay=False,
            readable=True,
            help=(
                "Read KEY=VALUE lines from a file (one per line, split on the first '=', no quote processing; "
                "blank and '#' lines skipped) instead of putting a secret on the command line (a value on argv "
                "leaks via ps and shell history)."
            ),
        ),
    ] = None,
    stdin: Annotated[
        bool,
        typer.Option(
            "--stdin",
            help=(
                "Read the same KEY=VALUE line format from stdin until EOF, keeping a secret off the command line "
                "(a value on argv leaks via ps and shell history)."
            ),
        ),
    ] = False,
) -> None:
    """Merge KEY=VALUE pairs into the stored env and reload the fleet.

    A hot-class key is re-read in place. A recycle-class key rolls a worker
    recycle across the fleet (the response carries the recycle rows; when the
    roll converged and the worker that took the write needs its own restart, it
    recycles itself after replying, and its supervisor starts it again). A key
    that locates the worker bus (a bus URL or the bus namespace), a deployment /
    boot-identity (X-band) key and a key the deployment sets are refused under any spelling of their names, naming the
    key: a bus key or a key the deployment sets changes in the deployment's
    environment. A write whose resulting stored env would set one name under two
    spellings is refused, naming both: to rename a spelling, remove the old one in
    the same write.
    A value its settings group refuses is refused, naming the key, or the group
    where it refuses its settings as a whole.

    Values may come from command-line KEY=VALUE arguments, ``--env-file``, and
    ``--stdin`` combined; at least one assignment is required. The same key from
    more than one source (or twice in one source) is an error — no silent
    precedence. Argv exposes a value via ``ps``/shell history, so a secret should
    ride ``--env-file`` or ``--stdin``.

    Example: ``tai config env set LOG_LEVEL=debug --env-file secrets.env``
    """
    ctx_obj = app_context(ctx)
    overrides: dict[str, str] = {}
    merge_assignments(
        overrides,
        (parse_assignment_arg(token, param_hint="KEY=VALUE") for token in assignment or []),
        source="command-line arguments",
    )
    if env_file is not None:
        env_file_pairs = parse_env_lines(read_text_file(env_file, param_hint="--env-file"), source=str(env_file))
        if not env_file_pairs:
            raise typer.BadParameter("no KEY=VALUE assignments were read from the file.", param_hint="--env-file")
        merge_assignments(overrides, env_file_pairs, source="--env-file")
    if stdin:
        stdin_pairs = parse_env_lines(read_stdin_text(param_hint="--stdin"), source="--stdin")
        if not stdin_pairs:
            raise typer.BadParameter("no KEY=VALUE assignments were read from stdin.", param_hint="--stdin")
        merge_assignments(overrides, stdin_pairs, source="--stdin")
    if not overrides:
        raise typer.BadParameter("provide at least one KEY=VALUE assignment (argument, --env-file, or --stdin).")
    with ctx_obj.client() as client:
        data = client.post("/api/config/env", json={"env": overrides})
    emit_result(ctx_obj, data)


_RELOAD_HELP = f"""\
Soft-restart this process from its manifest, fanning out to every worker.

Refreshes env, resets settings caches, and re-initializes from the manifest
in-process (no pod restart), then propagates to the fleet; ``--target`` restricts
the fan-out to named workers, and only they are judged for a restart.

{RELOAD_ROLL_HELP}

Example: ``tai config reload``"""


@app.command("reload", help=_RELOAD_HELP)
@covers(("POST", "/api/config/reload"))
def reload_config(
    ctx: typer.Context,
    target: Annotated[
        list[str] | None,
        typer.Option("--target", help="A worker slot name to restrict the reload to (e.g. serve-1; repeatable)."),
    ] = None,
) -> None:
    """Post the fleet reload and emit its report; the command's help is ``_RELOAD_HELP``."""
    ctx_obj = app_context(ctx)
    targets = list(target) if target else None
    with ctx_obj.client() as client:
        data = client.post("/api/config/reload", json={"targets": targets})
    emit_result(ctx_obj, data)


@app.command("mode")
@covers(("GET", "/api/config/mode"))
def config_mode(ctx: typer.Context) -> None:
    """Read the active config backend mode (``file`` or an external provider's mode).

    Example: ``tai config mode``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/config/mode")
    emit_result(ctx_obj, data)


@app.command("settings-schema")
@covers(("GET", "/api/config/settings-schema"))
def settings_schema(ctx: typer.Context) -> None:
    """List the registered settings groups with their resolved field values.

    Example: ``tai config settings-schema --json``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/config/settings-schema")
    emit_records(ctx_obj, data, route=("GET", "/api/config/settings-schema"))


# -- settings profiles --------------------------------------------------------
#
# Thin wrappers over ``/api/config/profiles*``. A profile read (``show``) and a
# version read surface REAL env values, mirroring ``env get`` / ``settings-schema``:
# this authed CLI round-trips values through the editor; masking is a display-side
# concern the server never applies on the wire.


@profile_app.command("list")
@covers(("GET", "/api/config/profiles"))
def list_profiles(ctx: typer.Context) -> None:
    """List the settings profiles (reserved ``@`` snapshots excluded).

    Example: ``tai config profile list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/config/profiles")
    emit_records(ctx_obj, data, route=("GET", "/api/config/profiles"))


@profile_app.command("show")
@covers(("GET", "/api/config/profiles/{name}"))
def show_profile(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Profile name.")]) -> None:
    """Show a profile's active body — ``{description, env, secret_keys}`` with real env values.

    This authed door round-trips values; masking is display-side only.

    Example: ``tai config profile show staging``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/config/profiles/{seg(name)}")
    emit_result(ctx_obj, data)


@profile_app.command("set")
@covers(("PUT", "/api/config/profiles/{name}"))
def set_profile(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Profile name (a leading '@' is reserved).")],
    assignment: Annotated[
        list[str] | None,
        typer.Argument(
            help="KEY=VALUE entries forming the profile's WHOLE env band (composable with --env-file/--stdin)."
        ),
    ] = None,
    description: Annotated[str, typer.Option("--description", help="The profile's human description.")] = "",
    secret_key: Annotated[
        list[str] | None,
        typer.Option("--secret-key", help="An env key to mark secret for display masking (repeatable)."),
    ] = None,
    env_file: Annotated[
        Path | None,
        typer.Option(
            "--env-file",
            dir_okay=False,
            readable=True,
            help=(
                "Read KEY=VALUE lines from a file (one per line, split on the first '=', no quote processing; "
                "blank and '#' lines skipped) instead of putting a secret on the command line (a value on argv "
                "leaks via ps and shell history)."
            ),
        ),
    ] = None,
    stdin: Annotated[
        bool,
        typer.Option(
            "--stdin",
            help=(
                "Read the same KEY=VALUE line format from stdin until EOF, keeping a secret off the command line "
                "(a value on argv leaks via ps and shell history)."
            ),
        ),
    ] = False,
) -> None:
    r"""Create or update a profile (whole-body replace).

    The env band is the given KEY=VALUE entries; ``--secret-key`` marks which keys are secret. A reserved
    ``@``-prefixed name is rejected up front.

    The band may come from command-line KEY=VALUE arguments, ``--env-file``, and
    ``--stdin`` combined; with no source at all the band is empty (a whole-body
    replace clears the stored env), but a given ``--env-file`` or ``--stdin`` that
    yields no assignment is an error. The same key from more than one source (or
    twice in one source) is an error — no silent precedence. Argv exposes a value
    via ``ps``/shell history, so a secret should ride ``--env-file`` or ``--stdin``.

    Example: ``tai config profile set staging LOG_LEVEL=debug \
    --env-file secrets.env --secret-key API_KEY``
    """
    ctx_obj = app_context(ctx)
    if name.startswith(RESERVED_PROFILE_PREFIX):
        raise typer.BadParameter(
            f"a profile name starting with {RESERVED_PROFILE_PREFIX!r} is reserved", param_hint="NAME"
        )
    env: dict[str, str] = {}
    merge_assignments(
        env,
        (parse_assignment_arg(token, param_hint="KEY=VALUE") for token in assignment or []),
        source="command-line arguments",
    )
    if env_file is not None:
        env_file_pairs = parse_env_lines(read_text_file(env_file, param_hint="--env-file"), source=str(env_file))
        if not env_file_pairs:
            raise typer.BadParameter("no KEY=VALUE assignments were read from the file.", param_hint="--env-file")
        merge_assignments(env, env_file_pairs, source="--env-file")
    if stdin:
        stdin_pairs = parse_env_lines(read_stdin_text(param_hint="--stdin"), source="--stdin")
        if not stdin_pairs:
            raise typer.BadParameter("no KEY=VALUE assignments were read from stdin.", param_hint="--stdin")
        merge_assignments(env, stdin_pairs, source="--stdin")
    body = {"description": description, "env": env, "secret_keys": list(secret_key or [])}
    with ctx_obj.client() as client:
        data = client.put(f"/api/config/profiles/{seg(name)}", json=body)
    emit_result(ctx_obj, data)


@profile_app.command("delete")
@covers(("DELETE", "/api/config/profiles/{name}"))
def delete_profile(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Profile name.")]) -> None:
    """Soft-delete a profile, keeping its version history for audit.

    Example: ``tai config profile delete staging``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/config/profiles/{seg(name)}")
    emit_result(ctx_obj, data)


@profile_app.command("diff")
@covers(("POST", "/api/config/profiles/{name}/diff"))
def diff_profile(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Profile name.")]) -> None:
    """Preview a profile against the CURRENT stored env — ``{added, removed, changed, recycle_keys}``.

    ``recycle_keys`` are the changed keys that restart a worker. Values are real; this is a preview, not the
    apply report, and it lists no refusal: the apply checks the profile again before it changes anything.

    Example: ``tai config profile diff staging``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/config/profiles/{seg(name)}/diff")
    emit_result(ctx_obj, data)


@profile_app.command("apply")
@covers(("POST", "/api/config/profiles/{name}/apply"))
def apply_profile(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Profile name.")]) -> None:
    """Apply a profile — replace the stored env with its band, reload, and recycle the fleet.

    Prints the ``{hot, recycle, refused, fanout}`` report plus the per-kind ``fresh`` list (names + worker
    identities only, never env values). DESTRUCTIVE: it replaces the whole stored env band.

    Example: ``tai config profile apply staging``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/config/profiles/{seg(name)}/apply")
    emit_result(ctx_obj, data)


@profile_app.command("versions")
@covers(
    ("GET", "/api/config/profiles/{name}/versions"),
    ("GET", "/api/config/profiles/{name}/versions/{version}"),
)
def profile_versions(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Profile name.")],
    version: Annotated[
        int | None, typer.Option("--version", help="Show this one version's full body instead of the history list.")
    ] = None,
) -> None:
    """List a profile's version history, or — with ``--version`` — show one version's full body.

    Full bodies carry real env values; this door is secret-fenced.

    Example: ``tai config profile versions staging`` / ``... versions staging --version 3``
    """
    ctx_obj = app_context(ctx)
    if version is None:
        with ctx_obj.client() as client:
            data = client.get(f"/api/config/profiles/{seg(name)}/versions")
        emit_records(ctx_obj, data, route=("GET", "/api/config/profiles/{name}/versions"))
        return
    with ctx_obj.client() as client:
        data = client.get(f"/api/config/profiles/{seg(name)}/versions/{seg(version)}")
    emit_result(ctx_obj, data)


@profile_app.command("rollback")
@covers(("POST", "/api/config/profiles/{name}/rollback"))
def rollback_profile(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Profile name.")],
    version: Annotated[int, typer.Argument(help="Target version to make active.")],
) -> None:
    """Re-point a profile's active version to ``version`` (a store re-point).

    The live process is realigned by a later apply, not by this.

    Example: ``tai config profile rollback staging 2``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/config/profiles/{seg(name)}/rollback", json={"version": version})
    emit_result(ctx_obj, data)
