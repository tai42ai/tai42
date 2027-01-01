"""A save of a manifest that extends a tool it shows nothing binds is refused; every other is stored, and starts.

Each case is a document before and after one write, saved through its door on the booted app, and what a
start on the saved document does. ``acme`` is an MCP server listing ``send`` and ``read``.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast
from unittest.mock import AsyncMock

import mcp
import pytest
from tai42_kit.utils.data import dump_manifest

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import BadRequestError, ConflictError, UpstreamError
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations.manifest import api_tools as api_tools_ops
from tai42_skeleton.operations.manifest import runtime as runtime_ops
from tai42_skeleton.operations.manifest import sections as section_ops

from .._fakes.combo_check_app import EXTENSIONS_MODULE, TOOLS_MODULE, LiveStore, live_store
from .._fakes.mcp_surface import clean_server, presets_and_tools_removed_after, remove_every_surface_tool

pytestmark = pytest.mark.usefixtures(
    clean_server.__name__,
    live_store.__name__,
    presets_and_tools_removed_after.__name__,
    "ownership_gate_off",
    "admin_caller",
)

_COMBOS = [[{"name": "labelled", "config": {"label": "z"}}]]
_SEND = {"acme__send": _COMBOS}
_ECHO = {"echo": _COMBOS}

_LIST_TOOLS = {"list_tools": _COMBOS}
_UPDATE_MANIFEST = {"update_manifest": _COMBOS}
_OPERATION_NAMED_TOOLS_MODULE = "tests.app._fixtures.tools_named_as_an_operation"

type Document = dict[str, Any]


def _tools(**rest: Any) -> Document:
    return {"title": "a", "module": TOOLS_MODULE, **rest}


def _acme(**rest: Any) -> Document:
    return {"title": "acme", "config": {"type": "http", "url": "http://x/mcp"}, **rest}


def _document(*servers: Document, tools: Document | None = None, **rest: Any) -> Document:
    return {
        "extensions_modules": [EXTENSIONS_MODULE],
        "tools": [tools or _tools(include=["echo"])],
        "mcp": list(servers),
        **rest,
    }


def _with_lifecycle_module(**rest: Any) -> Document:
    return {"lifecycle_modules": [EXTENSIONS_MODULE, TOOLS_MODULE], **rest}


async def _mcp_config(document: Document) -> Any:
    return await section_ops.set_mcp_config(document["mcp"])


async def _exclude_operation(document: Document) -> Any:
    return await api_tools_ops.update_api_tools(exclude_add=document["api_tools"]["exclude"])


async def _no_longer_include_operation(document: Document) -> Any:
    return await api_tools_ops.update_api_tools(include_remove=list(document["api_tools"]["extensions"]))


async def _whole(document: Document) -> Any:
    return await runtime_ops.update_manifest(dump_manifest(cast("Any", document)))


@dataclass(frozen=True)
class _Save:
    before: Document
    after: Document
    door: Callable[[Document], Awaitable[Any]]


_REFUSED = {
    "extensions added to a tool already excluded": (
        _Save(
            _document(_acme(exclude=["acme__send"])),
            _document(_acme(exclude=["acme__send"], extensions=_SEND)),
            _mcp_config,
        ),
        "invalid mcp config: mcp[acme].extensions[acme__send]: the tool is on the exclude list of mcp[acme]",
    ),
    "a new server with an excluded, extended tool": (
        _Save(_document(), _document(_acme(exclude=["acme__send"], extensions=_SEND)), _mcp_config),
        "invalid mcp config: mcp[acme].extensions[acme__send]: the tool is on the exclude list of mcp[acme]",
    ),
    "a server's include without its extended tool": (
        _Save(
            _document(_acme(include=["acme__read"])),
            _document(_acme(include=["acme__read"], extensions=_SEND)),
            _whole,
        ),
        "invalid manifest: mcp[acme].extensions[acme__send]: the include list of mcp[acme] does not name the tool",
    ),
    "a module's include without its extended tool": (
        _Save(_document(), _document(tools=_tools(include=["echo"], extensions={"other": _COMBOS})), _whole),
        "invalid manifest: tools[a].extensions[other]: the include list of tools[a] does not name the tool",
    ),
    "a module's exclude with its extended tool": (
        _Save(_document(), _document(tools=_tools(exclude=["echo"], extensions=_ECHO)), _whole),
        "invalid manifest: tools[a].extensions[echo]: the tool is on the exclude list of tools[a]",
    ),
    "an excluded operation": (
        _Save(
            _document(),
            _document(api_tools={"exclude": ["list_tools"], "extensions": {"list_tools": _COMBOS}}),
            _whole,
        ),
        "invalid manifest: api_tools.extensions[list_tools]: the tool is on the exclude list of api_tools",
    ),
    "an extended operation excluded beside a module with no include": (
        _Save(
            _document(tools=_tools(), api_tools={"include": [], "exclude": [], "extensions": _LIST_TOOLS}),
            _document(tools=_tools(), api_tools={"include": [], "exclude": ["list_tools"], "extensions": _LIST_TOOLS}),
            _exclude_operation,
        ),
        "invalid api_tools config: api_tools.extensions[list_tools]: the tool is on the exclude list of api_tools",
    ),
    "an extended operation excluded beside a lifecycle module": (
        _Save(
            _with_lifecycle_module(api_tools={"include": [], "exclude": [], "extensions": _LIST_TOOLS}),
            _with_lifecycle_module(api_tools={"include": [], "exclude": ["list_tools"], "extensions": _LIST_TOOLS}),
            _exclude_operation,
        ),
        "invalid api_tools config: api_tools.extensions[list_tools]: the tool is on the exclude list of api_tools",
    ),
    "the operations' tools switched off beside a module with no include": (
        _Save(
            _document(tools=_tools(), api_tools={"extensions": _LIST_TOOLS}),
            _document(tools=_tools(), api_tools={"enabled": False, "extensions": _LIST_TOOLS}),
            _whole,
        ),
        "invalid manifest: api_tools.extensions[list_tools]: the tool is an operation's and api_tools.enabled is false",
    ),
    "an authority-changing operation no longer included beside a module with no include": (
        _Save(
            _document(
                tools=_tools(),
                api_tools={"include": ["update_manifest"], "exclude": [], "extensions": _UPDATE_MANIFEST},
            ),
            _document(tools=_tools(), api_tools={"include": [], "exclude": [], "extensions": _UPDATE_MANIFEST}),
            _no_longer_include_operation,
        ),
        "invalid api_tools config: api_tools.extensions[update_manifest]: the tool is authority-changing (tier 2) and "
        "is off the default surface",
    ),
}

_STORED = {
    "an extended tool on both lists of its server": (
        _Save(
            _document(_acme(include=["acme__send"], extensions=_SEND)),
            _document(_acme(include=["acme__send"], exclude=["acme__send"], extensions=_SEND)),
            _mcp_config,
        ),
        "acme__send_labelled",
    ),
    "an operation the api_tools include does not name": (
        _Save(
            _document(),
            _document(api_tools={"include": ["get_manifest"], "extensions": {"list_tools": _COMBOS}}),
            _whole,
        ),
        "list_tools_labelled",
    ),
    "api_tools extends a module's tool": (
        _Save(_document(), _document(api_tools={"include": ["list_tools"], "extensions": _ECHO}), _whole),
        "echo_labelled",
    ),
    "a server's entry extends a module's tool": (
        _Save(_document(), _document(_acme(include=["acme__read"], extensions=_ECHO)), _whole),
        "echo_labelled",
    ),
    "api_tools extends a lifecycle module's tool": (
        _Save(
            _document(),
            _with_lifecycle_module(api_tools={"extensions": _ECHO}),
            _whole,
        ),
        "echo_labelled",
    ),
    "a module extends its own tool of an excluded operation's name": (
        _Save(
            _document(),
            _document(
                tools={"title": "a", "module": _OPERATION_NAMED_TOOLS_MODULE, "extensions": _LIST_TOOLS},
                api_tools={"exclude": ["list_tools"]},
            ),
            _whole,
        ),
        "list_tools_labelled",
    ),
    "a server includes a name it does not serve": (
        _Save(_document(), _document(_acme(include=["send"], extensions={"send": _COMBOS})), _whole),
        None,
    ),
}


@pytest.fixture(params=[True, False], ids=["server up", "server down"])
def listing(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    schema = {"type": "object", "properties": {}}
    tools = [mcp.types.Tool(name=name, inputSchema=schema) for name in ("send", "read")]
    probe = AsyncMock(return_value=tools) if request.param else AsyncMock(side_effect=ConnectionError("down"))
    monkeypatch.setattr(app, "_probe_mcp", probe)


async def _started_names(document: Document) -> set[str]:
    await remove_every_surface_tool()
    async with app.app_context(Manifest.model_validate(document)):
        return set(await app.tools.get_tools())


async def _save(store: LiveStore, save: _Save) -> None:
    store.manifest = copy.deepcopy(save.before)
    async with app.app_context(Manifest.model_validate(save.before)):
        await save.door(copy.deepcopy(save.after))


@pytest.mark.usefixtures("listing")
@pytest.mark.parametrize(("save", "refusal"), _REFUSED.values(), ids=_REFUSED)
def test_a_document_that_shows_nothing_binds_its_extended_tool_is_not_stored(
    live_store: LiveStore, save: _Save, refusal: str
) -> None:
    with pytest.raises(BadRequestError) as caught:
        asyncio.run(_save(live_store, save))
    assert str(caught.value).startswith(f"{refusal}, so the server would not start; ")
    assert (live_store.manifest, live_store.manifest_writes) == (save.before, 0)

    with pytest.raises(TaiValidationError, match="not found in server"):
        asyncio.run(_started_names(save.after))


@pytest.mark.usefixtures("listing")
@pytest.mark.parametrize(("save", "branch"), _STORED.values(), ids=_STORED)
def test_a_document_that_starts_is_stored(
    live_store: LiveStore, request: pytest.FixtureRequest, save: _Save, branch: str | None
) -> None:
    asyncio.run(_save(live_store, save))
    assert live_store.manifest_writes == 1

    names = asyncio.run(_started_names(save.after))
    if branch is not None and not (branch.startswith("acme__") and "server down" in request.node.name):
        assert branch in names


@pytest.mark.parametrize("lists", [{"exclude": ["acme__send"]}, {"include": ["acme__read"]}])
def test_unpicking_a_served_extended_tool_is_refused_with_its_holders(
    live_store: LiveStore, monkeypatch: pytest.MonkeyPatch, lists: Document
) -> None:
    schema = {"type": "object", "properties": {}}
    tools = [mcp.types.Tool(name=name, inputSchema=schema) for name in ("send", "read")]
    monkeypatch.setattr(app, "_probe_mcp", AsyncMock(return_value=tools))
    save = _Save(_document(_acme(extensions=_SEND)), _document(_acme(extensions=_SEND, **lists)), _mcp_config)

    with pytest.raises(ConflictError) as caught:
        asyncio.run(_save(live_store, save))
    assert str(caught.value) == "acme: acme__send is used by:\n- tool-extensions map entry for 'acme__send'"
    assert live_store.manifest_writes == 0


@pytest.mark.usefixtures("versioning_pg")
@pytest.mark.parametrize("lists", [{"exclude": ["acme__send"]}, {"include": ["acme__read"]}])
def test_unpicking_a_tool_with_its_extension_is_refused_while_a_preset_is_built_on_its_branch(
    live_store: LiveStore, monkeypatch: pytest.MonkeyPatch, lists: Document
) -> None:
    schema = {"type": "object", "properties": {}}
    tools = [mcp.types.Tool(name=name, inputSchema=schema) for name in ("send", "read")]
    monkeypatch.setattr(app, "_probe_mcp", AsyncMock(return_value=tools))
    before = _document(_acme(extensions=_SEND))

    async def body() -> None:
        live_store.manifest = copy.deepcopy(before)
        async with app.app_context(Manifest.model_validate(before)):
            await preset_ops.create_preset(
                name="relay",
                base_tool="acme__send_labelled",
                description="d",
                fixed_kwargs={},
                extensions=[],
                output_schema=None,
            )
            await _mcp_config(_document(_acme(**lists)))

    with pytest.raises(ConflictError) as caught:
        asyncio.run(body())
    assert str(caught.value) == ("acme: acme__send is used by:\n- preset 'relay' has base tool 'acme__send_labelled'")
    assert (live_store.manifest, live_store.manifest_writes) == (before, 0)


@pytest.mark.usefixtures("versioning_pg")
@pytest.mark.parametrize("loaded", [True, False], ids=["server loaded", "server not loaded"])
@pytest.mark.parametrize("base", ["acme__send", "acme__send_labelled"])
def test_an_unpick_under_a_preset_is_refused_whether_or_not_the_worker_loaded_the_server(
    live_store: LiveStore, monkeypatch: pytest.MonkeyPatch, base: str, loaded: bool
) -> None:
    schema = {"type": "object", "properties": {}}
    tools = [mcp.types.Tool(name=name, inputSchema=schema) for name in ("send", "read")]
    monkeypatch.setattr(app, "_probe_mcp", AsyncMock(return_value=tools))
    before = _document(_acme(extensions=_SEND))

    async def body() -> None:
        live_store.manifest = copy.deepcopy(before)
        async with app.app_context(Manifest.model_validate(before)):
            await preset_ops.create_preset(
                name="relay", base_tool=base, description="d", fixed_kwargs={}, extensions=[], output_schema=None
            )
        if not loaded:
            monkeypatch.setattr(app, "_probe_mcp", AsyncMock(side_effect=ConnectionError("down")))
        async with app.app_context(Manifest.model_validate(before)):
            await _mcp_config(_document(_acme(exclude=["acme__send"])))

    refusal = f"preset 'relay' has base tool '{base}'" if loaded else "the server did not list its tools"
    with pytest.raises(ConflictError if loaded else UpstreamError, match=refusal):
        asyncio.run(body())
    assert (live_store.manifest, live_store.manifest_writes) == (before, 0)


_BROKEN = _document(_acme(exclude=["acme__send"], extensions=_SEND))


@pytest.mark.usefixtures("listing")
@pytest.mark.parametrize("listing", [True], ids=["server up"], indirect=True)
@pytest.mark.parametrize(
    "repaired",
    [_document(_acme(extensions=_SEND)), _document(_acme(exclude=["acme__send"]))],
    ids=["the tool off the exclude list", "its extensions removed"],
)
def test_a_stored_document_that_does_not_start_takes_its_repair_and_no_other_save(
    live_store: LiveStore, repaired: Document
) -> None:
    async def body() -> None:
        async with app.app_context(Manifest.model_validate(_document())):
            live_store.manifest = copy.deepcopy(_BROKEN)
            with pytest.raises(
                BadRequestError, match=r"^invalid tools config: mcp\[acme\]\.extensions\[acme__send\]: "
            ):
                await section_ops.add_tools_entries([_tools(include=["echo"], extensions=_ECHO)], replace=True)
            assert live_store.manifest == _BROKEN

            await _mcp_config(repaired)
            assert live_store.manifest == repaired

    asyncio.run(body())
