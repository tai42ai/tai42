"""Registration-capture fixture for the tool entrypoint tests.

Toolbox is contract-facing and cannot import the skeleton app, so a capturing ``tai42_app`` records
what each module registers when it is (re)imported, letting a test assert the tool name.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_kit.plugins.testing import RecordingTools, registrations_loader


def _recording_app() -> SimpleNamespace:
    return SimpleNamespace(tools=RecordingTools())


@pytest.fixture
def load_registrations() -> Iterator[Callable[[str], Any]]:
    """Return a loader that (re)imports a module under a capturing app and hands
    back the app so the test can read ``app.tools.registered``.

    The previously bound app is restored afterwards so other tests are
    unaffected.
    """
    with registrations_loader(_recording_app) as load:
        yield load
