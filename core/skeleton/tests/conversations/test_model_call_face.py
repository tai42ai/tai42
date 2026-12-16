"""The model call's arguments a route's target exposes, read off the tools facet: a tool declaring the run kind
``model-call`` and presets over it.

A preset is read as the dispatch reads it, from its base tool's declaration; a preset that bakes ``thread`` no longer
exposes it, and one with an input map exposes what its input schema describes.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.app import tai42_app

from tai42_skeleton.app.instance import app
from tai42_skeleton.conversations.turn.model_call import ModelCallFace, model_call_face
from tai42_skeleton.manifest import Manifest

from .._fakes.mcp_surface import clean_server

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]

tai42_app.bind(app)

_MANIFEST = {"tools": [{"title": "run-kinds", "module": "tests.app._fixtures.run_kind_tools"}]}
_QUESTION_SCHEMA = {
    "type": "object",
    "properties": {"question": {"type": "string"}},
    "required": ["question"],
    "additionalProperties": False,
}


def test_the_face_is_read_from_the_declaration_through_presets() -> None:
    async def read() -> dict[str, ModelCallFace | None]:
        async with app.app_context(Manifest.model_validate(_MANIFEST)):
            await app.preset_manager.register("saved_call", "model_call_job", {}, [], "d")
            await app.preset_manager.register("thread_baked", "model_call_job", {"thread": "kept"}, [], "d")
            await app.preset_manager.register(
                "mapped_call",
                "model_call_job",
                {},
                [],
                "d",
                input_schema=_QUESTION_SCHEMA,
                input_map="{input: {text: .question}}",
            )
            names = ["model_call_job", "saved_call", "thread_baked", "mapped_call", "plain_job"]
            return {name: await model_call_face(name) for name in names}

    assert asyncio.run(read()) == {
        "model_call_job": ModelCallFace(input=True, thread=True),
        "saved_call": ModelCallFace(input=True, thread=True),
        "thread_baked": ModelCallFace(input=True, thread=False),
        "mapped_call": ModelCallFace(input=False, thread=False),
        "plain_job": None,
    }
