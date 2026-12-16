"""The request path a served route is matched against.

A raw-path-matched route reads the raw request target, where a percent-encoded slash keeps a path
parameter to one segment; every other route reads the once-decoded ``scope["path"]``. The router
and every table that attributes a request to a route take the path from here, so they match one form.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_skeleton.access_control.path_canon import strip_root_path


def route_match_path(scope: Mapping[str, Any], *, raw_path_matched: bool) -> str | None:
    """The router-relative path a route matches ``scope`` on, any mounted ``root_path`` stripped.

    ``None`` for a raw-path-matched route when the raw target is not ASCII: it matches no such route.
    A scope with no ``raw_path`` carries no encoded slash, so its decoded path serves both kinds.
    """
    root_path = scope.get("root_path", "")
    raw_path = scope.get("raw_path")
    if not raw_path_matched or raw_path is None:
        return strip_root_path(scope["path"], root_path)
    try:
        target = raw_path.decode("ascii")
    except UnicodeDecodeError:
        return None
    return strip_root_path(target, root_path)
