"""What a model call reads of its ``response_format`` and of the model it builds, and what it refuses of them in the
caller's words, before any model request and before anything is written into the thread."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.llm import models

from tai42_skeleton.monitoring import NoOpMonitoring
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call import prepare

from ..._fakes.memory_resource_manager import resource_manager_holding
from ..._fakes.scripted_chat import ScriptedChatModel, answer
from ._rig import DURABLE, Rig, RigInteractions, rig_bound

_STORED = {
    "list": "[1, 2]",
    "prose": "no schema here",
    "colour": '{"title": "Colour", "type": "object", "properties": {"name": {"type": "string"}}}',
}

_UNINLINABLE = (
    "response_format: its $refs cannot be inlined: write each as a path of plain names from the root, "
    "such as #/$defs/Item, use $ref as no property's name and no key of a value, and keep their chain short"
)

_TIER = "the tool tier binds an object schema or a oneOf/anyOf of object schemas; got a top-level"


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    """The rig under an app that also serves stored resources."""
    with rig_bound(monkeypatch) as bound:
        app = SimpleNamespace(
            tools=bound.tools,
            interactions=RigInteractions(),
            monitoring=SimpleNamespace(active=NoOpMonitoring()),
            storage=SimpleNamespace(resource_manager=resource_manager_holding(_STORED)),
        )
        with tai42_app.bound(app):
            yield bound


def _object(title: str, **properties: Any) -> dict[str, Any]:
    return {"title": title, "type": "object", "properties": properties}


async def _refusal(rig: Rig, **arguments: Any) -> str:
    """The text the call is refused with, its thread left unwritten."""
    with pytest.raises(BadRequestError) as raised:
        await rig.call(input={"text": "hi"}, thread="t", checkpoint_provider=DURABLE, **arguments)
    assert all(not list(saver.list(None)) for saver in rig.savers.values())
    return raised.value.message


@pytest.mark.parametrize(
    ("schema", "refusal"),
    [
        pytest.param(
            {"title": "Pick", "oneOf": [_object("A"), {"type": "object", "properties": {}}]},
            "response_format oneOf variant 1 needs a non-empty title",
            id="a variant without a title",
        ),
        pytest.param(
            {"title": "Pick", "oneOf": [_object(" "), _object("B")]},
            "response_format oneOf variant 0 needs a non-empty title",
            id="a variant with a blank title",
        ),
        pytest.param(
            _object("T", x={"$ref": "#A"}) | {"$defs": {"a": {"$anchor": "A", "type": "string"}}},
            _UNINLINABLE,
            id="a ref to an anchor",
        ),
        pytest.param(_object("T", **{"$ref": {"type": "string"}}), _UNINLINABLE, id="a property named $ref"),
        pytest.param(
            {"title": "Words", "type": "string"},
            f"response_format 'Words': {_TIER} string",
            id="a top level that is no object",
        ),
        pytest.param(
            {"title": "Any", "anyOf": [_object("A"), True]},
            f"response_format 'Any': {_TIER} anyOf whose variant 1 is true",
            id="an anyOf with a true variant",
        ),
    ],
)
async def test_a_schema_no_tier_can_name_or_bind_is_refused(rig: Rig, schema: dict[str, Any], refusal: str) -> None:
    model = rig.script()
    assert await _refusal(rig, response_format=schema) == refusal
    assert model.sent == []


@pytest.mark.parametrize(
    ("schema", "named"),
    [
        ({"title": "T", "type": "nothing"}, "nothing"),
        (_object("T", x={"$ref": "#/$defs/Missing"}), "#/$defs/Missing"),
        (_object("T", x={"$ref": 5}), "5"),
    ],
    ids=["no type of JSON Schema", "a ref that names nothing", "a ref that is no string"],
)
async def test_a_dict_that_is_no_json_schema_is_refused_with_the_checks_text(
    rig: Rig, schema: dict[str, Any], named: str
) -> None:
    model = rig.script()
    refusal = await _refusal(rig, response_format=schema)
    assert refusal.startswith("response_format: ")
    assert named in refusal
    assert refusal != _UNINLINABLE
    assert model.sent == []


async def test_a_model_that_offers_no_tier_for_the_schema_is_refused(rig: Rig) -> None:
    model = rig.script()
    model.profile = {"structured_output": False, "tool_choice": False}
    refusal = await _refusal(rig, response_format=_object("T"), llm_provider="openai")
    assert refusal.startswith("model ")
    assert (
        "(provider 'openai') cannot produce the requested structured output: "
        "it declares no native structured output; and it refuses forced tool choice"
    ) in refusal
    assert model.sent == []


async def test_a_reasoning_effort_the_model_does_not_declare_is_refused(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = ScriptedChatModel([])
    model.profile = {"reasoning_effort_levels": ["low", "high"]}  # type: ignore[typeddict-unknown-key]
    monkeypatch.setattr(models, "_cached_llm", lambda _provider, _key: model)
    monkeypatch.setattr(prepare, "get_llm_async", models.get_llm_async)
    refusal = await _refusal(rig, llm_kwargs={"reasoning_effort": "extreme"})
    assert refusal.startswith("reasoning_effort 'extreme' is not a declared level for model ")
    assert refusal.endswith("; declared levels: ['low', 'high']")
    assert model.sent == []


@pytest.mark.parametrize(
    ("stored_id", "refusal"),
    [
        ("missing", "references stored id 'missing', which could not be fetched: Template 'missing' not found."),
        ("list", "response_format: its stored id 'list' rendered to a list, not a JSON object (a JSON Schema)"),
    ],
)
async def test_a_stored_schema_that_is_missing_or_no_object_is_refused(rig: Rig, stored_id: str, refusal: str) -> None:
    model = rig.script()
    assert await _refusal(rig, response_format={"id": stored_id, "kwargs": {}}) == refusal
    assert model.sent == []


async def test_a_stored_schema_that_is_no_json_is_refused(rig: Rig) -> None:
    model = rig.script()
    refusal = await _refusal(rig, response_format={"id": "prose", "kwargs": {}})
    assert refusal.startswith("response_format: its stored id 'prose' did not render to valid JSON: ")
    assert model.sent == []


async def test_a_stored_schema_is_the_one_the_answer_is_given_by(rig: Rig) -> None:
    rig.script(answer(tool_calls=[{"id": "c1", "name": "Colour", "args": {"name": "blue"}}]))
    answered = await rig.call(input={"text": "hi"}, response_format={"id": "colour", "kwargs": {}})
    assert answered == {"name": "blue"}
