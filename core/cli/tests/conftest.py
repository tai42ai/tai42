"""The ``tai`` root callback loads a local ``.env``, which writes process
environment variables directly — a real write outside ``monkeypatch`` that would
otherwise leak into the rest of the suite. This autouse fixture snapshots and
restores ``os.environ`` around every CLI test to keep them hermetic.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _restore_environ() -> Iterator[None]:
    saved = os.environ.copy()
    # Every CLI test runs against a deterministic wide, plain terminal so output
    # asserts never depend on the runner's tty: Typer/rich folds error and help
    # panels mid-phrase at the width it detects, breaking substring asserts.
    # Typer forces a terminal where GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS is
    # set, and rich sizes a forced dumb terminal at 80 columns unless both
    # COLUMNS and LINES are given, so both are pinned.
    os.environ["COLUMNS"] = "200"
    os.environ["LINES"] = "50"
    os.environ["NO_COLOR"] = "1"
    os.environ["TERM"] = "dumb"
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)
