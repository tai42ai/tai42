"""The holder gather's own legs over the configuration it judges: the settings and the tool-extensions map.

Each leg answers, keyed by asked name, the holders the judged configuration carries on that name:
a setting whose value calls the tool, at the site it calls it; a non-empty tool-extensions entry.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import reference_graph
from tai42_skeleton.operations.holders import JudgedConfig
from tai42_skeleton.operations.reference_graph import StoredPresets
from tai42_skeleton.tools import holder_kinds

from .._fakes.stored_settings import serve_stored_settings
from .._fakes.templated_setting import HANDLER_ENV, prompted_settings_registered
from .._process_app import run_in_app_context

_MANIFEST = {
    "tools": [
        {"title": "calls", "module": "tests.tools._template_slot_fixtures", "include": ["render_items", "call_with"]},
        {"title": "fx", "module": "tests.presets._fixtures", "include": ["echo"]},
    ],
    "agents": [{"title": "ag", "module": "tests.routers._authoring_fixtures", "include": ["authorable_agent"]}],
}


def _config(env: dict[str, str] | None = None, tool_extensions: dict[str, Any] | None = None) -> JudgedConfig:
    return JudgedConfig(presets=StoredPresets({}), env=env or {}, tool_extensions=tool_extensions or {})


def _setting_holder(tool: str, site: str) -> ReferenceHolder:
    return holder_kinds.SETTING.holder(
        name=HANDLER_ENV,
        locator={"site": site},
        summary=f"setting {HANDLER_ENV!r} names {tool!r} at {site}",
    )


def _setting_holders(value: dict[str, Any], names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    """The settings leg's answer for ``names`` over a configuration whose handler setting is ``value``."""
    answers: list[dict[str, list[ReferenceHolder]]] = []

    async def body() -> None:
        answers.append(await _config({HANDLER_ENV: json.dumps(value)}).setting_holders(names))

    with prompted_settings_registered():
        run_in_app_context(_MANIFEST, body)
    return answers[0]


# -- the settings leg ------------------------------------------------------------------------


def test_the_settings_leg_holds_the_tool_a_handler_setting_calls() -> None:
    value = {"tool": "render_items", "tool_kwargs": {"items": []}}
    assert _setting_holders(value, frozenset({"render_items"})) == {
        "render_items": [_setting_holder("render_items", "handler")]
    }


def test_the_settings_leg_answers_nothing_for_a_tool_no_setting_names() -> None:
    value = {"tool": "render_items", "tool_kwargs": {"items": []}}
    assert _setting_holders(value, frozenset({"call_with"})) == {}


def test_the_settings_leg_holds_a_tool_composed_inside_the_setting_s_kwargs_at_the_nested_site() -> None:
    value = {"tool": "call_with", "tool_kwargs": {"tool": "render_items", "tool_kwargs": {"items": []}}}
    assert _setting_holders(value, frozenset({"render_items"})) == {
        "render_items": [_setting_holder("render_items", "handler > tool_kwargs")]
    }


@pytest.mark.parametrize(
    "tool_kwargs",
    [
        {"tool_names": ["echo"], "subagents": [{"name": "s", "tool_names": ["echo"]}]},
        {"tool_names": ["echo", "echo"]},
    ],
    ids=["spec-and-subagent", "repeated-in-one-list"],
)
def test_the_settings_leg_answers_one_holder_for_a_tool_named_twice_at_one_site(tool_kwargs: dict[str, Any]) -> None:
    value = {"tool": "authorable_agent", "tool_kwargs": tool_kwargs}
    assert _setting_holders(value, frozenset({"echo"})) == {"echo": [_setting_holder("echo", "handler")]}


async def test_the_settings_leg_propagates_a_malformed_value_naming_the_setting() -> None:
    with prompted_settings_registered():
        config = _config({HANDLER_ENV: json.dumps({"tool": 1})})
        with pytest.raises(ValueError, match=f"^setting {HANDLER_ENV} is not a valid value: "):
            await config.setting_holders(frozenset({"render_items"}))


def test_the_settings_leg_walks_the_settings_once_per_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    walks: list[None] = []
    walk = reference_graph.settings_references

    async def counted(env: Any) -> Any:
        walks.append(None)
        return await walk(env)

    monkeypatch.setattr(reference_graph, "settings_references", counted)
    value = {"tool": "render_items", "tool_kwargs": {"items": []}}

    async def body() -> None:
        config = _config({HANDLER_ENV: json.dumps(value)})
        await config.setting_holders(frozenset({"render_items"}))
        await config.setting_holders(frozenset({"call_with"}))

    with prompted_settings_registered():
        run_in_app_context(_MANIFEST, body)
    assert len(walks) == 1


# -- the tool-extensions leg -----------------------------------------------------------------


def test_the_tool_extensions_leg_holds_a_tool_its_map_extends() -> None:
    assert _config(tool_extensions={"echo": [["ext-a"]]}).tool_extension_holders(frozenset({"echo"})) == {
        "echo": [
            ReferenceHolder(
                kind="tool extensions", tag="extensions", name="echo", summary="tool-extensions map entry for 'echo'"
            )
        ]
    }


def test_the_tool_extensions_leg_answers_nothing_for_a_tool_its_map_does_not_extend() -> None:
    assert _config(tool_extensions={"alerts": [["ext-a"]]}).tool_extension_holders(frozenset({"echo"})) == {}


# -- the live configuration ------------------------------------------------------------------


async def test_the_live_configuration_reads_the_deployment_settings_and_the_live_manifest_s_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = Manifest.model_validate({"mcp": [], "tools": []})
    live.tool_extensions["echo"] = [["ext-a"]]
    monkeypatch.setattr(instance, "_app", SimpleNamespace(admin=SimpleNamespace(live_manifest_typed=live)))
    monkeypatch.setattr(StoredPresets, "read", classmethod(lambda cls: _stored_presets()))
    serve_stored_settings(monkeypatch, {HANDLER_ENV: "{}"})

    config = await JudgedConfig.live("test_live_configuration")

    assert config.env[HANDLER_ENV] == "{}"
    assert config.tool_extensions == {"echo": [["ext-a"]]}
    assert config.presets.bodies == {}


async def _stored_presets() -> StoredPresets:
    return StoredPresets({})
