"""Facet forwarding: each ``tai42_contract.app`` facet is a thin view
that forwards to its feature's impl collaborator (``ToolBinding``,
``AgentBinding``, ``BackendHolder``, the extension registry, ``HttpSurface``) or
to the app's remaining private members. These assert every facet method and
property delegates to the right target with the right arguments.
"""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel
from tai42_contract.app import DeclaredRouteMetadata
from tai42_contract.extensions import ExtensionKind
from tai42_contract.presets import PresetBody
from tai42_contract.storage import ObjectStat, Storage
from tests._route_door import TEST_ROUTES_DOOR

import tai42_skeleton.monitoring
from tai42_skeleton.app.facets import (
    AdminFacet,
    AgentsFacet,
    BackendsFacet,
    BackupFacet,
    ConfigFacet,
    ConnectorsFacet,
    ExtensionsFacet,
    HttpFacet,
    InteractionsFacet,
    LifecycleFacet,
    MonitoringFacet,
    PresetsFacet,
    SandboxesFacet,
    StatesFacet,
    StorageFacet,
    SubAppFacet,
    ToolsFacet,
    VersioningFacet,
    WebhookVerifiersFacet,
)
from tai42_skeleton.app.media_facet import MediaFacet
from tai42_skeleton.exceptions.exceptions import TaiValidationError


def _app() -> MagicMock:
    app = MagicMock()
    # Async collaborator methods must be awaitable.
    for name in ("get_tool", "has_tool", "get_tools", "get_client_tools", "run_tool"):
        setattr(app._tool_binding, name, AsyncMock(return_value=f"{name}-result"))
    app._run_tool_reload = AsyncMock(return_value="_run_tool_reload-result")
    return app


class _Storage(Storage):
    """Minimal concrete ``Storage`` used as a real ``type[Storage]`` sentinel for
    the storage-facet forwarding assertion."""

    async def load(self, path: str) -> str: ...
    async def list(self, directory: str | None = None) -> list[str]: ...
    async def upload(self, path: str, content: str) -> None: ...
    async def delete(self, path: str) -> None: ...
    async def delete_dir(self, path: str) -> None: ...
    async def stat(self, path: str) -> ObjectStat: ...
    async def load_range(self, path: str, start: int, length: int) -> bytes: ...


def _noop() -> None: ...


# -- ToolsFacet ---------------------------------------------------------------


def test_tools_facet_sync_forwarding():
    app = _app()
    f = ToolsFacet(app)
    # Each facet method both forwards the call AND returns the collaborator's result.
    assert f.tool("a", force=True, name="n") is app._tool_binding.tool.return_value
    app._tool_binding.tool.assert_called_once_with("a", force=True, name="n")
    assert f.toolkit("tk", name="n") is app._tool_binding.toolkit.return_value
    app._tool_binding.toolkit.assert_called_once_with("tk", name="n")
    assert f.tool_title("fn") is app._tool_binding.tool_title.return_value
    app._tool_binding.tool_title.assert_called_once_with("fn")
    assert f.remove_tool("x") is app._tool_binding.remove_tool.return_value
    app._tool_binding.remove_tool.assert_called_once_with("x")
    assert f.register_tool_info("i", [["ext"]]) is app._tool_binding.register_tool_info.return_value
    app._tool_binding.register_tool_info.assert_called_once_with("i", [["ext"]])
    assert f.unregister_tool_info("i") is app._tool_binding.unregister_tool_info.return_value
    app._tool_binding.unregister_tool_info.assert_called_once_with("i")
    assert f.unregister_tool_base("b") is app._tool_binding.unregister_tool_base.return_value
    app._tool_binding.unregister_tool_base.assert_called_once_with("b")


def test_tools_facet_base_of_is_branch_mcp_bound_names_forwarding():
    app = _app()
    f = ToolsFacet(app)
    assert f.base_of("wv_exta") is app._tool_binding.base_of.return_value
    app._tool_binding.base_of.assert_called_once_with("wv_exta")
    assert f.is_branch("wv_exta") is app._tool_binding.is_branch.return_value
    app._tool_binding.is_branch.assert_called_once_with("wv_exta")
    assert f.mcp_bound_names("svc") is app._tool_binding.mcp_bound_names.return_value
    app._tool_binding.mcp_bound_names.assert_called_once_with("svc")


def test_tools_and_presets_facets_share_one_tier_registry():
    # The tools-facet ``register_tier`` / ``tier`` and the presets-facet
    # ``register_registration_tier`` / ``registration_tier`` forward to the SAME
    # ``_registration_tier_registry`` object — one registry, two facet names, no copy.
    app = _app()
    tools = ToolsFacet(app)
    presets = PresetsFacet(app)

    tools.register_tier("base", "fenced")
    app._registration_tier_registry.register.assert_called_once_with("base", "fenced")
    assert tools.tier("base") is app._registration_tier_registry.get.return_value

    presets.register_registration_tier("other", "secret")
    app._registration_tier_registry.register.assert_called_with("other", "secret")
    assert presets.registration_tier("other") is app._registration_tier_registry.get.return_value


async def test_tools_facet_async_forwarding():
    app = _app()
    f = ToolsFacet(app)
    assert await f.get_tool("k") == "get_tool-result"
    app._tool_binding.get_tool.assert_awaited_once_with("k")
    assert await f.has_tool("k") == "has_tool-result"
    app._tool_binding.has_tool.assert_awaited_once_with("k")
    assert await f.get_tools() == "get_tools-result"
    assert await f.get_client_tools(["a"]) == "get_client_tools-result"
    app._tool_binding.get_client_tools.assert_awaited_once_with(["a"])
    assert await f.run_tool("k", {"x": 1}) == "run_tool-result"
    app._tool_binding.run_tool.assert_awaited_once_with(
        "k", {"x": 1}, offload_sync=False, continues_chain=None, extras=None
    )


# -- AgentsFacet --------------------------------------------------------------


def test_agents_facet_forwarding():
    app = _app()
    f = AgentsFacet(app)
    assert f.agent("n", {"agents"}, {"tai42/crash_resume": True}) is app._agent_binding.agent.return_value
    app._agent_binding.agent.assert_called_once_with("n", {"agents"}, {"tai42/crash_resume": True})
    assert f.get_agent("n") is app._agent_binding.get_agent.return_value
    app._agent_binding.get_agent.assert_called_once_with("n")
    assert f.all_agents() is app._agent_binding.all_agents.return_value
    app._agent_binding.all_agents.assert_called_once_with()


# -- WebhookVerifiers / Backup / Versioning / Presets facets ------------------


def test_webhook_verifiers_facet_forwarding():
    app = _app()
    f = WebhookVerifiersFacet(app)
    assert f.register("n", "verifier") is app._webhook_verifier_registry.register.return_value  # pyright: ignore[reportArgumentType]
    app._webhook_verifier_registry.register.assert_called_once_with("n", "verifier")
    assert f.get("n") is app._webhook_verifier_registry.get.return_value
    app._webhook_verifier_registry.get.assert_called_once_with("n")


async def test_backup_facet_forwarding():
    app = _app()
    # ``import_section`` is async on the registry, so the facet awaits it.
    app._backup_registry.import_section = AsyncMock(return_value="import-section-result")
    f = BackupFacet(app)

    def _importer(payload: object) -> None: ...

    result = f.register_section("n", _noop, _importer, secret=True)
    assert result is app._backup_registry.register_section.return_value
    app._backup_registry.register_section.assert_called_once_with("n", _noop, _importer, secret=True)
    assert f.sections() is app._backup_registry.sections.return_value
    app._backup_registry.sections.assert_called_once_with()
    assert f.export_section("n") is app._backup_registry.export_section.return_value
    app._backup_registry.export_section.assert_called_once_with("n")
    assert await f.import_section("n", {"p": 1}) == "import-section-result"
    app._backup_registry.import_section.assert_called_once_with("n", {"p": 1})


def test_versioning_facet_forwarding():
    app = _app()
    app._versioned_store = "vs"
    assert VersioningFacet(app).store == "vs"


async def test_presets_facet_forwarding():
    app = _app()
    app._preset_store = "ps"
    app._preset_bind = AsyncMock(return_value="bound")
    f = PresetsFacet(app)
    assert f.store == "ps"
    result = await f.bind("base", {"k": 1}, name="p", description="d")
    assert result == "bound"
    app._preset_bind.assert_awaited_once_with(
        "base",
        {"k": 1},
        name="p",
        description="d",
        output_schema=None,
        input_schema=None,
        input_map=None,
        output_map=None,
    )


async def test_presets_facet_bind_threads_input_schema_and_maps():
    app = _app()
    app._preset_bind = AsyncMock(return_value="bound")
    f = PresetsFacet(app)
    await f.bind(
        "base", {}, name="p", description="d", input_schema={"type": "object"}, input_map="{x: .y}", output_map="."
    )
    app._preset_bind.assert_awaited_once_with(
        "base",
        {},
        name="p",
        description="d",
        output_schema=None,
        input_schema={"type": "object"},
        input_map="{x: .y}",
        output_map=".",
    )


def test_presets_facet_input_schema_and_tier_forwarding():
    app = _app()
    f = PresetsFacet(app)
    f.register_input_schema_support("base", "support")  # pyright: ignore[reportArgumentType]
    app._input_schema_support_registry.register.assert_called_once_with("base", "support")
    assert f.input_schema_support("base") is app._input_schema_support_registry.get.return_value
    app._input_schema_support_registry.get.assert_called_once_with("base")
    f.register_registration_tier("base", "fenced")
    app._registration_tier_registry.register.assert_called_once_with("base", "fenced")
    assert f.registration_tier("base") is app._registration_tier_registry.get.return_value
    app._registration_tier_registry.get.assert_called_once_with("base")


async def test_presets_facet_list_active_bodies_validates_each_raw_body(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    app = _app()
    raw = {
        "a": (
            3,
            PresetBody(base_tool="echo", description="d", fixed_kwargs={"x": 1}, extensions=[["exta"]]).model_dump(),
        ),
    }
    app._versioned_store = MagicMock()
    app._versioned_store.list_active_version_and_body = AsyncMock(return_value=raw)
    f = PresetsFacet(app)
    bodies = await f.list_active_bodies()
    # The body-only projection of the one batched versioned read for the "preset" kind,
    # each raw body validated into a typed PresetBody.
    app._versioned_store.list_active_version_and_body.assert_awaited_once_with("preset")
    assert set(bodies) == {"a"}
    assert isinstance(bodies["a"], PresetBody)
    assert bodies["a"].base_tool == "echo"
    assert bodies["a"].fixed_kwargs == {"x": 1}
    assert bodies["a"].extensions == [["exta"]]


# -- BackendsFacet ------------------------------------------------------------


def test_backends_facet_forwarding():
    app = _app()
    app._backend_holder.backend = "the-backend"
    f = BackendsFacet(app)
    assert f.register_backend(cls=None) is app._backend_holder.register_backend.return_value
    app._backend_holder.register_backend.assert_called_once_with(None)
    assert f.backend == "the-backend"


# -- StorageFacet -------------------------------------------------------------


def test_storage_facet_forwarding():
    app = _app()
    app._resource_manager = "rm"
    f = StorageFacet(app)
    assert f.register_storage(_Storage) is app._register_storage.return_value
    app._register_storage.assert_called_once_with(_Storage)
    assert f.resource_manager == "rm"


# -- MediaFacet ---------------------------------------------------------------


async def test_media_facet_forwarding():
    app = _app()
    app._media_ingest_media = AsyncMock(return_value="ingested")
    app._media_bind_media = AsyncMock(return_value="bound")
    app._media_read_media = AsyncMock(return_value="read")
    f = MediaFacet(app)
    source = MagicMock()
    origin = MagicMock()
    assert (
        await f.ingest_media(
            source=source,
            kind_hint="image",
            declared_mime="image/png",
            filename="p.png",
            declared_size=10,
            origin=origin,
        )
        == "ingested"
    )
    app._media_ingest_media.assert_awaited_once_with(
        source=source,
        kind_hint="image",
        declared_mime="image/png",
        filename="p.png",
        declared_size=10,
        origin=origin,
    )
    assert await f.bind_media("mid", origin=origin) == "bound"
    app._media_bind_media.assert_awaited_once_with("mid", origin=origin)
    assert await f.read_media("mid", max_bytes=10) == "read"
    app._media_read_media.assert_awaited_once_with("mid", max_bytes=10)


# -- MonitoringFacet ----------------------------------------------------------


def test_monitoring_facet_forwarding(monkeypatch):
    recorded = MagicMock()
    monkeypatch.setattr(tai42_skeleton.monitoring, "register_monitoring", recorded)
    f = MonitoringFacet(_app())
    f.register_monitoring(_noop)
    recorded.assert_called_once_with(_noop)


def test_monitoring_facet_active_returns_the_registered_backend(monkeypatch):
    backend = MagicMock()
    monkeypatch.setattr(tai42_skeleton.monitoring, "get_monitoring", lambda: backend)
    f = MonitoringFacet(_app())
    assert f.active is backend


# -- ExtensionsFacet ----------------------------------------------------------


def test_extensions_facet_forwarding():
    app = _app()
    f = ExtensionsFacet(app)
    assert f.extension(None, kind=ExtensionKind.WRAPPER, name="x") is app._extension_registry.extension.return_value
    app._extension_registry.extension.assert_called_once_with(
        None,
        kind=ExtensionKind.WRAPPER,
        name="x",
        requires_body_locality=False,
        pauses=False,
        declares_output_schema=False,
        config_schema=None,
    )
    assert f.available_extensions() is app._extension_registry.available_extensions.return_value
    app._extension_registry.available_extensions.assert_called_once_with()


def test_extensions_facet_validate_combo_valid_delegates_to_registry():
    app = _app()
    registry = app._extension_registry
    registry.available_extensions.return_value = [{"name": "exta"}, {"name": "extb"}]
    registry.validate = MagicMock()
    f = ExtensionsFacet(app)
    # A known combo passes the unknown-name check and delegates to the registry's
    # non-stackable-kind validation.
    f.validate_combo(["exta"])
    registry.validate.assert_called_once_with(["exta"])


def test_extensions_facet_validate_combo_unknown_name_raises_validation_error():
    app = _app()
    registry = app._extension_registry
    registry.available_extensions.return_value = [{"name": "exta"}]
    registry.validate = MagicMock()
    f = ExtensionsFacet(app)
    with pytest.raises(TaiValidationError) as exc:
        f.validate_combo(["ghost", "also_missing"])
    # Every unknown name is reported, and the registry's own validation is never
    # reached once an unknown name is found.
    assert "ghost" in str(exc.value)
    assert "also_missing" in str(exc.value)
    registry.validate.assert_not_called()


def test_extensions_facet_validate_combo_non_stackable_clash_raises_validation_error():
    app = _app()
    registry = app._extension_registry
    registry.available_extensions.return_value = [{"name": "exta"}, {"name": "extb"}]
    registry.validate = MagicMock(side_effect=TaiValidationError("non-stackable kinds clash"))
    f = ExtensionsFacet(app)
    with pytest.raises(TaiValidationError):
        f.validate_combo(["exta", "extb"])


# -- ConnectorsFacet ----------------------------------------------------------


def test_connectors_facet_forwarding():
    app = _app()
    app._token_store = "ts"
    f = ConnectorsFacet(app)
    assert f.register_connector("descriptor") is app._register_connector.return_value  # pyright: ignore[reportArgumentType]
    app._register_connector.assert_called_once_with("descriptor")
    assert f.token_store == "ts"


async def test_connectors_facet_resolve_connection_auth_forwarding():
    app = _app()
    app._resolve_connection_auth = AsyncMock(return_value="resolved")
    f = ConnectorsFacet(app)
    assert await f.resolve_connection_auth("conn", "prov", "sub") == "resolved"
    app._resolve_connection_auth.assert_awaited_once_with("conn", "prov", "sub")


# -- TaiMCP._resolve_connection_auth (the real facade body) -------------------
# The forwarding test above mocks the method; these exercise the ACTUAL body. It
# reads only its arguments and module-level collaborators (never ``self``), so an
# unbound call with a stand-in ``self`` drives the real implementation.


async def test_resolve_connection_auth_body_fails_close_before_resolution_without_identity(monkeypatch):
    # Fail-close chokepoint: with no execution identity bound the body refuses
    # BEFORE any resolution, so an identity-less door never gets a token injected.
    import tai42_skeleton.authz.execution_identity as exec_id_mod
    import tai42_skeleton.connectors.runtime.resolver as resolver_mod
    from tai42_skeleton.app.server import TaiMCP

    monkeypatch.setattr(exec_id_mod, "get_execution_identity", lambda: None)

    async def _must_not_resolve(*args: object, **kwargs: object) -> object:
        raise AssertionError("resolution must not run before the identity fail-close")

    monkeypatch.setattr(resolver_mod, "resolve_managed_auth", _must_not_resolve)

    with pytest.raises(RuntimeError, match="no execution identity"):
        await TaiMCP._resolve_connection_auth(cast("TaiMCP", MagicMock()), "conn", "prov", "sub")


async def test_resolve_connection_auth_body_maps_managed_auth_wrapping_every_channel_in_secretstr(monkeypatch):
    # Under a bound identity a resolved ManagedAuth maps to a ResolvedConnectionAuth
    # with the OAuth access_token plus every static env/headers channel value wrapped
    # in SecretStr; resolution runs with refresh allowed.
    from pydantic import SecretStr

    import tai42_skeleton.authz.execution_identity as exec_id_mod
    import tai42_skeleton.connectors.runtime.resolver as resolver_mod
    from tai42_skeleton.app.server import TaiMCP
    from tai42_skeleton.authz.identity import CallerIdentity
    from tai42_skeleton.connectors.runtime.resolver import ManagedAuth

    monkeypatch.setattr(exec_id_mod, "get_execution_identity", lambda: CallerIdentity(user_id="svc"))

    captured: dict[str, object] = {}

    async def _resolve(connection_id: str, provider_id: str, sub_service: str, *, allow_refresh: bool) -> ManagedAuth:
        captured["args"] = (connection_id, provider_id, sub_service, allow_refresh)
        return ManagedAuth(access_token="tok", env={"E": "e-val"}, headers={"H": "h-val"})

    monkeypatch.setattr(resolver_mod, "resolve_managed_auth", _resolve)

    result = await TaiMCP._resolve_connection_auth(cast("TaiMCP", MagicMock()), "conn", "prov", "sub")
    assert result is not None
    assert isinstance(result.access_token, SecretStr)
    assert result.access_token.get_secret_value() == "tok"
    assert isinstance(result.env["E"], SecretStr)
    assert result.env["E"].get_secret_value() == "e-val"
    assert isinstance(result.headers["H"], SecretStr)
    assert result.headers["H"].get_secret_value() == "h-val"
    assert captured["args"] == ("conn", "prov", "sub", True)


async def test_resolve_connection_auth_body_returns_none_for_a_no_inject_connection(monkeypatch):
    # A no-inject connection resolves (under the bound identity) to no ManagedAuth;
    # the body maps that None straight through to None (inject nothing).
    import tai42_skeleton.authz.execution_identity as exec_id_mod
    import tai42_skeleton.connectors.runtime.resolver as resolver_mod
    from tai42_skeleton.app.server import TaiMCP
    from tai42_skeleton.authz.identity import CallerIdentity

    monkeypatch.setattr(exec_id_mod, "get_execution_identity", lambda: CallerIdentity(user_id="svc"))

    async def _resolve(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(resolver_mod, "resolve_managed_auth", _resolve)

    result = await TaiMCP._resolve_connection_auth(cast("TaiMCP", MagicMock()), "conn", "prov", "sub")
    assert result is None


# -- SandboxesFacet -----------------------------------------------------------


def test_sandboxes_facet_forwarding():
    app = _app()
    app._sandbox_holder.sandbox = "the-sandbox"
    app._sandbox_holder.require.return_value = "required-sandbox"
    f = SandboxesFacet(app)
    assert f.register_sandbox("cls") is app._sandbox_holder.register_sandbox.return_value  # pyright: ignore[reportArgumentType]
    app._sandbox_holder.register_sandbox.assert_called_once_with("cls")
    assert f.sandbox == "the-sandbox"
    assert f.require_sandbox() == "required-sandbox"


def test_sandboxes_facet_sandbox_policy_resolves_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # The accessor returns the SAME resolved policy the holder binds to the kit, read
    # through the ONE shared resolver — and is callable with no provider registered.
    from tai42_contract.sandbox import SandboxPolicy

    import tai42_skeleton.sandbox.policy as policy_mod

    resolved = SandboxPolicy(egress="internal", isolation="vm", scrub_transcript=True, durable=False)
    monkeypatch.setattr(policy_mod, "resolve_sandbox_policy", lambda: resolved)
    f = SandboxesFacet(_app())
    assert f.sandbox_policy() == resolved


# -- InteractionsFacet --------------------------------------------------------


def test_interactions_facet_ask_returns_the_helper():
    from tai42_skeleton.interactions.helper import ask as helper_ask

    f = InteractionsFacet(_app())
    assert f.ask is helper_ask


# -- HttpFacet ----------------------------------------------------------------


def test_http_facet_forwarding():
    app = _app()
    f = HttpFacet(app)
    assert f.middleware(cls=None, opt=1) is app._http_surface.middleware.return_value
    app._http_surface.middleware.assert_called_once_with(None, opt=1)
    route_result = f.custom_route(
        "/p",
        ["GET"],
        name="n",
        include_in_schema=False,
        summary="P",
        tags=["t"],
        response_model=None,
        door=TEST_ROUTES_DOOR.name,
    )
    assert route_result is app._http_surface.custom_route.return_value
    app._http_surface.custom_route.assert_called_once_with(
        "/p",
        ["GET"],
        "n",
        False,
        door=TEST_ROUTES_DOOR.name,
        summary="P",
        tags=["t"],
        response_model=None,
        request_model=None,
        query_model=None,
        authed=None,
        destructive=False,
        action=None,
        self_service=False,
        any_authenticated=False,
        pre_auth=False,
        declared=None,
        no_body_reason=None,
        enveloped=True,
        success_media_types=None,
    )


def test_http_facet_forwards_the_query_model():
    """A door's ``query_model`` — the model whose fields the emitter publishes as ``in: query``
    parameters — reaches the impl surface as the class itself, so the emitted spec describes the
    query the door reads at the edge."""

    class _Query(BaseModel):
        token: str

    app = _app()
    f = HttpFacet(app)
    f.custom_route(
        "/p",
        ["DELETE"],
        summary="P",
        tags=["t"],
        response_model=None,
        action="write",
        query_model=_Query,
        door=TEST_ROUTES_DOOR.name,
    )
    _, kwargs = app._http_surface.custom_route.call_args
    assert kwargs["query_model"] is _Query


def test_http_facet_forwards_declared():
    """A native route's ``declared`` metadata (the contract-typed
    :class:`DeclaredRouteMetadata`) reaches the impl surface unchanged, so a native
    ``/api`` handler can declare its OpenAPI behavioral properties through the seam."""
    app = _app()
    f = HttpFacet(app)
    declared = DeclaredRouteMetadata(reload_gated=True, reads_body=True, error_statuses=(400, 401), success_status=201)
    f.custom_route(
        "/p",
        ["POST"],
        summary="P",
        tags=["t"],
        response_model=None,
        action="write",
        declared=declared,
        door=TEST_ROUTES_DOOR.name,
    )
    _, kwargs = app._http_surface.custom_route.call_args
    assert kwargs["declared"] is declared


def test_http_facet_forwards_enveloped():
    """A route's ``enveloped`` flag — whether the success body is wrapped in the
    ``{"data": ...}`` envelope or is the model's schema directly — reaches the impl
    surface unchanged, so a raw non-enveloped body is declared through the seam."""

    class _Body(BaseModel):
        status: str

    app = _app()
    f = HttpFacet(app)
    f.custom_route(
        "/p",
        ["POST"],
        summary="P",
        tags=["t"],
        response_model=_Body,
        action="write",
        enveloped=False,
        door=TEST_ROUTES_DOOR.name,
    )
    _, kwargs = app._http_surface.custom_route.call_args
    assert kwargs["enveloped"] is False


# -- LifecycleFacet -----------------------------------------------------------


def test_lifecycle_facet_forwarding():
    app = _app()
    f = LifecycleFacet(app)
    assert f.on_startup(_noop) is app._on_startup.return_value
    app._on_startup.assert_called_once_with(_noop)
    assert f.on_shutdown(_noop) is app._on_shutdown.return_value
    app._on_shutdown.assert_called_once_with(_noop)
    assert f.on_reload(_noop) is app._on_reload.return_value
    app._on_reload.assert_called_once_with(_noop)


async def test_lifecycle_facet_waiting_on_fleet_work_is_the_current_partys_recorded_wait(
    monkeypatch: pytest.MonkeyPatch,
):
    from tai42_skeleton.app import reload_gate

    events: list[str] = []

    class _Party:
        def wait(self) -> None:
            events.append("wait")

        def stop_waiting(self) -> None:
            events.append("stop_waiting")

    monkeypatch.setattr(reload_gate, "gate_party", _Party)
    async with LifecycleFacet(_app()).waiting_on_fleet_work():
        events.append("body")
    assert events == ["wait", "body", "stop_waiting"]


# -- AdminFacet ---------------------------------------------------------------


def test_admin_facet_sync_forwarding():
    app = _app()
    app._live_manifest = {"live": True}
    f = AdminFacet(app)
    assert f.tool_reloader("kind") is app._tool_reloader.return_value
    app._tool_reloader.assert_called_once_with("kind")
    assert f.list_failed_mcps() is app._list_failed_mcps.return_value
    app._list_failed_mcps.assert_called_once_with()
    assert f.live_mcp_status() is app._live_mcp_status.return_value
    app._live_mcp_status.assert_called_once_with()
    assert f.live_manifest == {"live": True}


async def test_admin_facet_reload_door_forwarding():
    app = _app()
    for name in ("_reload_mcp", "_deregister_mcp", "_reload_config", "_reload_failed_mcps"):
        setattr(app, name, AsyncMock(return_value=f"{name}-result"))
    f = AdminFacet(app)
    assert await f.reload_mcp("t") == "_reload_mcp-result"
    app._reload_mcp.assert_awaited_once_with("t")
    assert await f.deregister_mcp("t") == "_deregister_mcp-result"
    app._deregister_mcp.assert_awaited_once_with("t")
    assert await f.reload_config() == "_reload_config-result"
    app._reload_config.assert_awaited_once_with()
    assert await f.reload_failed_mcps() == "_reload_failed_mcps-result"
    app._reload_failed_mcps.assert_awaited_once_with()


async def test_admin_facet_run_tool_reload_forwarding():
    app = _app()
    f = AdminFacet(app)
    assert await f.run_tool_reload("k", "reload", "n") == "_run_tool_reload-result"
    app._run_tool_reload.assert_awaited_once_with("k", "reload", "n")


def test_admin_facet_live_manifest_typed_forwards_to_require_live_manifest():
    app = _app()
    f = AdminFacet(app)
    assert f.live_manifest_typed is app._require_live_manifest.return_value
    app._require_live_manifest.assert_called_once_with()


# -- ConfigFacet / SubAppFacet ------------------------------------------------


def test_config_facet_forwarding():
    app = _app()
    app._config_manager = "cm"
    assert ConfigFacet(app).config_manager == "cm"


def test_sub_app_facet_forwarding():
    app = _app()
    app._mcp_sub_app_router = "router"
    assert SubAppFacet(app).mcp_sub_app_router == "router"


async def test_states_facet_forwarding():
    app = _app()
    svc = MagicMock()
    for name in (
        "list_declarations",
        "get_declaration",
        "put_declaration",
        "delete_declaration",
        "stats",
        "list_templates",
        "get_template",
        "put_template",
        "delete_template",
        "list_attachments",
        "attach",
        "update_attachment_declarations",
        "detach",
        "read",
        "replace",
        "merge",
        "apply",
        "erase",
        "fold",
        "list_subjects",
        "search",
        "writes",
        "prune_expired",
        "consumers",
        "restore_aliases",
        "restore_records",
    ):
        setattr(svc, name, AsyncMock(return_value=f"{name}-result"))
    app._states_service = svc
    f = StatesFacet(app)

    assert await f.list_declarations() == "list_declarations-result"
    assert await f.read("s", "subj") == "read-result"  # type: ignore[arg-type]
    svc.read.assert_awaited_once_with("s", "subj")
    assert await f.apply("s", "subj", [], op_id="o", origin="orig") == "apply-result"  # type: ignore[arg-type]
    svc.apply.assert_awaited_once_with("s", "subj", [], op_id="o", origin="orig")
    assert await f.attach("s", "m", "body") == "attach-result"  # type: ignore[arg-type]
    svc.attach.assert_awaited_once_with("s", "m", "body", skip_reconcilers=False)

    assert (
        await f.update_attachment_declarations("s", "m", {"n": 1}, options={"x": 2})
        == "update_attachment_declarations-result"
    )  # type: ignore[arg-type]
    svc.update_attachment_declarations.assert_awaited_once_with(
        "s", "m", {"n": 1}, options={"x": 2}, skip_reconcilers=False
    )

    # the register/context seams are sync forwards
    f.register_attach_validator("v")  # type: ignore[arg-type]
    svc.register_attach_validator.assert_called_once_with("v")
    f.register_attach_reconciler("r")  # type: ignore[arg-type]
    svc.register_attach_reconciler.assert_called_once_with("r")
    f.register_consumer_lister("consumer", "lister")  # type: ignore[arg-type]
    svc.register_consumer_lister.assert_called_once_with("consumer", "lister")
    f.register_template_seed("doc")  # type: ignore[arg-type]
    svc.register_template_seed.assert_called_once_with("doc")
    svc.context.return_value = "ctx"
    assert f.context() == "ctx"
