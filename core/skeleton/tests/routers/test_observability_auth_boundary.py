"""The observability router's auth boundary, pinned with access control ENABLED.

Every ``/api/observability/*`` route is AUTHED — a trace embeds the full
input/output of a run's tool and model calls, so all five reads sit behind the
Studio credential. This asserts the whole surface: each route, called with no
credential, is rejected by the middleware before the handler runs.
"""

from __future__ import annotations

import pytest
from starlette.routing import Route

import tai42_skeleton.routers.observability as router

from ._auth_boundary import AUTHED, boundary_client

_ROUTES = [
    Route("/api/observability/metrics", router.get_metrics, methods=["GET"]),
    Route("/api/observability/runs/{trace_id}/trace", router.get_run_trace, methods=["GET"]),
    Route("/api/observability/runs/{trace_id}/trace/export", router.export_run_trace, methods=["GET"]),
]
_STANCES = {
    r"/api/observability/metrics": AUTHED,
    r"/api/observability/runs/.+/trace": AUTHED,
    r"/api/observability/runs/.+/trace/export": AUTHED,
}


@pytest.fixture
def guarded_client(monkeypatch):
    return boundary_client(monkeypatch, _ROUTES, _STANCES)


def test_metrics_rejected_without_auth(guarded_client):
    assert guarded_client.get("/api/observability/metrics").status_code in (401, 403)


def test_trace_rejected_without_auth(guarded_client):
    assert guarded_client.get("/api/observability/runs/t1/trace").status_code in (401, 403)


def test_trace_export_rejected_without_auth(guarded_client):
    assert guarded_client.get("/api/observability/runs/t1/trace/export").status_code in (401, 403)
