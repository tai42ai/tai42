"""Storage presence: the always-mounted deployment fact ``GET /api/storage``.

The presence read reports provider identity, or ``present: false`` (a ``200``) when
none is registered, over the unchanged ``storage_info`` operation. It lives in the
core presence router so it is answerable in every deployment, independent of the
optional storage management surface. Handlers are driven directly; the provider is
installed by setting the process app's storage-registry provider to a fake, and the
absent case sets it to ``None``.
"""

from __future__ import annotations

import pytest
from tai42_contract.storage import Storage

from tai42_skeleton.app import instance
from tai42_skeleton.routers import storage_presence as router

from .._fakes.memory_storage import InMemoryTextStorage
from .._http_requests import path_params_request
from .._http_responses import response_data, response_json

_MOUNTED = ["tai42_skeleton.routers.storage_presence", "tai42_skeleton.routers.storage"]


@pytest.fixture
def install(monkeypatch):
    monkeypatch.setattr(instance.app, "effective_router_modules", lambda: _MOUNTED)

    def _install(provider: Storage | None) -> Storage | None:
        monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
        return provider

    return _install


async def test_info_present(install):
    fake = install(InMemoryTextStorage())
    resp = await router.storage_info(path_params_request())
    assert resp.status_code == 200
    data = response_data(resp)
    assert data["present"] is True
    assert data["provider"] == "InMemoryTextStorage"
    assert data["module"] == type(fake).__module__
    assert data["surfaces"] == ["storage"]


async def test_info_absent_is_200_present_false(install):
    install(None)
    resp = await router.storage_info(path_params_request())
    assert resp.status_code == 200
    assert response_json(resp) == {
        "data": {"present": False, "provider": None, "module": None, "surfaces": ["storage"]}
    }
