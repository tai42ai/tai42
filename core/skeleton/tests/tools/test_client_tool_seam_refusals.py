"""The ``run_tool`` seam's refusal of a call reaches the model through the client-tool handle.

A call the tier fence refuses, one the bound identity's authorization denies, one of a tool deleted
after the handle was bound and one whose connection the acting principal does not hold each raise a
:class:`ClientToolError` in the seam's own words, chained from the seam's typed error, on the
function branch (the tool's own handle) and on the transformed branch (a preset over it). A dispatch
under no door context is a platform fault and leaves the handle raw, and so does the ask park seam's
refusal of a caller ask with no landing: it ends the run that asked, never a tool error the model reads.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.providers import ConfigFieldSpec, ConnectorDescriptor, ConnectorWay, WayCredential
from tai42_contract.doors import MissingDoorContextError
from tai42_contract.interactions import (
    CallerAskLanding,
    CallerAskNoLanding,
    caller_ask_no_landing_outcome,
    declare_caller_ask_landing,
)
from tai42_contract.tools import ClientTool, ClientToolError

import tai42_skeleton.operations._authority as authority
from tai42_skeleton.app.instance import app
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.interactions.ask.park import resolve_async_continuation
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.errors import ForbiddenError, PermissionDeniedError
from tai42_skeleton.tools.binding import call_connection as call_connection_module
from tai42_skeleton.tools.binding.errors import UnknownToolError

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures(
    "process_app_bound", clean_server.__name__, "preset_use_admitted", "as_the_platform", "preset_manager_restored"
)

_BASE = "refusal_probe"
_PRESET = "refusal_preset"
_BRANCHES = [_BASE, _PRESET]


def _register_base(*, body_asks_its_caller: bool = False, **tool_options: Any) -> None:
    @app.tools.tool(force=True, name=_BASE, **tool_options)
    async def refusal_probe(q: str = "x") -> str:
        """A probe body, reached only past the seam; one that asks its caller parks through the ask seam."""
        if body_asks_its_caller:
            resolve_async_continuation("caller")
        return q


def _within_handles(
    body: Callable[[dict[str, ClientTool]], Awaitable[None]], *, body_asks_its_caller: bool = False, **tool_options: Any
) -> None:
    """Run ``body`` over the probe's handle and its preset's, under an app context serving both."""

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            _register_base(body_asks_its_caller=body_asks_its_caller, **tool_options)
            await app.preset_manager.register(_PRESET, _BASE, {}, [], "The probe, through a preset")
            handles = await app.tools.get_client_tools(_BRANCHES)
            await body({handle.name: handle for handle in handles})

    asyncio.run(run())


async def _refused_in_the_seams_words(handle: ClientTool, refusal: type[Exception]) -> ClientToolError:
    with pytest.raises(ClientToolError) as caught:
        await handle.invoke({"q": "x"})
    cause = caught.value.__cause__
    assert isinstance(cause, refusal)
    assert str(caught.value) == str(cause)
    assert caught.value.tool_name == handle.name
    return caught.value


async def _authorized(*_args: Any) -> None:
    """The bound identity's authorization, admitting: the stand-in identity is not what the test proves."""


@pytest.mark.usefixtures("door_context")
@pytest.mark.parametrize("branch", _BRANCHES)
def test_a_call_the_tier_fence_refuses(branch: str, monkeypatch: pytest.MonkeyPatch):
    async def _non_admin() -> Any:
        return type("_Caller", (), {"is_admin": False})()

    monkeypatch.setattr(authority, "resolve_caller", _non_admin)

    async def body(handles: dict[str, ClientTool]) -> None:
        refused = await _refused_in_the_seams_words(handles[branch], ForbiddenError)
        assert "may be run only by an administrator" in str(refused)

    _within_handles(body, tier="fenced")


@pytest.mark.usefixtures("door_context")
@pytest.mark.parametrize("branch", _BRANCHES)
def test_a_call_the_identitys_authorization_denies(branch: str, monkeypatch: pytest.MonkeyPatch):
    async def _deny(_identity: Any, key: str, _arguments: dict[str, Any]) -> None:
        raise PermissionDeniedError(f"access denied: {key} is not permitted")

    async def body(handles: dict[str, ClientTool]) -> None:
        monkeypatch.setattr(app._tool_binding, "_bound_execution_identity", lambda: object())
        monkeypatch.setattr(app._tool_binding, "_authorize_execution_dispatch", _deny)
        refused = await _refused_in_the_seams_words(handles[branch], PermissionDeniedError)
        assert str(refused) == f"access denied: {branch} is not permitted"

    _within_handles(body)


@pytest.mark.usefixtures("door_context")
@pytest.mark.parametrize("branch", _BRANCHES)
def test_a_call_of_a_tool_deleted_after_the_handle_was_bound(branch: str, monkeypatch: pytest.MonkeyPatch):
    async def body(handles: dict[str, ClientTool]) -> None:
        monkeypatch.setattr(app._tool_binding, "_bound_execution_identity", lambda: object())
        monkeypatch.setattr(app._tool_binding, "_authorize_execution_dispatch", _authorized)
        app.tools.remove_tool(branch)
        refused = await _refused_in_the_seams_words(handles[branch], UnknownToolError)
        assert str(refused) == f"unknown tool: {branch}"

    _within_handles(body)


@pytest.mark.usefixtures("door_context")
@pytest.mark.parametrize("branch", _BRANCHES)
def test_a_call_whose_connection_the_acting_principal_does_not_hold(branch: str, monkeypatch: pytest.MonkeyPatch):
    words = "you hold no connection of Acme: connect one first"

    async def _none_held(
        connector_id: str, principal: str | None, connection: str | None = None, **_admitted: Any
    ) -> Any:
        raise ConnectionRefusedByResolverError(words)

    monkeypatch.setattr(call_connection_module, "resolve_connection", _none_held)
    # The probe is this module's: its ``tools`` row names the connector ``acme``.
    monkeypatch.setattr(Manifest, "connector_of_module", lambda self, module: "acme" if module == __name__ else None)
    registry.reset_registry()
    key = ConfigFieldSpec(key="token", label="Token", target="env", secret=True)
    registry.register_connector(
        InstalledConnector(
            item="acme",
            plugin="acme",
            display_name="Acme",
            connector=ConnectorDescriptor(
                id="acme",
                category="other",
                ways=[ConnectorWay(id="key", label="Key", credential=WayCredential(kind="form", fields=[key]))],
            ),
        )
    )

    async def body(handles: dict[str, ClientTool]) -> None:
        refused = await _refused_in_the_seams_words(handles[branch], ConnectionRefusedByResolverError)
        assert str(refused) == words

    try:
        _within_handles(body)
    finally:
        registry.reset_registry()


@pytest.mark.parametrize("branch", _BRANCHES)
def test_a_dispatch_under_no_door_context_leaves_the_handle_raw(branch: str):
    async def body(handles: dict[str, ClientTool]) -> None:
        with pytest.raises(MissingDoorContextError) as caught:
            await handles[branch].invoke({"q": "x"})
        assert not isinstance(caught.value, ClientToolError)

    _within_handles(body)


@pytest.mark.usefixtures("door_context")
@pytest.mark.parametrize("branch", _BRANCHES)
def test_the_park_seams_caller_ask_refusal_leaves_the_handle_raw(branch: str):
    async def body(handles: dict[str, ClientTool]) -> None:
        with (
            declare_caller_ask_landing(CallerAskLanding(can_land=False, label="chat")),
            pytest.raises(CallerAskNoLanding) as caught,
        ):
            await handles[branch].invoke({"q": "x"})
        assert not isinstance(caught.value, ClientToolError)
        assert caught.value.outcome == caller_ask_no_landing_outcome("chat")

    _within_handles(body, body_asks_its_caller=True)
