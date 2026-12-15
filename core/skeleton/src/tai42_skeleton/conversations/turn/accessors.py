"""Lazy accessors to the running app and the tool runner a turn uses.

It reaches the running app at call time — the single seam turn code goes through so the app is
resolved once, at call time. The conversations stores are served by the conversations manager.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP


def _tools():
    from tai42_skeleton.app import instance

    return instance.app.tools


def _app() -> TaiMCP:
    from tai42_skeleton.app import instance

    return instance.app
