"""Parse a failed boot's log into its failing handlers, error text, and routes.

Plus the external-service-only classification.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass

_ROUTE_RE = re.compile(r"\b([A-Z]{3,7}) (/\S+?)(?=[\s'\"]|$)")


_CONNECTION_ERROR_MARKERS = (
    "ConnectError",
    "ConnectTimeout",
    "ConnectionError",
    "ConnectionRefusedError",
    "ReadTimeout",
    "ReadError",
    "PoolTimeout",
    "Transport error fetching",
    "Connection refused",
    "Connection reset",
    "Cannot connect to unix socket",
    "All connection attempts failed",
    "Failed to establish a new connection",
    "Name or service not known",
    "Temporary failure in name resolution",
    "Network is unreachable",
    "No route to host",
    "[Errno 111]",
    "[Errno -2]",
    "[Errno -3]",
)


def _is_connection_error(text: str) -> bool:
    return any(marker in text for marker in _CONNECTION_ERROR_MARKERS)


@dataclass(frozen=True)
class BootFailure:
    """What a failed boot surfaced: the handlers that raised, their error text, and the routes named.

    So the report says exactly what broke and the classification can read each handler's
    failure class. ``handler_errors`` pairs a handler with each error it raised: one pair for
    each error of a group.
    """

    handlers: tuple[str, ...]
    routes: tuple[str, ...]
    detail: str
    handler_errors: tuple[tuple[str, str], ...] = ()

    def summary(self) -> str:
        parts = []
        if self.routes:
            parts.append("route(s): " + ", ".join(self.routes))
        if self.handlers:
            parts.append("failing handler(s): " + ", ".join(self.handlers))
        if self.handler_errors:
            parts.append("error(s): " + ", ".join(dict.fromkeys(text for _name, text in self.handler_errors)))
        return "; ".join(parts) if self.handlers else self.detail


def _single_errors(error: ast.expr) -> list[ast.expr]:
    """The errors a raised error's repr holds: every member of a group, nested ones included, else itself."""
    last = error.args[-1] if isinstance(error, ast.Call) and error.args else None
    members = last.elts if isinstance(last, ast.List) else []
    if members and all(isinstance(member, ast.Call) for member in members):
        return [single for member in members for single in _single_errors(member)]
    return [error]


def _handler_errors(tail: str) -> tuple[tuple[str, str], ...]:
    """Each failed handler of ``<name>: <repr>, ...`` paired with each single error it raised.

    The line reads as the items of a dict display. One that does not, as where an error's repr is
    no expression, gives none: its errors cannot be told apart.
    """
    source = f"{{{tail}}}"
    try:
        display = ast.parse(source, mode="eval").body
    except SyntaxError:
        return ()
    if not isinstance(display, ast.Dict):
        return ()
    return tuple(
        (ast.unparse(name) if name else "", ast.get_source_segment(source, single) or "")
        for name, error in zip(display.keys, display.values, strict=True)
        for single in _single_errors(error)
    )


def parse_boot_failure(log_text: str) -> BootFailure:
    """The lifecycle handlers, their error text, and routes named in a boot's failure log.

    The skeleton raises ``lifecycle handlers failed: <name>: <Exc>(...), ...`` when a
    startup handler raises; each handler name, the text of each error it raised, and any
    ``METHOD /path`` tokens are extracted. When no structured line is present the last
    error line is kept as the detail, so a non-lifecycle boot failure still reports.
    """
    marker = "lifecycle handlers failed:"
    routes: list[str] = []
    handler_errors: tuple[tuple[str, str], ...] = ()
    detail = ""
    idx = log_text.rfind(marker)
    if idx != -1:
        tail = log_text[idx + len(marker) :].splitlines()[0].strip()
        detail = f"{marker} {tail}"
        handler_errors = _handler_errors(tail)
        routes = list(dict.fromkeys(f"{m.group(1)} {m.group(2)}" for m in _ROUTE_RE.finditer(tail)))
    if not detail:
        error_lines = [line.strip() for line in log_text.splitlines() if re.search(r"Error|Exception|Traceback", line)]
        detail = error_lines[-1] if error_lines else "boot failed with no error line captured"
    return BootFailure(
        handlers=tuple(dict.fromkeys(name for name, _text in handler_errors)),
        routes=tuple(routes),
        detail=detail,
        handler_errors=handler_errors,
    )


def external_service_handlers(failure: BootFailure) -> tuple[str, ...]:
    """The failing startup handlers whose error is a connection-class failure to an external endpoint.

    De-duplicated, in first-seen order.
    """
    return tuple(dict.fromkeys(name for name, text in failure.handler_errors if _is_connection_error(text)))


def is_external_service_only(failure: BootFailure) -> bool:
    """True when EVERY failed startup handler failed with a connection-class error (and at least one did).

    The boot got all the way to an external boundary and only the external round-trip,
    which the gate cannot complete, was unreachable. A single non-connection failure (a
    missing symbol, a refused route, a guard) makes this False, so a real candidate-core
    break is never reclassified.
    """
    return bool(failure.handler_errors) and all(_is_connection_error(text) for _name, text in failure.handler_errors)
