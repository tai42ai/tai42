"""Lazy accessor to the tool runner a turn uses.

It reaches the running app for its tool runner at call time — the single seam turn code goes
through so the app is resolved once, at call time. The conversations stores are served by the
conversations manager.
"""

from __future__ import annotations


def _tools():
    from tai42_skeleton.app import instance

    return instance.app.tools
