"""``tai marketplace`` — browse and install marketplace plugins.

Thin wrappers over the ``/api/marketplace/*`` routes: the six reads
(``search``, ``info``, ``categories``, ``kinds``, ``installed``, ``advisories``),
the look-up of an MCP server's address (``discover``) and the four
environment-mutating flows (``install``, ``uninstall``, ``update``,
``upgrade --all``). Each command declares the exact registered route it invokes
via ``@covers`` so the CLI↔route parity gate proves every marketplace route is
reachable from the terminal.

The mutating commands run arbitrary third-party code in the serving environment
by design; typed :class:`ApiError` results (a 409 collision, a 502 registry
failure, a 503 in-progress) surface through the root group's handler, so these
commands add no error handling of their own. ``uninstall --offline`` runs on the
deployment host with no server, through the handler the server package registers
(:func:`register_offline_uninstall`); that handler's refusals reach the same root handler.
"""

from __future__ import annotations

from collections.abc import Iterator
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Annotated, Any, Protocol

import typer
from tai42_contract.plugins import LISTING_SLUG_RE, PluginSpec

from tai42_cli.commands import marketplace_vendor_app
from tai42_cli.commands._common import (
    app_context,
    compact,
    covers,
    echo_stderr,
    emit_records,
    emit_result,
    parse_assignment_arg,
    seg,
)
from tai42_cli.context import AppContext
from tai42_cli.render import one_line, print_json, write_text

app = typer.Typer(
    name="marketplace",
    help="Browse and install marketplace plugins.",
    no_args_is_help=True,
)
app.add_typer(marketplace_vendor_app.app, name="connector")

_DISCOVER_HELP = (
    "Look up an MCP server by its address before installing it: where it signs in and what an install from it "
    "takes.\n\n"
    "Example: ``tai marketplace discover https://mcp.example.com/mcp``"
)


def _split_ref(ref: str) -> tuple[str, str]:
    """Split a ``namespace/name`` ref into its two halves.

    Raises a usage error on anything that is not exactly one non-empty namespace
    and one non-empty name separated by a single ``/``.
    """
    namespace, sep, name = ref.partition("/")
    if not sep or not namespace or not name or "/" in name:
        raise typer.BadParameter("REF must be 'namespace/name'", param_hint="REF")
    return namespace, name


@app.command("search")
@covers(("GET", "/api/marketplace/search"))
def search(
    ctx: typer.Context,
    query: Annotated[str | None, typer.Argument(help="Free-text search query; omit to browse all.")] = None,
    kind: Annotated[str | None, typer.Option("--kind", help="Filter by provides kind (tool, agent-kind, ...).")] = None,
    category: Annotated[str | None, typer.Option("--category", help="Filter by category.")] = None,
    tag: Annotated[list[str] | None, typer.Option("--tag", help="Filter by tag (repeatable).")] = None,
    namespace: Annotated[str | None, typer.Option("--namespace", help="Filter by publisher namespace.")] = None,
    tier: Annotated[str | None, typer.Option("--tier", help="Filter by trust tier.")] = None,
    contract: Annotated[str | None, typer.Option("--contract", help="Filter by compatible contract version.")] = None,
    sort: Annotated[str | None, typer.Option("--sort", help="Sort order (downloads, updated, name).")] = None,
    page: Annotated[int | None, typer.Option("--page", help="Result page (1-based).")] = None,
    page_size: Annotated[int | None, typer.Option("--page-size", help="Results per page.")] = None,
) -> None:
    """Search the marketplace registry, optionally filtered by facets.

    Example: ``tai marketplace search uuid --kind tool``
    """
    ctx_obj = app_context(ctx)
    # Each ``--tag`` becomes its own repeated ``tags`` query param — the client encodes
    # a list value as repeated params, never comma-joined; an empty/absent list drops.
    params: dict[str, Any] = compact(
        {
            "q": query,
            "kind": kind,
            "category": category,
            "tags": tag or None,
            "namespace": namespace,
            "tier": tier,
            "contract": contract,
            "sort": sort,
            "page": page,
            "page_size": page_size,
        }
    )
    with ctx_obj.client() as client:
        data = client.get("/api/marketplace/search", params=params)
    # /api/marketplace/search returns an opaque passthrough body (OpaqueJson), so
    # there is no response model to derive columns from.
    emit_records(
        ctx_obj,
        data,
        ["ref", "display_name", "latest_version", "trust_tier", "downloads"],
        items_key="listings",
    )


@app.command("info")
@covers(("GET", "/api/marketplace/plugins/{ns}/{name}"))
def info(ctx: typer.Context, ref: Annotated[str, typer.Argument(help="Plugin ref 'namespace/name'.")]) -> None:
    """Show one listing's detail and its published versions.

    Example: ``tai marketplace info tai42/toolbox``
    """
    ctx_obj = app_context(ctx)
    namespace, name = _split_ref(ref)
    with ctx_obj.client() as client:
        data = client.get(f"/api/marketplace/plugins/{seg(namespace)}/{seg(name)}")
    emit_result(ctx_obj, data)


@app.command("categories")
@covers(("GET", "/api/marketplace/categories"))
def categories(ctx: typer.Context) -> None:
    """List the marketplace's controlled category vocabulary.

    Example: ``tai marketplace categories``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/marketplace/categories")
    emit_records(ctx_obj, data, route=("GET", "/api/marketplace/categories"))


@app.command("kinds")
@covers(("GET", "/api/marketplace/kinds"))
def kinds(ctx: typer.Context) -> None:
    """List the marketplace's controlled item-kind vocabulary.

    Example: ``tai marketplace kinds``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/marketplace/kinds")
    emit_records(ctx_obj, data, route=("GET", "/api/marketplace/kinds"))


@app.command("installed")
@covers(("GET", "/api/marketplace/installed"))
def installed(ctx: typer.Context) -> None:
    """List installed marketplace plugins with compat verdicts and update availability.

    Example: ``tai marketplace installed``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/marketplace/installed")
    emit_records(ctx_obj, data, route=("GET", "/api/marketplace/installed"))


@app.command("discover", help=_DISCOVER_HELP)
@covers(("POST", "/api/marketplace/discover"))
def discover(ctx: typer.Context, url: Annotated[str, typer.Argument(help="The MCP server's address.")]) -> None:
    """Look up an MCP server by its address before installing it."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post("/api/marketplace/discover", json={"address": url})
    emit_result(ctx_obj, data)


def _mount_overrides(mount: list[str] | None) -> dict[str, str]:
    """Parse repeated ``--mount item=base`` pairs into a ``{item: base}`` map.

    Rejects a duplicated item so a base is never silently last-wins.
    """
    overrides: dict[str, str] = {}
    for pair in mount or []:
        item, base = parse_assignment_arg(pair, param_hint="--mount", form="item=base")
        if item in overrides:
            raise typer.BadParameter(f"item {item!r} was given more than once", param_hint="--mount")
        overrides[item] = base
    return overrides


def _env_map(env: list[str] | None) -> dict[str, str]:
    """Parse repeated ``--env KEY=VALUE`` pairs into a ``{KEY: VALUE}`` map.

    Rejects a duplicated key so a value is never silently last-wins. These are
    the env values the server stores together with the plugin.
    """
    values: dict[str, str] = {}
    for pair in env or []:
        key, value = parse_assignment_arg(pair, param_hint="--env")
        if key in values:
            raise typer.BadParameter(f"key {key!r} was given more than once", param_hint="--env")
        values[key] = value
    return values


def _refuse_missing_env(preview: Any, supplied: set[str]) -> None:
    """Exit non-zero, naming the vars, when required env is still missing.

    The server's ``missing_env`` (required env not already in the store or process
    env) may still hold names the caller did not supply via ``--env``. The CLI is
    not the env authority — it consumes the server's ``missing_env`` and never
    re-derives from ``GET /api/config/env``.
    """
    if not isinstance(preview, dict):
        return
    missing = [name for name in preview.get("missing_env") or [] if name not in supplied]
    if missing:
        echo_stderr(one_line(f"missing required env (supply with --env): {', '.join(missing)}"))
        raise typer.Exit(code=1)


def _preview_lines(preview: dict[str, Any]) -> Iterator[str]:
    """An install preview as human lines: routes, collisions, public routes, delivery, env; every route is visible.

    A value's own line breaks never start a line, so no name reads as a line of the preview.
    """
    delivery = preview.get("delivery")
    if delivery is not None:
        yield one_line(f"delivery: {delivery}")
    required_env = preview.get("required_env") or []
    if required_env:
        yield "required env:"
        for entry in required_env:
            mark = "secret" if entry.get("secret") else "plain"
            yield "  " + one_line(f"{entry.get('name')} [{mark}]")
    missing_env = preview.get("missing_env") or []
    if missing_env:
        yield one_line(f"missing env (supply with --env): {', '.join(missing_env)}")
    for item in preview.get("items", []):
        yield one_line(f"item {item.get('item')} (base {item.get('base')}):")
        for route in item.get("routes", []):
            flag = "public" if route.get("public") else "authed"
            methods = ",".join(route.get("methods", []))
            yield "  " + one_line(f"{methods} {route.get('full_path')} [{flag}]")
    for collision in preview.get("collisions", []):
        methods = ",".join(collision.get("methods", []))
        yield one_line(
            f"collision: {methods} {collision.get('full_path')} clashes with "
            f"{collision.get('conflict_owner')} {collision.get('conflict_path')} — remap the item base"
        )
    if preview.get("requires_public_acceptance"):
        yield "public routes answer WITHOUT authentication; pass --accept-public-routes to install:"
        for row in preview.get("new_public_routes", []):
            methods = ",".join(row.get("methods", []))
            yield "  " + one_line(f"{methods} {row.get('full_path')}")


def _run_dry_run(ctx_obj: AppContext, preview_body: dict[str, Any]) -> None:
    """POST the preview and render it (``print_json`` under ``--json``, else the human table).

    Raises ``typer.Exit(1)`` on any route collision so a scripted dry-run gates on
    it. Shared by ``install`` and ``update``.
    """
    with ctx_obj.client() as client:
        preview = client.post("/api/marketplace/install/preview", json=preview_body)
    if ctx_obj.json_output:
        print_json(preview)
    else:
        for line in _preview_lines(preview):
            write_text(line)
    if isinstance(preview, dict) and preview.get("collisions"):
        raise typer.Exit(code=1)


def _update_body(
    ref: str,
    version: str | None,
    env_values: dict[str, str],
    secret: list[str] | None,
) -> dict[str, Any]:
    """The ``update`` request body.

    Carries the ref, optional target version, and any supplied env values / secret keys.
    """
    body: dict[str, Any] = {"ref": ref}
    if version is not None:
        body["version"] = version
    if env_values:
        body["env"] = env_values
    if secret:
        body["secret_keys"] = list(secret)
    return body


@app.command("install")
@covers(("POST", "/api/marketplace/install"), ("POST", "/api/marketplace/install/preview"))
def install(
    ctx: typer.Context,
    ref_or_address: Annotated[
        str, typer.Argument(help="Plugin ref 'namespace/name', or an MCP server's address (an https URL).")
    ],
    version: Annotated[
        str | None, typer.Option("--version", help="Ref only: pin a specific version; omit for latest.")
    ] = None,
    mount: Annotated[
        list[str] | None,
        typer.Option("--mount", help="Ref only: remap a route-carrying item's mount base as item=base (repeatable)."),
    ] = None,
    accept_public_routes: Annotated[
        bool,
        typer.Option("--accept-public-routes", help="Ref only: acknowledge routes that answer without authentication."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show the resolved routes, delivery, and required env without installing."),
    ] = False,
    env: Annotated[
        list[str] | None,
        typer.Option("--env", help="Ref only: store an env value with the plugin as KEY=VALUE (repeatable)."),
    ] = None,
    secret: Annotated[
        list[str] | None,
        typer.Option(
            "--secret",
            help="Ref only: mark an env KEY secret for display masking (repeatable); only the keys given here are "
            "marked.",
        ),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option("--name", help="Address only: the connector's id (default: the one ``discover`` suggests)."),
    ] = None,
    display_name: Annotated[
        str | None, typer.Option("--display-name", help="Address only: the name people see.")
    ] = None,
    description: Annotated[
        str | None, typer.Option("--description", help="Address only: what the server is for.")
    ] = None,
    icon_url: Annotated[str | None, typer.Option("--icon-url", help="Address only: the address of its icon.")] = None,
    category: Annotated[
        str | None, typer.Option("--category", help="Address only: the category it is listed under.")
    ] = None,
    scope: Annotated[
        list[str] | None,
        typer.Option("--scope", help="Address only: a scope its sign-in requests (repeatable)."),
    ] = None,
) -> None:
    """Install a marketplace plugin by ref, or an MCP server by its address.

    By ref, ``--mount`` remaps a route-carrying item's base prefix; ``--env KEY=VALUE``
    and ``--secret KEY`` store env values together with the plugin: the settings it reads
    or an mcp entry's ``!ENV`` markers (a ``--secret`` one marked secret); and
    ``--accept-public-routes`` is required when the plugin declares routes that
    answer without authentication. Before installing, the server's preview reports which
    required env is still missing; an unresolved var not passed via ``--env`` fails the
    command before any install is posted.

    By address, the server is looked up and installed as an item with a connector;
    ``tai marketplace discover`` shows beforehand what the install takes.

    ``--dry-run`` previews the resolved routes, delivery, and required env (exiting
    non-zero on any collision) without installing.

    Example: ``tai marketplace install tai42/toolbox``

    Example: ``tai marketplace install https://mcp.example.com/mcp --name team_tools``
    """
    ctx_obj = app_context(ctx)
    from_address = "://" in ref_or_address
    env_values = _env_map(env)
    # An option of the other form is sent too: the server refuses it in its own words.
    body = compact(
        {
            "address" if from_address else "ref": ref_or_address,
            "version": version,
            "route_mounts": _mount_overrides(mount) or None,
            "accept_public_routes": accept_public_routes or None,
            "env": env_values or None,
            "secret_keys": secret or None,
            "name": name,
            "display_name": display_name,
            "description": description,
            "icon_url": icon_url,
            "category": category,
            "scopes": scope or None,
        }
    )
    if dry_run:
        _run_dry_run(ctx_obj, body)
        return
    with ctx_obj.client() as client:
        if not from_address:
            # The preview reports the server-computed ``missing_env`` (required minus the
            # store and process env); refuse before posting when a name is still unsupplied.
            preview = client.post("/api/marketplace/install/preview", json=body)
            _refuse_missing_env(preview, set(env_values))
        data = client.post("/api/marketplace/install", json=body)
    emit_result(ctx_obj, data)
    if from_address and not ctx_obj.json_output:
        # An item installed from an address and the connector it ships share one name, the answer's ``ref``.
        write_text(one_line(f"Next: tai connections connect {data['ref']}"))


class OfflineUninstallHandler(Protocol):
    """The host-side ``--offline`` handler the server package registers.

    It uninstalls one plugin on the deployment host with no server and returns the receipt
    payload. The cli stays skeleton-agnostic and reaches it only through
    :func:`register_offline_uninstall`.
    """

    def __call__(self, ref: str) -> dict[str, Any]:
        """Uninstall ``ref`` on the deployment host and return the receipt payload."""
        ...


_offline_uninstall: OfflineUninstallHandler | None = None


def register_offline_uninstall(handler: OfflineUninstallHandler) -> None:
    """Register the host-side ``--offline`` handler; the server package calls this at CLI load."""
    global _offline_uninstall
    _offline_uninstall = handler


@app.command("uninstall")
@covers(("POST", "/api/marketplace/uninstall"))
def uninstall(
    ctx: typer.Context,
    ref: Annotated[
        str,
        typer.Argument(help="Plugin ref 'namespace/name', or the name of an MCP server added by its address."),
    ],
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Run on the deployment host with no server: remove the plugin from the install store, the "
            "plugin environments and the manifest under the fleet lock; a server loads the change on its "
            "next start. A plugin whose skill files are stored is refused: uninstall it through the running "
            "server. Needs the server package (tai42-skeleton) installed with the CLI.",
        ),
    ] = False,
) -> None:
    """Uninstall an installed plugin, or an MCP server added by its address.

    Against the running server by default; with ``--offline``, on the deployment host with no
    server (the way out when the server cannot start because of the plugin).

    Example: ``tai marketplace uninstall tai42/toolbox``
    """
    ctx_obj = app_context(ctx)
    if offline:
        _run_offline_uninstall(ctx_obj, ref)
        return
    with ctx_obj.client() as client:
        data = client.post("/api/marketplace/uninstall", json={"ref": ref})
    emit_result(ctx_obj, data)


def _run_offline_uninstall(ctx_obj: AppContext, ref: str) -> None:
    """Uninstall ``ref`` through the host-side handler and render its receipt.

    The handler is filled by the server package's ``tai.commands`` entry point at CLI load;
    its absence means the deployment's server package is not installed alongside the CLI, which
    is a usage error rather than a crash. No HTTP request is made on this path.
    """
    if _offline_uninstall is None:
        raise typer.BadParameter(
            "--offline runs on the deployment host and needs the server package (tai42-skeleton) installed with the CLI"
        )
    emit_result(ctx_obj, _offline_uninstall(ref))


@app.command("update")
@covers(("POST", "/api/marketplace/update"), ("POST", "/api/marketplace/install/preview"))
def update(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="Plugin ref 'namespace/name'.")],
    version: Annotated[str | None, typer.Option("--version", help="Target version; omit for latest.")] = None,
    env: Annotated[
        list[str] | None,
        typer.Option("--env", help="Store an env value with the plugin as KEY=VALUE (repeatable)."),
    ] = None,
    secret: Annotated[
        list[str] | None,
        typer.Option(
            "--secret",
            help="Mark an env KEY secret for display masking (repeatable); only the keys given here are marked.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show the target's delivery and required env without updating."),
    ] = False,
) -> None:
    """Update an installed plugin to a newer (or named) version.

    ``--env KEY=VALUE`` and ``--secret KEY`` store env with the update, for any plugin
    (what a new version newly requires included); ``--dry-run`` previews the
    target's delivery and required env. A required var still missing and not passed
    via ``--env`` fails the command before any update is posted.

    Example: ``tai marketplace update tai42/toolbox``
    """
    ctx_obj = app_context(ctx)
    env_values = _env_map(env)
    preview_body = compact({"ref": ref, "version": version})
    if dry_run:
        _run_dry_run(ctx_obj, preview_body)
        return
    body = _update_body(ref, version, env_values, secret)
    with ctx_obj.client() as client:
        preview = client.post("/api/marketplace/install/preview", json=preview_body)
        _refuse_missing_env(preview, set(env_values))
        data = client.post("/api/marketplace/update", json=body)
    emit_result(ctx_obj, data)


@app.command("upgrade")
@covers(("POST", "/api/marketplace/upgrade-all"))
def upgrade(
    ctx: typer.Context,
    all_plugins: Annotated[
        bool,
        typer.Option("--all", help="Upgrade every installed plugin to its latest compatible version."),
    ] = False,
) -> None:
    """Upgrade every installed plugin to its latest compatible version.

    ``--all`` is required: the batch is deliberately explicit, and a single
    plugin is upgraded with ``tai marketplace update REF`` instead. The report
    names each plugin's outcome, the one fleet recycle roll the batch ran over
    the workers its reload reported as needing a restart, and the workers
    still awaiting a respawn after it.

    Example: ``tai marketplace upgrade --all``
    """
    if not all_plugins:
        raise typer.BadParameter(
            "pass --all to upgrade every installed plugin (a single plugin is 'tai marketplace update REF')",
            param_hint="--all",
        )
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post("/api/marketplace/upgrade-all", json={})
    emit_result(ctx_obj, data)


@app.command("advisories")
@covers(("GET", "/api/marketplace/advisories"))
def advisories(ctx: typer.Context) -> None:
    """Show the cached advisory snapshot for the installed plugins.

    Example: ``tai marketplace advisories``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/marketplace/advisories")
    # /api/marketplace/advisories items are open JSON objects (dict[str, JsonValue]),
    # so these are documented advisory keys, not model-derivable columns.
    emit_records(
        ctx_obj,
        data,
        ["listing", "severity", "summary", "affected_versions", "withdrawn_at"],
        items_key="advisories",
    )


# -- local scaffolding (no server) -------------------------------------------

# The placeholder token every template file carries where the listing name goes;
# ``init`` substitutes the given NAME for it.
_TEMPLATE_NAME_TOKEN = "__PLUGIN_NAME__"  # noqa: S105 constant identifier, not a secret value
# The package-data subdirectory shipping the plugin skeletons, navigated from the ``tai42_cli``
# package (never a filesystem path — read from the wheel via importlib.resources). Each kind has
# its tree (``<kind>/``, whose ``tai-plugin.yml`` ends at ``provides:``) and its items
# (``<kind>-items/``: the item without a connector, and one per connector way).
_TEMPLATES_DIRNAME = "templates"
_KINDS = ("tool", "mcp-server")
_CONNECTOR_WAYS = ("oauth", "none")
_PLAIN_ITEM = "plain"


def _write_template(source: Traversable, dest: Path, name: str) -> list[Path]:
    """Copy the ``source`` template tree to ``dest``, substituting the name token.

    Every template file is UTF-8 text; the name token is replaced in each. Both the
    target dir and every subdir are created with ``exist_ok=False`` so a pre-existing
    path raises loudly rather than merging into an author's tree.
    """
    written: list[Path] = []

    def recurse(node: Traversable, target: Path) -> None:
        for child in node.iterdir():
            child_target = target / child.name
            if child.is_dir():
                child_target.mkdir(exist_ok=False)
                recurse(child, child_target)
            else:
                text = child.read_text(encoding="utf-8").replace(_TEMPLATE_NAME_TOKEN, name)
                child_target.write_text(text, encoding="utf-8")
                written.append(child_target)

    dest.mkdir(parents=True, exist_ok=False)
    recurse(source, dest)
    return written


@app.command("init")
def init(
    name: Annotated[str, typer.Argument(help="Plugin listing name (the 'name' half of namespace/name).")],
    kind: Annotated[str, typer.Option("--kind", help="Item kind to scaffold: tool or mcp-server.")],
    with_connector: Annotated[
        str | None,
        typer.Option(
            "--with-connector",
            help="Ship a connector on the item, signed in by oauth or connected with a token (none).",
        ),
    ] = None,
    directory: Annotated[
        Path | None,
        typer.Option("--dir", help="Target directory; defaults to ./NAME."),
    ] = None,
) -> None:
    """Scaffold a plugin directory (yml, docs, licence, changelog) with one item of ``--kind``.

    ``--kind tool`` is a module item: the tree names a package and ships the module that
    registers the tool. ``--kind mcp-server`` is descriptor-only: nothing is installed but the
    manifest entries. ``--with-connector oauth`` or ``none`` puts a connector block on the item
    (an OAuth sign-in, or a form way of one secret token); an ``mcp-server`` item with a connector
    serves the connector's sub-services. The written tree parses as a plugin spec and its docs
    validate as-is; edit the placeholders (``acme``, ``example.invalid``, the icon) before publishing.

    Example: ``tai marketplace init acme-tools --kind tool --with-connector oauth``
    """
    if kind not in _KINDS:
        raise typer.BadParameter(f"--kind must be one of: {', '.join(_KINDS)}", param_hint="--kind")
    if with_connector is not None and with_connector not in _CONNECTOR_WAYS:
        raise typer.BadParameter(
            f"--with-connector must be one of: {', '.join(_CONNECTOR_WAYS)}", param_hint="--with-connector"
        )
    if not LISTING_SLUG_RE.fullmatch(name):
        raise typer.BadParameter(f"NAME must match {LISTING_SLUG_RE.pattern}", param_hint="NAME")
    dest = (directory if directory is not None else Path(name)).resolve()
    if dest.exists():
        raise typer.BadParameter(f"target {dest} already exists", param_hint="--dir")
    templates = resources.files("tai42_cli") / _TEMPLATES_DIRNAME
    written = _write_template(templates / kind, dest, name)
    item = (templates / f"{kind}-items" / f"{with_connector or _PLAIN_ITEM}.yml").read_text(encoding="utf-8")
    spec_file = dest / "tai-plugin.yml"
    spec_file.write_text(spec_file.read_text(encoding="utf-8") + item, encoding="utf-8")
    shipped = f" with a {with_connector} connector" if with_connector else ""
    echo_stderr(f"scaffolded {kind} plugin{shipped} at {dest} ({len(written)} files)")
    write_text(str(dest))


@app.command("schema")
def schema() -> None:
    """Print the JSON Schema of a ``tai-plugin.yml`` (the ``PluginSpec`` model).

    The canonical shape the marketplace validates against, including the ``provides``
    index; feed it to an editor or a validator.

    Example: ``tai marketplace schema``
    """
    print_json(PluginSpec.model_json_schema())
