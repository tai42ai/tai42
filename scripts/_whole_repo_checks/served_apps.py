"""The calls of the product that serve an app, or build one to be served, over HTTP or stdio."""

from __future__ import annotations

import ast
import functools
from dataclasses import dataclass
from pathlib import Path

from _whole_repo_checks.instances import Instances, SourceClasses, library_classes
from _whole_repo_checks.source_calls import SourceCall, product_calls, product_modules

# FastMCP's app factories, and the methods of its ``FastMCP`` that build or serve an app.
APP_FACTORIES = frozenset({"create_sse_app", "create_streamable_http_app"})
# ``run`` and ``run_async`` are methods of many classes, so each counts on a server alone.
_SERVE_METHODS = {"http_app", "run_http_async", "sse_app", "streamable_http_app"}
_RUN_METHODS = {"run", "run_async"}
_TRANSPORTS = {"http", "sse", "streamable-http"}


@dataclass(frozen=True)
class ServedApp:
    """One ``call`` that serves an app, and the function or method that does, ``served_by``."""

    call: SourceCall
    served_by: str


def server_classes(root: Path) -> SourceClasses:
    """The MCP server class of FastMCP and every product class that extends it."""
    return library_classes(product_modules(root), {"FastMCP"}, {"fastmcp", "mcp"})


@functools.cache
def served_apps(root: Path) -> tuple[ServedApp, ...]:
    """Every served app at ``root``: what an app factory or a server's method makes, and a ``run`` told a transport."""
    servers = Instances(product_modules(root), server_classes(root))
    found: list[ServedApp] = []
    for call in product_calls(root):
        given = [*call.node.args, *(keyword.value for keyword in call.node.keywords)]
        told_a_transport = any(isinstance(value, ast.Constant) and value.value in _TRANSPORTS for value in given)
        if call.name in APP_FACTORIES:
            found.append(ServedApp(call, call.name))
        elif served := call.methods(_SERVE_METHODS):
            found.append(ServedApp(call, served[0].attr))
        elif runs := servers.called_on(call, _RUN_METHODS):
            found.append(ServedApp(call, runs[0]))
        elif told_a_transport and (told := call.methods(_RUN_METHODS)):
            found.append(ServedApp(call, told[0].attr))
    return tuple(found)
