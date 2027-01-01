"""The media format operations: the formats, the list for everyone, each person's own list, and their refusals."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from tai42_contract.errors import OperationError
from tai42_contract.media_formats import MediaConversion

from tai42_skeleton.access_control.feature_reach import readable_feature_tags
from tai42_skeleton.app import instance
from tai42_skeleton.media_formats import fit
from tai42_skeleton.operations import _authority
from tai42_skeleton.operations import media_formats as ops
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
)
from tai42_skeleton.routers import media_formats as router
from tai42_skeleton.tools import dispatch_gate

from .._coroutine_running import run_within
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.caller_reach import CALLER, bound_caller
from .._fakes.mcp_surface import clean_server, presets_and_tools_removed_after
from .._fakes.media_conversion_lists import PDF, TEXT, ConversionLists, conversion_lists
from .._fakes.mounted_deployment import MountedDeployment, deployment
from .._fakes.owned_tools import PRESET_WITH_BRANCH, bind_preset, serve_relay
from .._fakes.ownership_check import every_role_reads_every_feature, set_ownership_gate
from .._fakes.resolved_caller import resolve_caller_as_admin, resolve_caller_as_editor
from .._http_requests import json_request
from .._http_responses import response_json

__all__ = ["clean_server", "conversion_lists", "deployment", "presets_and_tools_removed_after"]

pytestmark = pytest.mark.usefixtures(
    "process_app_bound", "versioning_pg", clean_server.__name__, presets_and_tools_removed_after.__name__
)

_SHARE_FIRST = "Share {name} with everyone first: this conversion is for everyone."

_OWN_WRITES = (
    lambda tool: ops.declare_my_media_conversion(PDF, TEXT, tool),
    lambda tool: ops.set_default_my_media_conversion(PDF, TEXT, tool),
    lambda tool: ops.remove_my_media_conversion(PDF, TEXT, tool),
)
_WRITES_FOR_EVERYONE = (
    lambda tool: ops.declare_media_conversion(PDF, TEXT, tool),
    lambda tool: ops.set_default_media_conversion(PDF, TEXT, tool),
    lambda tool: ops.remove_media_conversion(PDF, TEXT, tool),
)


def _ocr(document: str) -> str:
    return document


def _several(document: str, query: str | None = None) -> str:
    return document


def _booted(body: Callable[[], Awaitable[None]]) -> None:
    """Run ``body`` on a deployment with the tools ``acme_ocr``, ``acme_reader`` and ``acme_search``."""

    async def with_tools() -> None:
        for name, fn in (("acme_ocr", _ocr), ("acme_reader", _ocr), ("acme_search", _several)):
            instance.app.tools.tool(fn, name=name, force=True)
        await body()

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), with_tools)


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    every_role_reads_every_feature(monkeypatch)


@pytest.fixture
def administrator(monkeypatch: pytest.MonkeyPatch, gate_on: None) -> Iterator[None]:
    """``admin1`` acts, an administrator."""
    resolve_caller_as_admin(monkeypatch, ops, _authority)
    with bound_caller_identity("admin1", is_admin=True):
        yield


async def _refused(call: Awaitable[Any], error: type[OperationError]) -> tuple[str, object]:
    """The words ``call`` is refused with as ``error``, and the field they are about."""
    with pytest.raises(error) as caught:
        await call
    return str(caught.value), (caught.value.extra or {}).get("field")


def _shown(conversion: MediaConversion) -> tuple[str | None, str, bool, bool, bool]:
    return conversion.owner, conversion.tool, conversion.is_default, conversion.loaded, conversion.in_reach


async def _listed() -> list[tuple[str | None, str, bool, bool, bool]]:
    return [_shown(each) for each in (await ops.list_media_conversions()).items]


async def test_the_formats_are_given_with_their_label_and_kind() -> None:
    formats = [each.model_dump(mode="json") for each in (await ops.list_media_formats()).items]
    assert {"format": PDF, "label": "PDF", "kind": "document"} in formats
    assert {"format": TEXT, "label": "Text", "kind": "document"} in formats


# -- the two lists -----------------------------------------------------------


def test_a_first_tool_is_its_pairs_default_and_a_later_one_where_asked(
    conversion_lists: ConversionLists, administrator: None
) -> None:
    async def body() -> None:
        first = await ops.declare_media_conversion(PDF, TEXT, "acme_ocr")
        assert (first.file_argument, first.declared_by) == ("document", "admin1")
        assert _shown(first) == (None, "acme_ocr", True, True, True)
        assert (await ops.declare_media_conversion(PDF, TEXT, "acme_reader")).is_default is False
        third = await ops.declare_media_conversion(PDF, TEXT, "acme_search", "document", make_default=True)
        assert third.is_default is True
        assert conversion_lists.of(None) == [("acme_ocr", False), ("acme_reader", False), ("acme_search", True)]

    _booted(body)


def test_the_default_for_everyone_is_set_and_a_conversion_removed(
    conversion_lists: ConversionLists, administrator: None
) -> None:
    conversion_lists.hold(None, "acme_ocr")
    conversion_lists.hold(None, "acme_reader", is_default=False)

    async def body() -> None:
        assert _shown(await ops.set_default_media_conversion(PDF, TEXT, "acme_reader"))[:3] == (
            None,
            "acme_reader",
            True,
        )
        removed = await ops.remove_media_conversion(PDF, TEXT, "acme_ocr")
        assert removed.model_dump() == {"from_format": PDF, "to_format": TEXT, "tool": "acme_ocr"}
        assert conversion_lists.of(None) == [("acme_reader", True)]

    _booted(body)


def test_an_own_list_is_written_beside_the_one_for_everyone(conversion_lists: ConversionLists, gate_on: None) -> None:
    conversion_lists.hold(None, "acme_ocr")

    async def body() -> None:
        with bound_caller_identity("alice"):
            declared = await ops.declare_my_media_conversion(PDF, TEXT, "acme_ocr")
            assert (_shown(declared), declared.declared_by) == (("alice", "acme_ocr", True, True, True), "alice")
            await ops.declare_my_media_conversion(PDF, TEXT, "acme_reader")
            await ops.set_default_my_media_conversion(PDF, TEXT, "acme_reader")
            assert conversion_lists.of("alice") == [("acme_ocr", False), ("acme_reader", True)]
            await ops.remove_my_media_conversion(PDF, TEXT, "acme_ocr")
        assert conversion_lists.of("alice") == [("acme_reader", True)]
        assert conversion_lists.of(None) == [("acme_ocr", True)]

    _booted(body)


def test_a_key_reads_and_writes_its_owners_list(conversion_lists: ConversionLists, gate_on: None) -> None:
    async def body() -> None:
        with bound_caller_identity("key-1", owner="alice"):
            declared = await ops.declare_my_media_conversion(PDF, TEXT, "acme_ocr")
            assert (declared.owner, declared.declared_by) == ("alice", "alice")
            assert await _listed() == [("alice", "acme_ocr", True, True, True)]

    _booted(body)


@pytest.mark.usefixtures("access_control_off")
def test_with_access_control_off_the_one_principal_has_both_lists(conversion_lists: ConversionLists) -> None:
    async def body() -> None:
        await ops.declare_media_conversion(PDF, TEXT, "acme_ocr")
        await ops.declare_my_media_conversion(PDF, TEXT, "acme_reader")
        assert [(owner is None, tool) for owner, tool, *_ in await _listed()] == [
            (True, "acme_ocr"),
            (False, "acme_reader"),
        ]

    _booted(body)


async def test_an_own_write_where_no_principal_acts_changes_no_list(
    conversion_lists: ConversionLists, gate_on: None
) -> None:
    conversion_lists.hold(None, "acme_ocr")
    for write in _OWN_WRITES:
        with pytest.raises(OperationFailedError):
            await write("acme_ocr")
    assert conversion_lists.of(None) == [("acme_ocr", True)]


# -- what a reader is shown --------------------------------------------------


def test_nobody_is_given_another_persons_conversions(conversion_lists: ConversionLists, administrator: None) -> None:
    conversion_lists.hold(None, "acme_ocr")
    conversion_lists.hold("alice", "acme_reader")
    conversion_lists.hold("admin1", "acme_search")

    async def body() -> None:
        assert [row[:2] for row in await _listed()] == [(None, "acme_ocr"), ("admin1", "acme_search")]
        with bound_caller_identity("alice"):
            assert [row[:2] for row in await _listed()] == [(None, "acme_ocr"), ("alice", "acme_reader")]

    _booted(body)


def test_each_conversion_says_whether_its_tool_is_loaded_and_in_the_readers_reach(
    conversion_lists: ConversionLists, gate_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve_caller_as_editor(monkeypatch, _authority)
    monkeypatch.setattr(dispatch_gate, "runs_only_for_an_administrator", lambda _app, name: name == "acme_reader")
    for tool in ("acme_ocr", "mine", "acme_reader", "gone"):
        conversion_lists.hold(None, tool)
    conversion_lists.hold("bob", "acme_ocr")
    asked: list[set[str]] = []

    async def counted(app: Any, names: Any) -> set[str]:
        asked.append(set(names))
        return await dispatch_gate.tools_in_reach(app, names)

    monkeypatch.setattr(ops, "tools_in_reach", counted)

    async def body() -> None:
        await bind_preset("mine")
        with bound_caller_identity("bob"):
            assert await _listed() == [
                (None, "acme_ocr", True, True, True),
                (None, "mine", True, True, False),
                (None, "acme_reader", True, True, False),
                (None, "gone", True, False, False),
                ("bob", "acme_ocr", True, True, True),
            ]
        assert asked == [{"acme_ocr", "mine", "acme_reader"}]
        with bound_caller_identity("alice"):
            assert (None, "mine", True, True, True) in await _listed()

    _booted(body)


def test_a_connectors_tool_is_in_reach_of_whoever_may_use_the_connector(
    conversion_lists: ConversionLists, gate_on: None, deployment: MountedDeployment
) -> None:
    serve_relay(deployment)
    conversion_lists.hold(None, "relay__send")

    async def body() -> None:
        with bound_caller_identity("alice"):
            assert await _listed() == [(None, "relay__send", True, True, True)]
        with bound_caller_identity("bob"):
            assert await _listed() == [(None, "relay__send", True, True, False)]

    run_within(deployment.serving(), body)


def test_a_role_with_no_level_on_tools_reads_both_lists_and_declares_its_own_by_name(
    conversion_lists: ConversionLists, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_ownership_gate(monkeypatch, enable=True)
    for tool in ("acme_ocr", "shared", "private"):
        conversion_lists.hold(None, tool)
    conversion_lists.hold(CALLER, "acme_reader")

    async def body() -> None:
        await bind_preset("shared", visibility="shared", shared_with=[CALLER])
        await bind_preset("private")
        with bound_caller(monkeypatch, {"presets": "read"}):
            assert await readable_feature_tags({"tools", "presets"}) == {"presets"}
            assert await _listed() == [
                (None, "acme_ocr", True, True, True),
                (None, "shared", True, True, True),
                (None, "private", True, True, False),
                (CALLER, "acme_reader", True, True, True),
            ]
            await ops.declare_my_media_conversion(PDF, TEXT, "acme_ocr")
            declared = await ops.declare_my_media_conversion(PDF, TEXT, "acme_search", "document")
            assert (declared.owner, declared.file_argument, declared.in_reach) == (CALLER, "document", True)
        assert conversion_lists.of(CALLER) == [("acme_reader", True), ("acme_ocr", False), ("acme_search", False)]

    _booted(body)


# -- the refusals ------------------------------------------------------------


@pytest.mark.parametrize(
    "declare", [ops.declare_media_conversion, ops.declare_my_media_conversion], ids=["for everyone", "own"]
)
def test_a_declaration_is_refused_by_what_it_is_about(
    conversion_lists: ConversionLists, administrator: None, declare: Callable[..., Awaitable[MediaConversion]]
) -> None:
    async def body() -> None:
        assert await _refused(declare(PDF, TEXT, "gone"), NotFoundError) == ("unknown tool: gone", "tool")
        words, field = await _refused(declare("application/x-acme", TEXT, "acme_ocr"), BadRequestError)
        assert (words, field) == ("application/x-acme is not a format this deployment accepts.", "from_format")
        assert await _refused(declare(PDF, TEXT, "acme_search"), BadRequestError) == (
            "Name which of document, query gets the file.",
            "file_argument",
        )
        assert await _refused(declare(PDF, PDF, "acme_ocr"), BadRequestError) == (
            "The two formats are the same.",
            "to_format",
        )
        assert conversion_lists.rows == []
        await declare(PDF, TEXT, "acme_ocr")
        await _refused(declare(PDF, TEXT, "acme_ocr", make_default=True), ConflictError)
        assert len(conversion_lists.rows) == 1

    _booted(body)


@pytest.mark.parametrize(
    ("route", "path"),
    [
        (router.declare_media_conversion, "/api/media-formats/conversions"),
        (router.declare_my_media_conversion, "/api/media-formats/my-conversions"),
    ],
    ids=["for everyone", "own"],
)
@pytest.mark.parametrize(
    ("from_format", "to_format", "refused"),
    [
        (PDF, PDF, {"error": "The two formats are the same.", "field": "to_format"}),
        ("pdf", TEXT, {"error": "pdf is not a format this deployment accepts.", "field": "from_format"}),
        (PDF, "text", {"error": "text is not a format this deployment accepts.", "field": "to_format"}),
    ],
    ids=["equal", "malformed from-format", "malformed to-format"],
)
def test_the_route_answers_a_refused_format_with_400_and_its_field(
    conversion_lists: ConversionLists,
    administrator: None,
    route: Callable[..., Awaitable[Any]],
    path: str,
    from_format: str,
    to_format: str,
    refused: dict[str, str],
) -> None:
    async def body() -> None:
        given = {"from_format": from_format, "to_format": to_format, "tool": "acme_ocr"}
        response = await route(json_request("POST", path, body=given))
        assert (response.status_code, response_json(response)) == (400, refused)
        assert conversion_lists.rows == []

    _booted(body)


def test_a_tool_out_of_reach_is_refused_as_one_that_is_not_there(
    conversion_lists: ConversionLists, gate_on: None
) -> None:
    async def body() -> None:
        await bind_preset("mine")
        with bound_caller_identity("bob"):
            for tool in ("mine", "gone"):
                refused = await _refused(ops.declare_my_media_conversion(PDF, TEXT, tool), NotFoundError)
                assert refused == (f"unknown tool: {tool}", "tool")

    _booted(body)


def test_a_conversion_that_is_not_declared_is_neither_made_default_nor_removed(
    conversion_lists: ConversionLists, administrator: None
) -> None:
    conversion_lists.hold("alice", "acme_ocr")

    async def body() -> None:
        for write in (*_WRITES_FOR_EVERYONE[1:], *_OWN_WRITES[1:]):
            await _refused(write("acme_ocr"), NotFoundError)
        assert conversion_lists.of("alice") == [("acme_ocr", True)]

    _booted(body)


def test_a_private_preset_is_for_its_owners_list_alone(
    conversion_lists: ConversionLists, gate_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve_caller_as_admin(monkeypatch, ops)
    monkeypatch.setattr(fit, "_file_argument", lambda _declared, _tool: "document")
    monkeypatch.setattr(fit, "_refuse_another_output", lambda _declared, _tool: None)
    refused = (_SHARE_FIRST.format(name="mine"), "tool")

    async def body() -> None:
        await bind_preset("mine")
        with bound_caller_identity("alice", is_admin=True):
            assert await _refused(ops.declare_media_conversion(PDF, TEXT, "mine"), BadRequestError) == refused
            conversion_lists.hold(None, "acme_ocr")
            conversion_lists.hold(None, "mine", is_default=False)
            assert await _refused(ops.set_default_media_conversion(PDF, TEXT, "mine"), BadRequestError) == refused
            assert conversion_lists.of(None) == [("acme_ocr", True), ("mine", False)]
            await ops.declare_my_media_conversion(PDF, TEXT, "mine")
            await ops.set_default_my_media_conversion(PDF, TEXT, "mine")
        assert conversion_lists.of("alice") == [("mine", True)]

    _booted(body)


def test_a_private_connectors_tool_is_for_its_owners_list_alone(
    conversion_lists: ConversionLists,
    gate_on: None,
    deployment: MountedDeployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_relay(deployment)
    resolve_caller_as_admin(monkeypatch, ops)
    monkeypatch.setattr(fit, "_file_argument", lambda _declared, _tool: "document")
    refused = (_SHARE_FIRST.format(name="relay"), "tool")

    async def body() -> None:
        with bound_caller_identity("alice", is_admin=True):
            declared = ops.declare_media_conversion(PDF, TEXT, "relay__send")
            assert await _refused(declared, BadRequestError) == refused
            conversion_lists.hold(None, "relay__send", is_default=False)
            made_default = ops.set_default_media_conversion(PDF, TEXT, "relay__send")
            assert await _refused(made_default, BadRequestError) == refused
            await ops.declare_my_media_conversion(PDF, TEXT, "relay__send")
            await ops.set_default_my_media_conversion(PDF, TEXT, "relay__send")
        assert conversion_lists.of("alice") == [("relay__send", True)]

    run_within(deployment.serving(), body)


async def test_the_writes_for_everyone_are_an_administrators(
    conversion_lists: ConversionLists, gate_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversion_lists.hold(None, "acme_ocr")
    resolve_caller_as_editor(monkeypatch, ops)
    with bound_caller_identity("editor1"):
        for write in _WRITES_FOR_EVERYONE:
            with pytest.raises(ForbiddenError):
                await write("acme_ocr")
    assert conversion_lists.of(None) == [("acme_ocr", True)]


@pytest.mark.usefixtures("access_control_off")
async def test_with_no_database_the_reads_answer_and_the_writes_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    assert (await ops.list_media_formats()).items
    assert (await ops.list_media_conversions()).items == []
    for write in (*_WRITES_FOR_EVERYONE, *_OWN_WRITES):
        with pytest.raises(NotSupportedError) as caught:
            await write("acme_ocr")
        assert caught.value.extra == {"code": "media-formats-not-configured"}
