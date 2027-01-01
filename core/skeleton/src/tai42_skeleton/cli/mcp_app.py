"""The serve runtime: build and run the MCP app across the http/sse/stdio transports.

:func:`create_app` is the uvicorn worker factory every served worker imports by its import string;
:func:`run_mcp_app` is what the ``tai serve`` command (:mod:`tai42_skeleton.cli.serve`) runs.
"""

import asyncio
import contextlib
import faulthandler
import logging
import os
import socket
import stat
import sys
import uuid
from typing import TYPE_CHECKING, Any, cast

import click
import uvicorn
from tai42_kit.logging import install_record_redaction, logging_settings, setup_logging
from uvicorn.config import STARTUP_FAILURE

from tai42_skeleton import asgi
from tai42_skeleton.app.boot_rules import SERVE_WORKERS_VAR, require_bus_for_shared_config
from tai42_skeleton.app.build import build_app, register_cli_process_state
from tai42_skeleton.app.serve_exit import arm_serve_exit
from tai42_skeleton.app.serving_core import MCP_DOOR
from tai42_skeleton.authz.execution import deployment_identity_scope
from tai42_skeleton.cli.inherited_descriptors import keep_descriptors_from_children
from tai42_skeleton.cli.worker_supervisor import run_workers
from tai42_skeleton.connectors.meta_log_redactor import register_connector_log_redaction
from tai42_skeleton.settings.cache import app_args_settings

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP
    from tai42_skeleton.manifest import Manifest

logger = logging.getLogger(__name__)

# The streamable-HTTP transports fastmcp can serve statelessly.
_HTTP_TRANSPORTS = frozenset({"http", "streamable-http"})
# Every transport whose MCP sessions are pinned to the worker that created them —
# the streamable-HTTP session manager and the SSE app both keep per-process state,
# so a second worker breaks any session it did not open.
_STATEFUL_TRANSPORTS = frozenset({"http", "streamable-http", "sse"})


def _enable_fault_handler() -> None:
    """Dump every thread's Python traceback to stderr on a fatal signal (SIGSEGV, SIGABRT, SIGBUS, SIGFPE, SIGILL).

    A native crash otherwise kills the process with no Python trace in the serve log. A
    handler already enabled (``PYTHONFAULTHANDLER``, ``-X faulthandler``) is left as it is,
    and a process started with stderr closed (``sys.stderr`` is None) has nowhere to write
    the dump, so it runs without one.
    """
    if sys.stderr is not None and not faulthandler.is_enabled():
        faulthandler.enable(file=sys.stderr, all_threads=True)


def create_app():
    """The uvicorn worker factory: configure the worker process and build the ASGI app from the stamped env."""
    # Configure the root logger in every uvicorn worker process: a multi-worker
    # ``factory=True`` run imports this factory string and never runs ``main()``,
    # so without this the workers (which do all the real logging) stay
    # unconfigured. ``force=True`` inside ``setup_logging`` makes the repeat call in
    # a single-process run harmless. The fault handler is armed per worker process
    # for the same reason.
    setup_logging(logging_settings())
    _enable_fault_handler()
    keep_descriptors_from_children()

    # This worker is a metrics WRITER (its tool calls increment counters), so the
    # multiproc mmap backend must have frozen — verify before serving. The worker
    # inherits ``PROMETHEUS_MULTIPROC_DIR`` from the master (set in ``run_mcp_app``
    # before spawn), so this holds; if it does not, fail loudly rather than record
    # counters no scrape can see.
    from tai42_skeleton.routers.prometheus import assert_multiproc_value_class

    assert_multiproc_value_class()

    # This CLI-configured worker keeps its root logger on the applied env: once the
    # boot env bridge has applied the stored env, and across config reloads; fastmcp's
    # settings are read again once the bridge has applied it. The public factory
    # registers nothing, so an embedded host's root logger and fastmcp settings stay
    # untouched.
    register_cli_process_state()

    # This CLI-owned worker owns its whole logging surface, so the connector-secret
    # redactor covers every record in the process, not just the tai logger family.
    register_connector_log_redaction()
    install_record_redaction(scope="process")

    # ``run_mcp_app`` stamps ``TAI_TRANSPORT``/``TAI_STATELESS_HTTP`` beside the
    # manifest path so the flags travel to this uvicorn factory worker (a factory
    # import string carries no arguments). Read them and delegate to the public
    # factory, which validates the transport at call time and raises on anything
    # outside the accepted literals.
    transport = os.getenv("TAI_TRANSPORT", "http")
    stateless_http = os.getenv("TAI_STATELESS_HTTP") == "1"
    served = asgi.create_app(transport=cast("asgi.Transport", transport), stateless_http=stateless_http)

    # This CLI-owned worker owns its process's signal handling, so it begins its leaving at the
    # first stop signal, ends its event streams only once its in-flight replies are written, and
    # its server's stop phase is bounded by uvicorn's graceful-shutdown cap, declared as the
    # runtime phase of its exit drain. uvicorn runs this factory inside its signal capture; the
    # public factory arms nothing, so an embedded host keeps its own.
    app = build_app()
    arm_serve_exit(app.exit_drain, app.stop_began)
    return served


def _refuse_stdio_profile_apply() -> None:
    """Reload handler wired only by the stdio launcher.

    The stdio transport serves through ``app.run_async`` (no swappable ASGI slot) and joins no
    fleet, so a fresh epoch could never take over serving. A profile apply / config reload here
    would otherwise rebuild registries the live stdio session never serves — a silent partial
    apply — so refuse loudly instead (the epoch rebuild runs reload handlers, so the build is
    discarded and this server keeps serving).
    """
    raise RuntimeError(
        "profile apply / config reload is not supported on the 'stdio' transport: it serves "
        "through a single in-process session with no swappable serving surface and no fleet, so "
        "a rebuilt epoch could never take over. Run an 'http'/'sse' transport to apply profiles."
    )


async def run_stdio():
    """Serve the app over the stdio transport in this process and return the exit code."""
    # The stdio server writes tool counters in this process, so the multiproc mmap
    # backend must have frozen (``run_mcp_app`` set the env before calling this).
    from tai42_skeleton.routers.prometheus import assert_multiproc_value_class

    assert_multiproc_value_class()

    app = build_app()
    # This CLI-configured process keeps its root logger on the applied env: once the
    # boot env bridge has applied the stored env, and across config reloads; fastmcp's
    # settings are read again once the bridge has applied it.
    register_cli_process_state()
    # stdio has no swappable serving surface and no fleet, so a profile apply / reload
    # is refused loudly rather than silently applied to a surface it cannot swap.
    app.lifecycle.on_reload(_refuse_stdio_profile_apply)
    # This CLI-owned process owns its whole logging surface, so the connector-secret
    # redactor covers every record in the process, not just the tai logger family.
    register_connector_log_redaction()
    install_record_redaction(scope="process")
    # Build the worker bus, bridge the persisted env store into ``os.environ`` and
    # resolve the manifest under it in one seam, so a store-only ``!ENV ${VAR}``
    # marker resolves to its real value before ``start()`` probes any mount.
    manifest = await app.lifecycle.read_boot_manifest()
    await serve_stdio(app, manifest)
    return 0


async def serve_stdio(app: "TaiMCP", manifest: "Manifest") -> None:
    """Serve ``app`` started with ``manifest`` over the stdio transport until its client closes the pipes.

    No guard fronts stdio, so no request binds an identity: the serve binds the deployment's own once,
    and every request it handles inherits it — with access control off the one principal there is,
    with it on the identity its live grant builds. A deployment's own that cannot carry authority
    (disabled, or with no policy) raises :class:`~tai42_skeleton.authz.refusals.IdentityBindError` before
    any request is served.
    """
    async with app.app_context(manifest), deployment_identity_scope(MCP_DOOR.name):
        await app.run_async(transport="stdio")


class BoundSockets:
    """The sockets a run serves on, with the path they are bound to where it is a Unix one."""

    def __init__(self, socks: list[socket.socket], uds: str | None) -> None:
        """Hold ``socks``, bound to the path ``uds`` or to the addresses of a host."""
        self.socks = socks
        self._path = uds

    def remove_path(self) -> None:
        """Remove the Unix path, once: a later start may have bound the same path since."""
        path, self._path = self._path, None
        if path:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)

    def close(self) -> None:
        """Remove the Unix path and close the sockets."""
        self.remove_path()
        for sock in self.socks:
            sock.close()


class InProcessServer(uvicorn.Server):
    """A server in the process that bound its sockets, removing their Unix path as it stops.

    uvicorn raises a stop signal again once the server has stopped, which ends the process there.
    """

    def __init__(self, config: uvicorn.Config, bound: BoundSockets) -> None:
        """Serve ``config`` on ``bound``."""
        super().__init__(config)
        self._bound = bound

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Remove the Unix path while its socket still listens, then stop as uvicorn does."""
        self._bound.remove_path()
        await super().shutdown(sockets)


async def run_debug(config_kwargs: dict[str, Any], bound: BoundSockets) -> int:
    """Serve one in-process worker on ``bound`` through the SAME factory + epoch machinery as the multi-worker path.

    :func:`create_app` builds the shim app (boot-epoch install + swap slot), so a debug run gets
    the fresh-FastMCP-per-epoch serving surface and a profile apply swaps a fresh epoch in place
    exactly as a served worker does. Only the process shape differs — one uvicorn ``Server`` here
    versus the supervised worker pool. The transport / stateless-http selection travels to
    ``create_app`` through the env ``run_mcp_app`` stamped before dispatching here. The server
    calls the factory itself, inside its signal capture, as every served worker does.
    """
    config_kwargs["app"] = create_app
    config_kwargs["factory"] = True
    await InProcessServer(uvicorn.Config(**config_kwargs), bound).serve(sockets=bound.socks)
    return 0


def _run_one_process(config_kwargs: dict[str, Any], bound: BoundSockets) -> None:
    """Serve :func:`create_app` in this process on ``bound``, ending as ``uvicorn.run`` ends a single worker.

    A Ctrl-C ends the run normally; a server that never started exits with uvicorn's ``STARTUP_FAILURE``.
    """
    config = uvicorn.Config("tai42_skeleton.cli.mcp_app:create_app", workers=1, factory=True, **config_kwargs)
    server = InProcessServer(config, bound)
    with contextlib.suppress(KeyboardInterrupt):
        server.run(sockets=bound.socks)
    if not server.started:
        sys.exit(STARTUP_FAILURE)


def _prepare_uds_path(uds: str) -> None:
    """Clear a stale UDS socket before binding, or refuse a live/foreign path.

    A missing path binds fresh. An existing socket path is probed with a
    ``connect``: a connectable socket is a live server, so binding is refused and
    the socket is left untouched; a connection-refused socket is stale from an
    unclean shutdown and is unlinked so the fresh bind succeeds. An existing path
    that is NOT a socket is refused and never unlinked — it is not this command's
    file to delete. An unlink failure raises rather than proceeding onto a doomed
    bind.
    """
    try:
        mode = os.stat(uds).st_mode
    except FileNotFoundError:
        return

    if not stat.S_ISSOCK(mode):
        raise click.BadParameter(
            f"path '{uds}' already exists and is not a socket; remove it or choose another path.",
            param_hint="'--uds'",
        )

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        try:
            probe.connect(uds)
        except (ConnectionRefusedError, FileNotFoundError):
            stale = True
        else:
            stale = False

    if not stale:
        raise click.BadParameter(
            f"a server is already running at '{uds}' (its socket answered a connect probe).",
            param_hint="'--uds'",
        )

    try:
        os.unlink(uds)
    except OSError as exc:
        raise click.BadParameter(f"could not remove the stale socket at '{uds}': {exc}", param_hint="'--uds'") from exc
    logger.info("Removed stale Unix Domain Socket before binding: %s", uds)


def _validate_serve_args(
    transport: str,
    host: str,
    port: int,
    workers: int,
    uds: str | None,
    stateless_http: bool,
    defaults: Any,
) -> None:
    """Refuse an unserveable argument set with a :class:`click.BadParameter`, and run the worker-bus boot rules.

    Guards: workers ≥ 1; uds not with stdio; host/port not set with stdio or uds;
    ``--stateless-http`` only on an http transport; more than one worker refused for
    stdio and for a stateful transport without ``--stateless-http``.
    Then the shared-config bus rule (fail loud, naming TAI_BUS_REDIS_URL) runs BEFORE any
    config-manager construction, so a busless shared-config boot refuses on the bus var
    rather than on the provider connection. The workers-need-bus and
    workers-need-shared-stores rules are not checked here: they read the stored env, which
    only the workers apply, so each worker checks them at its boot against the worker count
    :func:`_stamp_serve_env` hands it.
    """
    if workers < 1:
        raise click.BadParameter("Number of workers must be at least 1.", param_hint="'-w'/'--workers'")

    if uds and transport == "stdio":
        raise click.BadParameter("'--uds' cannot be used with '--transport stdio'.")

    if (transport == "stdio" or uds) and (host != defaults.host or port != defaults.port):
        raise click.BadParameter("Host and port should not be set when using 'stdio' transport or '--uds'.")

    # ``--stateless-http`` only means anything for the streamable-HTTP transports:
    # 'sse' pins each session to one worker (it has no stateless mode) and 'stdio'
    # has no HTTP sessions at all, so pairing it with either is a usage error.
    if stateless_http and transport not in _HTTP_TRANSPORTS:
        raise click.BadParameter(
            f"'--stateless-http' requires an http transport (got '{transport}'); "
            "use '--transport http' or drop '--stateless-http'.",
            param_hint="'--stateless-http'",
        )

    # Every HTTP/SSE transport is stateful per process, so a second worker breaks
    # any session it did not create. The http/streamable-http transports lift this
    # only under '--stateless-http'; 'sse' and 'stdio' never do.
    if workers > 1:
        if transport == "stdio":
            raise click.BadParameter(
                "Multiple workers are not supported with 'stdio' transport; run one worker.",
                param_hint="'-w'/'--workers'",
            )
        if transport in _STATEFUL_TRANSPORTS and not stateless_http:
            fix = (
                "run one worker, or pass '--stateless-http' with an http transport"
                if transport in _HTTP_TRANSPORTS
                else "run one worker (the 'sse' transport has no stateless mode)"
            )
            raise click.BadParameter(
                f"Multiple workers are not supported with the stateful '{transport}' transport "
                f"because each MCP session is pinned to the worker that created it. To fix: {fix}.",
                param_hint="'-w'/'--workers'",
            )

    require_bus_for_shared_config()


def _stamp_serve_env(manifest_path: str, transport: str, stateless_http: bool, workers: int) -> None:
    """Publish the flags the uvicorn factory worker reads (a factory import string carries no arguments).

    Stamps the manifest path, the transport, the stateless-http flag (cleared when off so a prior
    run cannot leak in), the number of server processes the run serves on (which the
    workers-need-bus and workers-need-shared-stores boot rules count), and a per-run metrics id inherited by every
    forked worker so the Prometheus multiproc-dir wipe fires once per run.
    """
    os.environ["TAI_MANIFEST_PATH"] = manifest_path
    os.environ["TAI_TRANSPORT"] = transport
    os.environ[SERVE_WORKERS_VAR] = str(workers)
    if stateless_http:
        os.environ["TAI_STATELESS_HTTP"] = "1"
    else:
        os.environ.pop("TAI_STATELESS_HTTP", None)
    os.environ["TAI_METRICS_RUN_ID"] = uuid.uuid4().hex


def _build_serve_config(uds: str | None, host: str, port: int, uvicorn_kwargs: dict[str, Any]) -> dict[str, Any]:
    """The uvicorn ``config_kwargs`` for the served (:func:`_run_one_process`, :func:`run_workers`) and debug paths.

    Carries the transport defaults plus a settings-backed graceful-shutdown timeout (inserted
    BEFORE the extra-arg update so a shipped ``--timeout-graceful-shutdown`` still wins), then the
    uds-vs-tcp binding branch, which refuses a Unix path a running server holds.
    """
    config_kwargs: dict[str, Any] = {
        "ws": "wsproto",
        "loop": "auto",
        "http": "auto",
        "timeout_graceful_shutdown": app_args_settings().timeout_graceful_shutdown,
    }
    config_kwargs.update(uvicorn_kwargs)
    if uds:
        _prepare_uds_path(uds)
        logger.info(f"Binding to Unix Domain Socket: {uds}")
        config_kwargs["uds"] = uds
    else:
        logger.info(f"Binding to TCP: {host}:{port}")
        config_kwargs["host"] = host
        config_kwargs["port"] = port
    return config_kwargs


async def _no_app(scope: Any, receive: Any, send: Any) -> None:
    """The app of the configuration :func:`_refuse_unservable_config` reads, which no request reaches."""


async def _bind_every_address(config: uvicorn.Config) -> list[socket.socket]:
    """A socket on each address ``config.host`` names, bound by the call a server handed no socket makes itself.

    ``Config.bind_socket`` is not that call: it takes one address, a name's IPv4 one, and drops the
    interface of a scoped IPv6 address.
    """
    server = await asyncio.get_running_loop().create_server(
        asyncio.Protocol, host=config.host, port=config.port, backlog=config.backlog, start_serving=False
    )
    # The server's own sockets close with this loop.
    socks = [socket.socket(fileno=os.dup(sock.fileno())) for sock in server.sockets]
    server.close()
    return socks


def _bind_in_process(config: uvicorn.Config) -> list[socket.socket]:
    """The sockets a server in this process is to serve on, refused and announced as ``Config.bind_socket`` does."""
    try:
        socks = asyncio.run(_bind_every_address(config), loop_factory=config.get_loop_factory())
    except OSError as exc:
        logger.error(exc)  # noqa: TRY400 - an address in use is the operator's to change, its reason the whole line
        sys.exit(STARTUP_FAILURE)
    host = f"[{config.host}]" if ":" in config.host else config.host
    port = socks[0].getsockname()[1]
    logger.info(
        "Uvicorn running on %s://%s:%d (Press CTRL+C to quit)", "https" if config.is_ssl else "http", host, port
    )
    return socks


def _refuse_unservable_config(
    config_kwargs: dict[str, Any], processes: int, *, in_process: bool
) -> list[socket.socket]:
    """Refuse the start the server itself would refuse for ``config_kwargs``; return the sockets it is to serve on.

    The refusals are the server's own, made before the metrics wipe: uvicorn checks the log options
    as it builds its config, the certificate files and the protocol and lifespan names as it loads
    it, the loop as it asks for its factory and the address as it binds. Only the app is not the real
    one, whose build belongs to the serving process. The sockets listen from here on, so a second start
    on the address is refused by its own bind, however long this server's boot takes.

    A server ``in_process`` listens on every address the host names; a supervisor hands its workers the
    one socket uvicorn's ``bind_socket`` makes.
    """
    config = uvicorn.Config(app="tai42_skeleton.cli.mcp_app:_no_app", workers=processes, **config_kwargs)
    config.load()
    config.get_loop_factory()
    one_socket = not in_process or config.uds is not None or config.fd is not None
    socks = [config.bind_socket()] if one_socket else _bind_in_process(config)
    for sock in socks:
        sock.listen(config.backlog)
    return socks


def _begin_run(manifest_path: str, transport: str, stateless_http: bool, processes: int) -> None:
    """Publish the run to its workers by env, and clear the metrics files of the run before."""
    _stamp_serve_env(manifest_path, transport, stateless_http, processes)

    # Publish the multiproc dir to the environment BEFORE importing anything that
    # pulls in ``prometheus_client``: the library freezes its value backend (mmap
    # vs in-process mutex) at first import from this env var. Spawned uvicorn
    # workers and the in-process stdio/debug writers inherit it. Import order is
    # load-bearing — set the env first, then import the wipe (its module imports
    # ``prometheus_client``), then launch.
    from tai42_skeleton.routers.metrics_settings import activate_multiproc_env

    activate_multiproc_env()

    # The master owns the once-per-run wipe of stale db files; every worker/reader
    # path only ensures the dir exists. Wipe here, before workers are spawned.
    from tai42_skeleton.routers.prometheus import wipe_prometheus_multiproc_dir

    wipe_prometheus_multiproc_dir()


def run_mcp_app(
    manifest_path: str,
    transport: str,
    host: str,
    port: int,
    workers: int,
    uds: str | None = None,
    stateless_http: bool = False,
    uvicorn_kwargs: dict[str, Any] | None = None,
) -> int:
    """Dispatch a serve run to the multi-worker, stdio, or debug path for ``transport`` and return the exit code."""
    # Configure logging for this served process: the multi-worker master and the
    # in-process stdio/debug servers this dispatches to all run through here (the
    # shipped ``tai serve`` reaches this via ``cli``, not ``main``). Uvicorn workers
    # are separate processes that reconfigure via ``create_app``. ``force=True`` inside
    # ``setup_logging`` keeps a repeat call idempotent.
    setup_logging(logging_settings())
    _enable_fault_handler()

    uvicorn_kwargs = dict(uvicorn_kwargs or {})

    _validate_serve_args(transport, host, port, workers, uds, stateless_http, app_args_settings())
    run_mode = (os.environ.get("TAI_RUN_MODE") or "").strip()
    debug = run_mode.lower() == "debug"
    # An unrecognized run mode fails loudly rather than silently falling through to
    # the normal path — a bad value never silently selects a mode.
    if run_mode and not debug and transport != "stdio":
        raise click.ClickException(
            f"TAI_RUN_MODE={run_mode!r} is not a recognized run mode; accepted values are "
            "unset/empty (multi-worker server) or 'debug' (single in-process server)."
        )
    # The debug run mode serves one in-process server whatever --workers asked for, and
    # uvicorn's reload supervisor, which takes precedence over workers, serves one process.
    reload = bool(uvicorn_kwargs.get("reload"))
    served = 1 if debug or reload else workers
    if transport == "stdio":
        _begin_run(manifest_path, transport, stateless_http, served)
        return asyncio.run(run_stdio())

    app_dir = uvicorn_kwargs.pop("app_dir", None)
    if app_dir is not None:
        sys.path.insert(0, app_dir)
    config_kwargs = _build_serve_config(uds, host, port, uvicorn_kwargs)
    # Before the run begins, which wipes the metrics: a start refused here leaves a running server's files alone.
    supervised = not debug and (workers > 1 or reload)
    bound = BoundSockets(_refuse_unservable_config(config_kwargs, served, in_process=not supervised), uds)
    try:
        _begin_run(manifest_path, transport, stateless_http, served)
        if debug:
            if workers > 1:
                logger.info(
                    "TAI_RUN_MODE=debug: running a single in-process server; the requested --workers=%d is ignored.",
                    workers,
                )
            else:
                logger.info("TAI_RUN_MODE=debug: running a single in-process server; --workers is ignored.")
            return asyncio.run(run_debug(config_kwargs, bound))

        logger.info("Starting Tai MCP Server with %d worker(s).", workers)
        if supervised:
            # The worker supervisor logs why each dead worker is replaced (see worker_supervisor).
            (sock,) = bound.socks
            run_workers(
                "tai42_skeleton.cli.mcp_app:create_app", workers=workers, factory=True, sock=sock, **config_kwargs
            )
        else:
            _run_one_process(config_kwargs, bound)
    finally:
        bound.close()

    logger.info("Tai MCP Server shutdown.")
    return 0
