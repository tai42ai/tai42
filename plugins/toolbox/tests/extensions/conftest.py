"""Shared fixtures for the tool-extension tests.

A toolbox module registers its tool extension through ``tai42_app`` at import time. These fixtures
bind capturing or behavior-providing fake apps so a test can assert the registration or drive a
composed callable, restoring a null app afterwards.
"""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable, Iterator
from types import ModuleType
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.extensions import ExtensionKind
from tai42_contract.template import TemplateNotFoundError
from tai42_kit.presets.testing import StoredPresets

from .._record_frames import FramedInteractions  # noqa: TID252 shared with the base-call tests


class _NullTools:
    def tool(self, func: Callable[..., Any] | None = None, /, *args: Any, **kwargs: Any) -> Any:
        if callable(func):
            return func

        def decorate(f: Callable[..., Any]) -> Callable[..., Any]:
            return f

        return decorate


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


class CapturingExtensions:
    """Records every ``extension`` registration and returns the factory unchanged,
    mirroring the real registrar so a reloaded module registers here."""

    def __init__(self) -> None:
        self.registered: list[tuple[str, ExtensionKind, bool]] = []
        # Each registered extension's ``pauses`` flag, by name.
        self.pauses: dict[str, bool] = {}
        # Each registered extension's ``declares_output_schema`` flag, by name.
        self.declares_output_schema: dict[str, bool] = {}
        # Each registered extension's declared settings schema, by name.
        self.config_schemas: dict[str, dict[str, Any] | None] = {}
        # Each registered extension's declared tool-references extractor, by name.
        self.tool_refs: dict[str, Callable[..., Any] | None] = {}

    def extension(
        self,
        f: Callable[..., Any] | None = None,
        *,
        kind: ExtensionKind,
        name: str | None = None,
        requires_body_locality: bool = False,
        pauses: bool = False,
        declares_output_schema: bool = False,
        config_schema: dict[str, Any] | None = None,
        tool_refs: Callable[..., Any] | None = None,
    ) -> Any:
        def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.registered.append((name or fn.__name__, kind, requires_body_locality))
            self.pauses[name or fn.__name__] = pauses
            self.declares_output_schema[name or fn.__name__] = declares_output_schema
            self.config_schemas[name or fn.__name__] = config_schema
            self.tool_refs[name or fn.__name__] = tool_refs
            return fn

        if callable(f):
            return decorate(f)
        return decorate


class CapturingApp:
    def __init__(self) -> None:
        self.tools = _NullTools()
        self.extensions = CapturingExtensions()


class FakeTools:
    """A tools facet whose ``run_tool`` and ``tool_title`` are supplied per test."""

    def __init__(
        self,
        run_tool: Callable[[str, dict[str, Any]], Awaitable[Any]] | None = None,
        tool_title: Callable[[Callable[..., Any]], str] | None = None,
    ) -> None:
        self._run_tool = run_tool
        self._tool_title = tool_title

    async def run_tool(self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False) -> Any:
        if self._run_tool is None:
            raise AssertionError("run_tool was not provided to FakeTools")
        return await self._run_tool(key, arguments)

    def tool_title(self, func: Callable[..., Any]) -> str:
        if self._tool_title is None:
            raise AssertionError("tool_title was not provided to FakeTools")
        return self._tool_title(func)


class _FakeResourceManager:
    """Renders a jq slot: inline ``content`` verbatim, or a stored ``id`` from a per-id map —
    an unmapped id is the loud not-found the real manager raises."""

    def __init__(self, by_id: dict[str, str] | None = None) -> None:
        self._by_id = by_id or {}

    async def render_templated_text(self, text: Any, locales: tuple[str, ...] = ()) -> str:
        if text.id is not None:
            if text.id not in self._by_id:
                raise TemplateNotFoundError(f"references stored id {text.id!r}, which could not be fetched: not stored")
            return self._by_id[text.id]
        assert text.content is not None
        return text.content


class _FakeStorage:
    def __init__(self, resource_manager: _FakeResourceManager) -> None:
        self.resource_manager = resource_manager


class FakeApp:
    def __init__(self, tools: FakeTools, by_id: dict[str, str] | None = None) -> None:
        self.tools = tools
        self.extensions = _NullExtensions()
        self.storage = _FakeStorage(_FakeResourceManager(by_id))
        self.interactions = FramedInteractions()
        self.presets = StoredPresets()


@pytest.fixture(autouse=True)
def restore_null_app(null_app: Any) -> Iterator[None]:
    """Rebind the null app after every test so rebinding within a test
    never leaks into the next."""
    yield
    tai42_app.bind(null_app)


@pytest.fixture
def bind_fake_app() -> Callable[..., FakeApp]:
    def _bind(tools: FakeTools, by_id: dict[str, str] | None = None) -> FakeApp:
        app = FakeApp(tools, by_id)
        tai42_app.bind(app)
        return app

    return _bind


@pytest.fixture
def capture_registration() -> Callable[[ModuleType], list[tuple[str, ExtensionKind, bool]]]:
    """Re-run a module's import body under a capturing app and return what it
    registered, as ``[(name, kind, requires_body_locality)]``."""

    def _capture(module: ModuleType) -> list[tuple[str, ExtensionKind, bool]]:
        return capture_extensions(module).registered

    return _capture


def capture_extensions(module: ModuleType) -> CapturingExtensions:
    """Re-run a module's import body under a capturing app and return its capturing extensions facet.

    The body re-runs on the module ``sys.modules`` holds under ``module``'s name. A package
    re-import (an app's config reload drops a manifest's modules and imports them again)
    replaces that entry, so the object a test module bound at its own import may no longer be
    the imported one.
    """
    imported = importlib.import_module(module.__name__)
    app = CapturingApp()
    tai42_app.bind(app)
    importlib.reload(imported)
    return app.extensions
