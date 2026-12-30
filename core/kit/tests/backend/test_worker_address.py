"""The address a worker was given: on every client's kwargs of its process, and no other part of them."""

from __future__ import annotations

import pytest

from tai42_kit.backend import at_worker_url, serve_worker_url
from tai42_kit.backend.worker_address import WORKER_URL_ENV


def test_the_given_address_replaces_the_url_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(WORKER_URL_ENV, "")
    configured = {"url": "store://configured/0", "max_connections": 5}
    assert at_worker_url(configured) == configured

    serve_worker_url("store://given/3")

    assert at_worker_url(configured) == {"url": "store://given/3", "max_connections": 5}
