"""Prometheus metrics exporter.

A plain Prometheus exporter over the shared multiprocess directory. Binds
localhost by default; operators govern exposure via the bind host and cluster
network policy, never via in-process auth.
"""

import uvicorn
from dotenv import find_dotenv
from fastapi import FastAPI
from fastapi.responses import Response
from tai42_cli.boot_env import load_boot_dotenv
from tai42_kit.logging import logging_settings, setup_logging

from tai42_skeleton.config.config_mode import ConfigMode, config_mode
from tai42_skeleton.routers.metrics_settings import activate_multiproc_env, metrics_settings


async def get_metrics() -> Response:
    """Render the multiprocess Prometheus metrics as a plain-text ``Response``."""
    # Imported lazily: ``tai42_skeleton.routers.prometheus`` imports
    # ``prometheus_client``, which freezes its value backend (mmap vs in-process
    # mutex) at first import based on ``PROMETHEUS_MULTIPROC_DIR``, so it is imported
    # only once ``run_metrics_exporter`` has published that env.
    from tai42_skeleton.routers.prometheus import render_multiproc_metrics

    return Response(render_multiproc_metrics(), media_type="text/plain")


def create_app() -> FastAPI:
    """Build the FastAPI app exposing the ``/metrics`` endpoint over the multiproc directory."""
    app = FastAPI()

    # Lazily imported (see ``get_metrics``).
    from tai42_skeleton.routers.prometheus import init_prometheus_multiproc_dir

    init_prometheus_multiproc_dir()
    app.add_api_route("/metrics", get_metrics, methods=["GET"])
    return app


def run_metrics_exporter(host: str | None, port: int | None) -> None:
    """Bootstrap this process (env, logging, multiproc dir) and serve the exporter until it stops."""
    if config_mode() == ConfigMode.file:
        load_boot_dotenv(find_dotenv())

    # Configure the root logger at process start, right after the env bootstrap, so
    # ``TAI_LOG_LEVEL`` takes effect; the metrics server runs in-process here, so
    # this call alone covers it.
    setup_logging(logging_settings())

    # Publish the multiproc dir so the collector reads the shared run-family dir at
    # scrape time, BEFORE the lazy prometheus import in ``create_app`` freezes the
    # value backend. This is a pure READER: it never writes counters, so its own
    # value class does not matter — only the collector's read target must point at
    # the right dir.
    activate_multiproc_env()

    # Read settings after the bootstrap so a local ``.env`` is in effect.
    settings = metrics_settings()
    app = create_app()
    uvicorn.run(
        app,
        host=host if host is not None else settings.backend_metrics_host,
        port=port if port is not None else settings.backend_metrics_port,
        reload=False,
    )
