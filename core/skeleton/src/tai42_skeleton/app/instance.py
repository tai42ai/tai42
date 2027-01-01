"""The process app singleton: held once the process's entry point has built it, and read from here."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP

_app: TaiMCP | None = None


def hold_built_app(app: TaiMCP) -> None:
    """Hold ``app`` as the process app singleton."""
    global _app
    _app = app


def built_app() -> TaiMCP | None:
    """The process app singleton when it is already built, else ``None``; never builds it."""
    return _app


def running_app() -> TaiMCP:
    """The process app singleton; raises while none is built."""
    app = built_app()
    if app is None:
        raise RuntimeError("no process app is built: the process's entry point builds it with build_app()")
    return app


def bound_serving_loop() -> asyncio.AbstractEventLoop | None:
    """The built app's serving loop, or ``None`` with no app built or none bound."""
    app = built_app()
    return None if app is None else app.serving_loop()


def on_serving_loop() -> bool:
    """Whether the caller runs on the built app's serving loop (a task spawned there keeps running)."""
    app = built_app()
    return app is not None and app.on_serving_loop()


def __getattr__(name: str):
    # ``instance.app`` is the running app, read at each access.
    if name == "app":
        return running_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
