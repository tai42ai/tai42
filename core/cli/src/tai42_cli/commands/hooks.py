"""``tai hooks`` — register and inspect webhook hooks and topic verifiers.

Thin wrappers over the authed ``/api/hooks*`` management routes. The public
``/universal_webhook/{topic}`` ingress route is not an ``/api/*`` operator route
and is not exposed here.
"""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.commands._common import (
    PageCursor,
    app_context,
    compact,
    covers,
    emit_records,
    emit_result,
    load_json_object_arg,
    parse_json_object,
    seg,
)
from tai42_cli.commands._sharing import register_sharing_commands

app = typer.Typer(
    name="hooks",
    help="Register and inspect webhook hooks.",
    no_args_is_help=True,
)

_PARAMS_FILE_HELP = (
    "Read the params JSON object from a file, or from stdin when the path is '-', instead of putting a secret on "
    "the command line (a value on argv leaks via ps and shell history). Mutually exclusive with --params."
)


@app.command("list")
@covers(("GET", "/api/hooks"))
def list_hooks(
    ctx: typer.Context,
    topic: Annotated[str | None, typer.Option("--topic", help="Filter to one topic.")] = None,
) -> None:
    """List registered hooks.

    The per-topic verifier bindings and each topic's derived ``trigger_auth`` ride the ``--json`` body.

    Example: ``tai hooks list --topic github``
    """
    ctx_obj = app_context(ctx)
    params = {"topic": topic} if topic else None
    with ctx_obj.client() as client:
        data = client.get("/api/hooks", params=params)
    emit_records(ctx_obj, data, route=("GET", "/api/hooks"))


@app.command("verifiers")
@covers(("GET", "/api/hooks/verifiers"))
def list_verifiers(ctx: typer.Context) -> None:
    """List the registered webhook-verifier names (the bind catalog).

    Example: ``tai hooks verifiers``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/hooks/verifiers")
    emit_records(ctx_obj, data, route=("GET", "/api/hooks/verifiers"))


@app.command("register")
@covers(("POST", "/api/hooks"))
def register_hook(
    ctx: typer.Context,
    params_json: Annotated[
        str | None, typer.Option("--params", help="The hook register body as a JSON object.")
    ] = None,
    params_file: Annotated[str | None, typer.Option("--params-file", help=_PARAMS_FILE_HELP)] = None,
    runs_as: Annotated[
        str | None,
        typer.Option(
            "--runs-as",
            help=(
                "The api key the hook fires as: required with access control on, refused with it off; set "
                "here or as the body's runs_as, not both."
            ),
            metavar="KEY",
        ),
    ] = None,
) -> None:
    r"""Register a hook from a ``HookRegister`` JSON body.

    Exactly one of ``--params`` or ``--params-file`` is required. The body holds the whole hook:
    ``target_kind`` and ``target_name`` name what each fire reaches — a ``tool`` gets a run, a
    ``session`` (by its id) or an ``agent`` (by its name) gets an input — and a session
    or agent target's optional ``input`` is the input each fire delivers where no program builds one.

    With access control on the hook REQUIRES a ``runs_as`` — the api key the hook fires as,
    given by ``--runs-as`` or as the body's ``runs_as`` (not both); with it off a ``runs_as``
    is refused and the hook fires as the deployment. The key must be the hook owner's: your
    own identity when you are an api key, or a key you own; an account is refused. Its policy
    condition must be evaluable without a presented token.

    An existing name is REPLACED, ``runs_as`` included, and ``registered`` is
    ``true`` either way — run ``tai hooks list`` first to see whether the name is taken.

    A hook is a parkable-driving door: an optional ``start_expr`` builds, over the event payload,
    a tool target's kwargs (e.g. ``"start_expr":{"content":".body"}``) or a session or agent target's input;
    on a tool target ``tool_kwargs``, ``cancel_expr``, ``resume_expr`` and ``extras_expr`` act on
    the run's arguments, its parked interactions and its extras.

    Example: ``tai hooks register --params \
    '{"name":"h1","topic":"gh","target_kind":"tool","target_name":"notify"}' \
    --runs-as svc``
    """
    ctx_obj = app_context(ctx)
    body = load_json_object_arg(params_json, params_file, param_hint="--params", file_param_hint="--params-file")
    if body is None:
        raise typer.BadParameter("give one of --params or --params-file", param_hint="--params/--params-file")
    if runs_as is not None:
        if "runs_as" in body:
            raise typer.BadParameter("give runs_as through --runs-as or the body, not both", param_hint="--runs-as")
        body["runs_as"] = runs_as
    with ctx_obj.client() as client:
        data = client.post("/api/hooks", json=body)
    emit_result(ctx_obj, data)


@app.command("delete")
@covers(("DELETE", "/api/hooks/{name}"))
def delete_hook(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Hook name.")]) -> None:
    """Unregister a hook by name.

    Example: ``tai hooks delete h1``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/hooks/{seg(name)}")
    emit_result(ctx_obj, data)


@app.command("trigger-links")
@covers(("GET", "/api/hooks/trigger-links"))
def list_trigger_links(ctx: typer.Context) -> None:
    """List trigger links.

    Each record carries name, topic, runs_as key, door auth, expiry, and hash prefix; never a raw token.

    Example: ``tai hooks trigger-links``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/hooks/trigger-links")
    emit_records(ctx_obj, data, route=("GET", "/api/hooks/trigger-links"))


@app.command("create-trigger-link")
@covers(("POST", "/api/hooks/trigger-links"))
def create_trigger_link(
    ctx: typer.Context,
    topic: Annotated[str, typer.Argument(help="The hook topic the link fires.")],
    runs_as: Annotated[
        str | None,
        typer.Option(
            "--runs-as",
            help=(
                "The api key the link's dispatch runs as, revoking it kills the link: required with access "
                "control on, refused with it off."
            ),
            metavar="KEY",
        ),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option("--name", help="Link name (the revocation handle); a unique name is generated when omitted."),
    ] = None,
    ttl: Annotated[int | None, typer.Option("--ttl", help="Link lifetime in seconds (a timed link).")] = None,
    permanent: Annotated[bool, typer.Option("--permanent", help="Mint a link that never expires.")] = False,
    require_api_key: Annotated[
        bool,
        typer.Option(
            "--require-api-key",
            help=(
                "Also demand an api key the route gate admits at the door, beside the token "
                "(enforced only where access control is enabled)."
            ),
        ),
    ] = False,
    params_json: Annotated[
        str | None,
        typer.Option(
            "--params",
            help=(
                "Per-link tool_kwargs as a JSON object, filling only the arguments a tool-targeted hook leaves "
                "unpinned."
            ),
        ),
    ] = None,
    params_file: Annotated[str | None, typer.Option("--params-file", help=_PARAMS_FILE_HELP)] = None,
) -> None:
    r"""Mint a trigger link — a PUBLIC URL that fires the topic's hooks.

    ``--runs-as`` names the api key the link's DISPATCH runs as — required with access
    control on, refused with it off — so revoking or disabling that key kills the link
    (each hook the link fires runs as its OWN key). The key must be the link owner's: your own
    identity when you are an api key, or a key you own; an account is refused. Its policy
    condition must be evaluable without a presented token.
    Exactly ONE of ``--ttl SECONDS`` or ``--permanent`` is required — expiry is an explicit
    choice. ``--require-api-key`` also demands an authenticated caller, enforced only where
    access control is ENABLED; it does not touch the topic's own
    ``/universal_webhook/{topic}`` route, which stays public by its own route declaration —
    a verifier binding is its only lock. ``--params`` merges BELOW each fired tool-targeted
    hook's static tool_kwargs, so a link never restates a pinned argument; a hook targeting a
    session or an agent takes none of them. The token is
    shown ONCE, in the printed absolute URL; the link is MULTI-use and revocable by name
    (``tai hooks delete-trigger-link NAME``). Regenerate = revoke + create.

    Example: ``tai hooks create-trigger-link events --runs-as svc --ttl 3600 \
    --params '{"p":"hi"}'``
    """
    ctx_obj = app_context(ctx)
    if ttl is None and not permanent:
        raise typer.BadParameter("exactly one of --ttl or --permanent is required", param_hint="--ttl/--permanent")
    if ttl is not None and permanent:
        raise typer.BadParameter("--ttl and --permanent are mutually exclusive", param_hint="--ttl/--permanent")

    body: dict = {
        "topic": topic,
        "runs_as": runs_as,
        "ttl_seconds": None if permanent else ttl,
        "require_api_key": require_api_key,
    }
    if name is not None:
        body["name"] = name
    tool_kwargs = load_json_object_arg(params_json, params_file, param_hint="--params", file_param_hint="--params-file")
    if tool_kwargs is not None:
        body["tool_kwargs"] = tool_kwargs

    with ctx_obj.client() as client:
        data = client.post("/api/hooks/trigger-links", json=body)

    # The server returns a PATH (it does not know its public origin); compose the
    # absolute URL from the configured server base, stripping a trailing slash so the
    # join never doubles it.
    absolute_url = f"{ctx_obj.server_url.rstrip('/')}{data['trigger_path']}"
    emit_result(
        ctx_obj,
        {
            "name": data["name"],
            "topic": data["topic"],
            "url": absolute_url,
            "expires_at": data["expires_at"],
        },
    )


@app.command("delete-trigger-link")
@covers(("DELETE", "/api/hooks/trigger-links/{name}"))
def delete_trigger_link(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Trigger link name.")]) -> None:
    """Revoke a trigger link by name.

    The revocation is immediate and durable: a restored backup cannot re-arm it.

    Example: ``tai hooks delete-trigger-link my-wall-qr``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/hooks/trigger-links/{seg(name)}")
    emit_result(ctx_obj, data)


@app.command("set-verifier")
@covers(("PUT", "/api/hooks/topics/{topic}/verifier"))
def set_topic_verifier(
    ctx: typer.Context,
    topic: Annotated[str, typer.Argument(help="Hook topic.")],
    verifier: Annotated[str, typer.Option("--verifier", help="Registered webhook-verifier name.")],
    config_json: Annotated[str | None, typer.Option("--config", help="Verifier config as a JSON object.")] = None,
) -> None:
    r"""Bind a webhook verifier to a topic so its deliveries are signature-verified.

    ADMIN-ONLY: a ``hooks``-write role is fenced out of this door and reads a bare 403.

    Binding also takes every trigger link on the topic OUT OF SERVICE until it is
    removed — those doors answer a uniform 404 while the binding stands.

    Example: ``tai hooks set-verifier github --verifier github \
    --config '{"secret_env":"GITHUB_WEBHOOK_SECRET"}'``
    """
    ctx_obj = app_context(ctx)
    body: dict = {"verifier": verifier}
    if config_json is not None:
        body["config"] = parse_json_object(config_json, param_hint="--config")
    with ctx_obj.client() as client:
        data = client.put(f"/api/hooks/topics/{seg(topic)}/verifier", json=body)
    emit_result(ctx_obj, data)


@app.command("delete-verifier")
@covers(("DELETE", "/api/hooks/topics/{topic}/verifier"))
def delete_topic_verifier(ctx: typer.Context, topic: Annotated[str, typer.Argument(help="Hook topic.")]) -> None:
    """Remove a topic's verifier binding.

    ADMIN-ONLY: a ``hooks``-write role is fenced out of this door and reads a bare 403.

    Unbinding REOPENS the topic's public ``/universal_webhook/{topic}`` ingress route to
    anyone who knows the topic name, at which point every hook on it fires as its
    ``runs_as`` key for an anonymous caller.

    Example: ``tai hooks delete-verifier github``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/hooks/topics/{seg(topic)}/verifier")
    emit_result(ctx_obj, data)


# -- hook runs ----------------------------------------------------------------
# ``tai hooks runs`` — the kept runs of accepted events. A run that fails before its hook acts
# is retried with backoff; one that is out of attempts, or failed after its hook acted, is held
# as failed until an operator retries or discards it.
runs_app = typer.Typer(name="runs", help="List, retry or discard hook runs.", no_args_is_help=True)
app.add_typer(runs_app)


@runs_app.command("list")
@covers(("GET", "/api/hook-runs"))
def list_hook_runs(
    ctx: typer.Context,
    status: Annotated[
        str | None,
        typer.Option("--status", help="'outstanding' (pending and running runs) or 'failed' (the failed ones)."),
    ] = None,
    page_size: Annotated[int | None, typer.Option("--page-size", help="Runs per page.")] = None,
    cursor: PageCursor = None,
) -> None:
    """List the kept hook runs, never their payloads; ``--json`` adds the outstanding and failed totals.

    The ``acted`` column says whether the hook had acted when the run failed: ``start`` (a
    retry replays the tool's start), ``""`` or ``cancel`` (a retry runs the hook again), or
    ``resume`` or ``take`` (it can only be discarded).

    Example: ``tai hooks runs list --status failed``
    """
    ctx_obj = app_context(ctx)
    params = compact({"status": status, "page_size": page_size, "cursor": cursor})
    with ctx_obj.client() as client:
        data = client.get("/api/hook-runs", params=params or None)
    emit_records(ctx_obj, data, route=("GET", "/api/hook-runs"))


@runs_app.command("retry")
@covers(("POST", "/api/hook-runs/{id}/retry"))
def retry_hook_run(
    ctx: typer.Context, run_id: Annotated[str, typer.Argument(metavar="ID", help="The failed hook run's id.")]
) -> None:
    """Retry a failed hook run with the same id, and so the same idempotency key.

    A run whose hook started its tool replays that start alone; any other runs its hook again.
    A run whose hook committed a resume or a take is refused, and the refusal says why.

    Example: ``tai hooks runs retry RUN_ID``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/hook-runs/{seg(run_id)}/retry")
    emit_result(ctx_obj, data)


@runs_app.command("discard")
@covers(("DELETE", "/api/hook-runs/{id}"))
def discard_hook_run(
    ctx: typer.Context,
    run_id: Annotated[str, typer.Argument(metavar="ID", help="The failed hook run's id.")],
    yes: Annotated[bool, typer.Option("--yes", help="Confirm: its hook never runs again for that event.")] = False,
) -> None:
    """Discard a failed hook run for good.

    Example: ``tai hooks runs discard RUN_ID --yes``
    """
    if not yes:
        raise typer.BadParameter("pass --yes to discard a hook run")
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/hook-runs/{seg(run_id)}")
    emit_result(ctx_obj, data)


register_sharing_commands(
    app, group="hooks", noun_with_article="a hook", path="/api/hooks/{name}", argument_help="Hook name."
)
register_sharing_commands(
    app,
    group="hooks",
    noun_with_article="a trigger link",
    path="/api/hooks/trigger-links/{name}",
    argument_help="Trigger link name.",
    share_name="share-trigger-link",
    unshare_name="unshare-trigger-link",
)
