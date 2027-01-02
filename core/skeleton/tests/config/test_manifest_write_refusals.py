"""A refused write of the manifest is told by its place and rule, never by a value an ``!ENV`` marker gave."""

from __future__ import annotations

import logging
import traceback
from typing import Any

import pytest

from tai42_skeleton.app.instance import app
from tai42_skeleton.config.errors import ManifestSchemaError
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.config.service.serving_side import ServingSideChecks
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.manifest.runtime import update_manifest

from .._worker_bus import disable_bus
from .fake_pipeline import FakeConfigStore, _service

_VALUE = "kept4nobody"
_STORED = "!ENV ${REFUSED_STORED}"
_TAG = "holds a value its YAML tag does not take (ValueError)"

_REFUSED = {
    "field value": (f"mcp: {_STORED}\n", "mcp: Input should be a valid list"),
    "key": (
        f"tools:\n  - title: a\n    module: m\n    ? {_STORED}\n    : 1\n",
        "tools.0: Extra inputs are not permitted",
    ),
    "written key": ("tools:\n  - title: a\n    module: m\n    modle: m\n", "unknown field tools.0.modle"),
    "value a rule quotes": (
        f"mcp:\n  - title: a\n    config:\n      url: http://x\n      env:\n        ? {_STORED}\n        : x\n",
        "mcp.0.config: the value is refused (value_error)",
    ),
    "stored value with a type": ("api_tools: !ENV tag:yaml.org,2002:int ${REFUSED_STORED}\n", _TAG),
    "written type tag": (f"api_tools: !!int {_VALUE}\n", _TAG),
    "key twice": (f"title: {_VALUE}\ntitle: {_VALUE}2\n", "the posted text is not valid YAML at line 2, column 1"),
    "value a line quotes": (f"mcp: {{a: {_VALUE}\n  b: [\n", "the posted text is not valid YAML at line 2, column 4"),
    "alias": (f"mcp: *{_VALUE}\n", "the posted text is not valid YAML at line 1, column 6"),
    "unknown tag": (f"mcp: !{_VALUE} x\n", "the manifest is not valid YAML at line 1, column 6"),
    "marker in small letters": ("mcp: !env ${REFUSED_STORED}\n", "the manifest is not valid YAML at line 1, column 6"),
    "list": (f"- {_VALUE}\n", "the posted text is not a mapping"),
    "name in a checked list": (
        f"api_tools:\n  include:\n    - {_STORED}\n",
        "api_tools.include.0: no operation face has this name",
    ),
}


@pytest.fixture
def stored_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The stored settings, which this process runs on, with no worker bus."""
    disable_bus(monkeypatch)
    monkeypatch.setenv("REFUSED_STORED", _VALUE)
    return {"REFUSED_STORED": _VALUE}


@pytest.mark.parametrize(("text", "named"), _REFUSED.values(), ids=_REFUSED)
async def test_a_refused_replace_tells_no_value(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stored_env: dict[str, str],
    text: str,
    named: str,
) -> None:
    store = FakeConfigStore(manifest={}, env=stored_env)
    async with app.app_context(Manifest.model_validate({})):
        service, *_ = _service(store, live_surface_checks=ServingSideChecks(app))
        monkeypatch.setattr(ConfigService, "from_app", classmethod(lambda cls: service))
        with pytest.raises(BadRequestError) as refused:
            await update_manifest(text)

    assert str(refused.value).startswith("invalid manifest: ")
    assert named in str(refused.value)
    assert _VALUE not in "".join(traceback.format_exception(refused.value))
    assert _VALUE not in caplog.text
    assert store.persisted == []


async def test_a_setting_that_breaks_the_stored_manifest_is_refused_without_its_value(
    monkeypatch: pytest.MonkeyPatch, stored_env: dict[str, str]
) -> None:
    config = {"url": "http://x", "env": {_STORED: "x"}}
    store = FakeConfigStore(manifest={"mcp": [{"title": "a", "config": config}]}, env=stored_env)
    service, *_ = _service(store)

    with pytest.raises(ManifestSchemaError) as refused:
        await service.apply_env_change({"OTHER": "x"})

    assert str(refused.value) == "mcp.0.config: the value is refused (value_error)"
    assert _VALUE not in "".join(traceback.format_exception(refused.value))
    assert store.env_writes == []


async def test_a_stored_entry_that_does_not_read_is_logged_without_its_value(
    caplog: pytest.LogCaptureFixture, stored_env: dict[str, str]
) -> None:
    broken: dict[str, Any] = {"title": "a", "config": {"url": "http://x", "env": {_STORED: "x"}}}
    store = FakeConfigStore(manifest={"mcp": [broken]}, env=stored_env)
    service, *_ = _service(store)

    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.config.service.service"):
        await service.apply_replace({"mcp": [{"title": "a", "config": {"url": "http://x"}}]})

    assert "mcp.0 does not read, so it picks no tool: config: the value is refused (value_error)" in caplog.text
    assert _VALUE not in caplog.text
