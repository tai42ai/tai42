"""Bind a null app to the ``tai42_app`` handle before any toolbox import, and provide fixtures
shared across the tool and helper suites.

Toolbox modules register through ``tai42_app`` at import time, so a no-op app must be bound before
importing a module; individual tests rebind to a capturing or behavior-providing fake.
"""

from __future__ import annotations

import builtins
import sys
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.clients.testing import PooledClients
from tai42_kit.net.testing import ConfiguredReplyServer, configured_reply_server, url_guard_disabled
from tai42_kit.plugins.testing import RecordingTools


class _NullExtensions:
    def extension(
        self,
        f: Callable[..., Any] | None = None,
        *,
        kind: Any = None,
        name: str | None = None,
        requires_body_locality: bool = False,
        pauses: bool = False,
        declares_output_schema: bool = False,
        config_schema: dict[str, Any] | None = None,
        tool_refs: Callable[..., Any] | None = None,
    ) -> Any:
        if callable(f):
            return f

        def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
            return fn

        return decorate


class _NullInteractions:
    """The interactions facet where no identity is bound."""

    def current_fire_identity(self) -> tuple[str, str] | None:
        return None


class _NullApp:
    tools = RecordingTools()
    extensions = _NullExtensions()
    interactions = _NullInteractions()


_null_app = _NullApp()
tai42_app.bind(_null_app)


@pytest.fixture
def null_app() -> _NullApp:
    return _null_app


class CheckingTools(RecordingTools):
    """The tools facet whose ``checked_return`` gives ``check`` the return itself, each tool's name in ``checked``."""

    def __init__(self) -> None:
        super().__init__()
        self.checked: list[str] = []

    def checked_return(self, name: str, returned: Any, check: Callable[[Any], None]) -> Any:
        self.checked.append(name)
        check(returned)
        return returned


class _CheckingApp:
    extensions = _NullExtensions()
    interactions = _NullInteractions()

    def __init__(self) -> None:
        self.tools = CheckingTools()


@pytest.fixture
def checking_tools() -> Iterator[CheckingTools]:
    """Bind an app whose tools facet checks a return as it stands. Restores the prior app."""
    app = _CheckingApp()
    with tai42_app.bound(app):
        yield app.tools


class _ClientsApp:
    clients = PooledClients()


@pytest.fixture
def curl_app() -> Iterator[None]:
    """Bind an app whose ``clients.client_ctx`` is tai42-kit's real pool, so the
    ``http`` tool runs against a live curl session. Restores the prior app."""
    with tai42_app.bound(_ClientsApp()):
        yield


@pytest.fixture
def local_server() -> Iterator[ConfiguredReplyServer]:
    """A real localhost HTTP server on an ephemeral port for end-to-end network
    tests (the curl client cannot be intercepted by an httpx-level mock)."""
    with configured_reply_server(set_cookie="sid=session-marker") as server:
        yield server


@pytest.fixture(autouse=True)
def _guard_disabled_by_default() -> Iterator[None]:
    """Isolate the SSRF guard for the tool tests: clear any ambient ``TAI_URL_GUARD_*`` env and
    disable the guard by default (the transport tests hit a loopback server it would block).
    Guard-specific tests re-enable it with their own ``url_guard_settings`` monkeypatch."""
    with url_guard_disabled():
        yield


@pytest.fixture
def force_missing_import(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, list[str]], None]:
    """Return a helper that simulates a missing backing dependency.

    It makes importing ``dep`` (and its submodules) raise ``ImportError`` and drops the given
    modules from the import cache so they re-execute, restoring them on teardown.
    """

    def force(dep: str, reset_modules: list[str]) -> None:
        real_import = builtins.__import__

        def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == dep or name.startswith(f"{dep}."):
                raise ImportError(f"forced-missing: {dep}")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        for module_name in reset_modules:
            monkeypatch.delitem(sys.modules, module_name, raising=False)

    return force
