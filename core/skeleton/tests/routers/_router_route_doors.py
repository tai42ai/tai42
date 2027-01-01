"""Print, as JSON, each core router route with its registering router module and door, and every declared door.

Run in a fresh process, so the router modules import here for the first time: each registration
is attributed to the nearest ``tai42_skeleton.routers`` module on the registering call's stack,
which is the router module whether it registers through ``custom_route`` or the operations adapter.
The doors are the committed generation the offline enumeration's declaring left.
"""

from __future__ import annotations

import json
import sys
from types import FrameType
from typing import Any

from tai42_kit.doors import declared_doors

from tai42_skeleton.app.route_registry.registry import RouteRegistry
from tai42_skeleton.app.route_registry.scan import load_all_routes

_ROUTERS = "tai42_skeleton.routers."


def _registering_router(frame: FrameType | None) -> str:
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module.startswith(_ROUTERS):
            return module.removeprefix(_ROUTERS)
        frame = frame.f_back
    raise RuntimeError("a route registered from no router module")


def main() -> None:
    rows: list[dict[str, Any]] = []
    record = RouteRegistry.record

    def _attributed(self: RouteRegistry, **fields: Any) -> None:
        rows.append(
            {
                "module": _registering_router(sys._getframe(1)),  # pyright: ignore[reportPrivateUsage]
                "door": fields["door"],
                "authed": fields["authed"],
                "methods": sorted(method.upper() for method in fields["methods"]),
                "path": fields["path"],
            }
        )
        record(self, **fields)

    RouteRegistry.record = _attributed  # type: ignore[method-assign]
    load_all_routes()
    json.dump({"routes": rows, "doors": [door.model_dump(mode="json") for door in declared_doors()]}, sys.stdout)


if __name__ == "__main__":
    main()
