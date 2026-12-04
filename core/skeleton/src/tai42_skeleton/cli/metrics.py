"""The ``tai metrics`` command: its options and the hand-off to the Prometheus metrics exporter.

The command is mounted every time the ``tai`` CLI is built, so this module imports only click at its top;
the exporter (:mod:`tai42_skeleton.cli.metrics_exporter`) is imported by the command body when it runs.
"""

import click


@click.command()
@click.option("--host", default=None, help="Host to bind the server to")
@click.option("--port", default=None, type=int, help="Port to run the server on")
def main(host: str | None, port: int | None) -> None:
    """Serve the Prometheus metrics endpoint."""
    from tai42_skeleton.cli.metrics_exporter import run_metrics_exporter

    run_metrics_exporter(host, port)


if __name__ == "__main__":
    main()
