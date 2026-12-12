"""The pipeline collaborator of a serving process: the live surface the validation reads through.

``ServingSideChecks`` lists the served bases and dry-runs a combo through ``app.extensions``, and
checks an ``api_tools`` curation against the committed operation faces.
"""

from __future__ import annotations

import pytest
from tai42_contract.manifest import ApiToolsConfig

from tai42_skeleton.app.instance import app
from tai42_skeleton.config.service.serving_side import ServingSideChecks
from tai42_skeleton.operations.registry import operation_registry
from tai42_skeleton.tools.binding.errors import ExtensionComboRefusedError

from .._coroutine_running import run_within
from .._fakes.combo_check_app import booted_check_app
from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures(clean_server.__name__)


def test_a_curation_naming_committed_faces_passes() -> None:
    async def body() -> None:
        face = operation_registry.all()[0].face_name
        ServingSideChecks(app).check_curation(ApiToolsConfig(include=[face]))
        ServingSideChecks(app).check_curation(ApiToolsConfig(exclude=[face]))

    run_within(booted_check_app(), body)


@pytest.mark.parametrize(
    ("curation", "config"),
    [
        ("include", ApiToolsConfig(include=["ghost"])),
        ("exclude", ApiToolsConfig(exclude=["ghost"])),
        ("include", ApiToolsConfig(enabled=False, include=["ghost"])),
    ],
)
def test_a_curation_naming_no_face_is_refused(curation: str, config: ApiToolsConfig) -> None:
    async def body() -> None:
        with pytest.raises(ValueError, match=rf"^api_tools\.{curation} names no operation face: \['ghost'\]"):
            ServingSideChecks(app).check_curation(config)

    run_within(booted_check_app(), body)


def test_the_served_bases_are_the_extensions_facets() -> None:
    async def body() -> None:
        assert await ServingSideChecks(app).served_bases() == await app.extensions.served_bases()

    run_within(booted_check_app(), body)


def test_a_combo_refusal_comes_through_the_extensions_facet_unchanged() -> None:
    async def body() -> None:
        echo = await app.tools.get_tool("echo")
        with pytest.raises(ExtensionComboRefusedError) as caught:
            ServingSideChecks(app).check_combo("echo", [{"name": "refusing", "config": {"label": "x"}}], base=echo)
        assert str(caught.value) == "extension 'refusing' on tool 'echo' cannot bind: bad label"

    run_within(booted_check_app(), body)
