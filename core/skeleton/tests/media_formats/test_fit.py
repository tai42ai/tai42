"""The check that a tool fits a conversion: the formats, the argument that takes the file, the output, the sharing."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from enum import StrEnum
from typing import Any, Literal

import pytest
from tai42_contract.connectors.models import ConnectorRef
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_contract.media_formats import MediaConversionDeclare
from tai42_kit.media import MediaBlock

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.media_formats.fit import check_everyone_may_run, check_fit
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.tools.naming import normalized_name

from .._coroutine_running import run_within
from .._fakes.mcp_surface import clean_server, presets_and_tools_removed_after
from .._fakes.mounted_deployment import MountedDeployment, deployment
from .._fakes.owned_tools import PRESET_WITH_BRANCH, RELAY_TOOLS, bind_preset, serve_relay
from .._fakes.remote_mcp_tool import SERVER_TITLE, TOOL_NAME, WireClient, remote_tool, served, tool_result
from ..connectors.conftest import form_descriptor, installed

__all__ = ["clean_server", "deployment", "presets_and_tools_removed_after"]

pytestmark = pytest.mark.usefixtures("process_app_bound", clean_server.__name__)

_PDF = "application/pdf"
_TEXT = "text/plain"
_PNG = "image/png"

_NOT_A_STRING = "does not give Text: it states a result that is not a string."
_NOT_A_FILE = "does not give PNG image: it states a result that is not a file."


class _Mode(StrEnum):
    FAST = "fast"
    EXACT = "exact"


def _one(document: str) -> str:
    return document


def _several(document: str, query: str | None = None, pages: int = 1) -> str:
    return document


def _beside_fixed_values(
    document: str,
    size: Literal["a4", "a5"] = "a4",
    mode: _Mode = _Mode.FAST,
    other: _Mode | None = None,
    only: Literal["x"] = "x",
) -> str:
    return document


def _optional(document: str | None = None) -> str:
    return document or ""


def _none(count: int = 0, mode: _Mode = _Mode.FAST, either: int | str = 0) -> str:
    return ""


def _two_required(document: str, pages: int, language: str) -> str:
    return document


def _unstated(document: str):
    return document


def _media(document: str) -> MediaBlock:
    raise NotImplementedError


def _text_or_media(document: str) -> str | MediaBlock:
    raise NotImplementedError


def _object(document: str) -> dict[str, Any]:
    return {"result": document}


def _number(document: str) -> int:
    return len(document)


def _maybe_text(document: str) -> str | None:
    return document


def _declared(
    tool: str, to_format: str = _TEXT, file_argument: str | None = None, from_format: str = _PDF
) -> MediaConversionDeclare:
    return MediaConversionDeclare(from_format=from_format, to_format=to_format, tool=tool, file_argument=file_argument)


def _refused(refusal: BadRequestError) -> tuple[str, str]:
    """The refusal's sentence and the field it is about."""
    return str(refusal), str((refusal.extra or {}).get("field"))


async def _answer(declared: MediaConversionDeclare, *, for_everyone: bool = False) -> str | tuple[str, str]:
    """The argument that takes the file, or the refusal's sentence and the field it is about."""
    try:
        return await check_fit(declared, for_everyone=for_everyone)
    except BadRequestError as exc:
        return _refused(exc)


def _checked(
    fn: Callable[..., Any], to_format: str = _TEXT, file_argument: str | None = None, from_format: str = _PDF
) -> str | tuple[str, str]:
    """:func:`_answer` for ``fn`` registered as the tool ``acme_ocr``."""
    answers: list[str | tuple[str, str]] = []

    async def body() -> None:
        instance.app.tools.tool(fn, name="acme_ocr", force=True)
        answers.append(await _answer(_declared("acme_ocr", to_format, file_argument, from_format)))

    run_within(instance.app.app_context(Manifest.model_validate({})), body)
    return answers[0]


@pytest.mark.parametrize(
    ("fn", "named", "taken"),
    [
        (_one, None, "document"),
        (_one, "document", "document"),
        (_several, "query", ("acme_ocr also requires document, and it is given only the file.", "tool")),
        (_several, "document", "document"),
        (_several, None, ("Name which of document, query gets the file.", "file_argument")),
        (_several, "text", ("acme_ocr has no string input named text.", "file_argument")),
        (_several, "pages", ("acme_ocr has no string input named pages.", "file_argument")),
        (_beside_fixed_values, None, "document"),
        (_beside_fixed_values, "mode", ("acme_ocr has no string input named mode.", "file_argument")),
        (_optional, None, "document"),
        (_none, None, ("acme_ocr has no string input for the file.", "tool")),
        (
            _two_required,
            "document",
            ("acme_ocr also requires pages, language, and it is given only the file.", "tool"),
        ),
    ],
)
def test_the_file_goes_into_one_string_argument(
    fn: Callable[..., Any], named: str | None, taken: str | tuple[str, str]
) -> None:
    assert _checked(fn, file_argument=named) == taken


@pytest.mark.parametrize(
    ("fn", "for_text", "for_picture"),
    [
        (_one, None, _NOT_A_FILE),
        (_unstated, None, None),
        (_media, None, None),
        (_text_or_media, None, None),
        (_object, _NOT_A_STRING, _NOT_A_FILE),
        (_number, _NOT_A_STRING, _NOT_A_FILE),
        (_maybe_text, _NOT_A_STRING, _NOT_A_FILE),
    ],
)
def test_the_stated_output_is_a_string_for_text_and_none_for_another_format(
    fn: Callable[..., Any], for_text: str | None, for_picture: str | None
) -> None:
    for to_format, refused in ((_TEXT, for_text), (_PNG, for_picture)):
        assert _checked(fn, to_format) == ("document" if refused is None else (f"acme_ocr {refused}", "tool"))


@pytest.mark.parametrize(
    ("from_format", "to_format", "refused"),
    [
        ("application/rtf", _TEXT, ("application/rtf is not a format this deployment accepts.", "from_format")),
        (_PDF, "application/rtf", ("application/rtf is not a format this deployment accepts.", "to_format")),
        (_PDF, _PDF, ("The two formats are the same.", "to_format")),
    ],
)
def test_formats_not_offered_or_equal_are_refused_by_their_field(
    from_format: str, to_format: str, refused: tuple[str, str]
) -> None:
    assert _checked(_unstated, to_format, from_format=from_format) == refused


_REMOTE_INPUT = {
    "type": "object",
    "properties": {"document": {"type": "string"}, "size": {"type": "string", "enum": ["a4", "a5"]}},
    "required": ["document"],
    "additionalProperties": False,
}
_REMOTE_OBJECT = {"type": "object", "properties": {"result": {"type": "string"}}, "required": ["result"]}


@pytest.mark.parametrize(
    ("output_schema", "for_text", "for_picture"),
    [
        ({**_REMOTE_OBJECT, "x-fastmcp-wrap-result": True}, None, _NOT_A_FILE),
        (_REMOTE_OBJECT, _NOT_A_STRING, _NOT_A_FILE),
        (None, None, None),
    ],
    ids=["a string under the wrap flag", "an object with a field result", "unstated"],
)
def test_a_mounted_servers_tool_is_read_as_one_of_the_deployment(
    output_schema: dict[str, Any] | None, for_text: str | None, for_picture: str | None
) -> None:
    async def body() -> None:
        async with served(_REMOTE_INPUT, WireClient(tool_result()), output_schema=output_schema) as name:
            for to_format, refused in ((_TEXT, for_text), (_PNG, for_picture)):
                expected = "document" if refused is None else (f"{name} {refused}", "tool")
                assert await _answer(_declared(name, to_format)) == expected

    asyncio.run(body())


def _connector_acts_for_this_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Manifest, "connector_of_module", lambda _self, module: "acme" if module == __name__ else None)


def _bind_server_tool(properties: dict[str, Any], managed: ConnectorRef | None) -> str:
    """Bind a manifest entry's server tool of ``properties``; its bound name."""
    entry = TaiMCPConfig(title=SERVER_TITLE, config=MCPConfig(type="http", url="http://x/mcp"), managed=managed)
    binding = instance.app._tool_binding
    binding._require_manifest().replace_mcp([entry])
    binding.mcp_tools(entry, [remote_tool({"type": "object", "properties": properties})])
    return normalized_name(SERVER_TITLE, TOOL_NAME)


def test_the_connection_the_platform_adds_is_no_input_for_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    _connector_acts_for_this_module(monkeypatch)

    async def body() -> None:
        with registry.registrations_fresh():
            registry.register_connector(installed(form_descriptor("acme", "mail"), cardinality="many"))
            instance.app.tools.tool(_one, name="acme_ocr", force=True)
            remote = _bind_server_tool({"document": {"type": "string"}}, ConnectorRef(connector_id="acme"))
            for name in ("acme_ocr", remote):
                assert "connection" in (await instance.app.tools.get_tool(name)).parameters["properties"]
                assert await _answer(_declared(name)) == "document"
                assert await _answer(_declared(name, file_argument="connection")) == (
                    f"{name} has no string input named connection.",
                    "file_argument",
                )

    run_within(instance.app.app_context(Manifest.model_validate({})), body)


def test_a_connection_argument_of_the_tools_own_is_an_input_like_any_other() -> None:
    async def body() -> None:
        name = _bind_server_tool({"document": {"type": "string"}, "connection": {"type": "string"}}, None)
        assert await _answer(_declared(name)) == (
            "Name which of document, connection gets the file.",
            "file_argument",
        )
        assert await _answer(_declared(name, file_argument="connection")) == "connection"

    run_within(instance.app.app_context(Manifest.model_validate({})), body)


_NOBODYS = {"visibility": "private", "shared_with": None}
_BOBS = {"visibility": "shared", "shared_with": ["bob"]}
_EVERYONES = {"visibility": "shared", "shared_with": "*"}


async def _sharing_refusal(tool: str) -> tuple[str, str] | None:
    try:
        await check_everyone_may_run(tool)
    except BadRequestError as exc:
        return _refused(exc)
    return None


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
@pytest.mark.parametrize("ownership", [_NOBODYS, _BOBS], ids=["private", "shared with one"])
def test_a_preset_and_its_branch_are_for_everyone_once_shared_with_everyone(ownership: dict[str, Any]) -> None:
    async def body() -> None:
        await bind_preset("mine", **ownership)
        await bind_preset("ours", **_EVERYONES)
        refused = ("Share mine with everyone first: this conversion is for everyone.", "tool")
        assert [await _sharing_refusal(tool) for tool in ("mine", "mine_exta")] == [refused, refused]
        assert [await _sharing_refusal(tool) for tool in ("ours", "ours_exta", "vault")] == [None, None, None]

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


@pytest.mark.parametrize("ownership", [_NOBODYS, _BOBS], ids=["private", "shared with one"])
def test_a_custom_connectors_tool_is_refused_for_everyone_by_the_connectors_name(
    deployment: MountedDeployment, ownership: dict[str, Any]
) -> None:
    serve_relay(deployment, **ownership)

    async def body() -> None:
        refused = ("Share relay with everyone first: this conversion is for everyone.", "tool")
        assert [await _sharing_refusal(tool) for tool in RELAY_TOOLS] == [refused, refused]

    run_within(deployment.serving(), body)


def test_a_custom_connectors_tool_is_for_everyone_once_shared_with_everyone(deployment: MountedDeployment) -> None:
    serve_relay(deployment, **_EVERYONES)

    async def body() -> None:
        assert [await _sharing_refusal(tool) for tool in RELAY_TOOLS] == [None, None]

    run_within(deployment.serving(), body)


def test_an_installed_connectors_tool_is_for_everyone(deployment: MountedDeployment) -> None:
    async def body() -> None:
        assert await _sharing_refusal("acme__send") is None

    run_within(deployment.serving(), body)


@pytest.mark.usefixtures("versioning_pg", presets_and_tools_removed_after.__name__)
def test_the_sharing_is_asked_of_the_list_for_everyone_alone() -> None:
    async def body() -> None:
        instance.app.tools.tool(_one, name="vault", force=True)
        await bind_preset("mine")
        refused = ("Share mine with everyone first: this conversion is for everyone.", "tool")
        assert await _answer(_declared("mine"), for_everyone=False) == "document"
        assert await _answer(_declared("mine"), for_everyone=True) == refused

    run_within(
        instance.app.app_context(Manifest.model_validate({"extensions_modules": ["tests.presets._ext_fixtures"]})), body
    )
