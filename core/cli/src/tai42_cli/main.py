"""The ``tai`` console-script entry.

This module imports nothing at top level: a process started from ``tai`` is the ``__main__``
that every ``spawn``-started child (a compute-pool worker, a server worker) runs again as
``__mp_main__``, so whatever this module imports at top level is loaded into every child.
The CLI is imported, built and run inside :func:`main` alone.
"""

from __future__ import annotations


def main() -> None:
    """Build the ``tai`` command and run it on ``sys.argv``."""
    from tai42_cli.app import app

    app()
