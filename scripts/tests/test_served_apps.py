"""Which calls of a made-up product serve an app."""

from __future__ import annotations

from pathlib import Path

from _tree_support import write_tree

from _whole_repo_checks.served_apps import served_apps

_MODULE = """
import asyncio
from fastmcp import FastMCP
from fastmcp.server.http import create_sse_app

class Own(FastMCP): ...

def factory(server): return create_sse_app(server)
def method(server): return server.http_app()
def handed(server, start): return start(server.sse_app)
def run(server: Own): server.run()
def told(anything): anything.run("http")
def unrelated(job): job.run()
def coroutine(): asyncio.run(main())
"""


def test_an_app_is_served_by_a_factory_a_server_or_a_run_told_a_transport(tmp_path: Path) -> None:
    root = write_tree(
        tmp_path,
        {
            "pyproject.toml": '[tool.uv.workspace]\nmembers = ["plugins/*"]\n',
            "plugins/one/pyproject.toml": "",
            "plugins/one/src/served/__init__.py": _MODULE,
        },
    )
    assert [(app.call.door, app.served_by) for app in served_apps(root)] == [
        ("served.factory", "create_sse_app"),
        ("served.method", "http_app"),
        ("served.handed", "sse_app"),
        ("served.run", "run"),
        ("served.told", "run"),
    ]
