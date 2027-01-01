"""Facet forwarding: each ``tai42_contract.app`` facet is a thin view
that forwards to its feature's impl collaborator (``ToolBinding``,
``BackendHolder``, the extension registry, ``HttpSurface``) or
to the app's remaining private members. These assert every facet method and
property delegates to the right target with the right arguments.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from pydantic import BaseModel, ValidationError
from tai42_contract.app import DeclaredRouteMetadata
from tai42_contract.channels import AnswerClaim, AnswerClaimOutcome, ReactionClaim
from tai42_contract.extensions import ExtensionKind
from tai42_contract.interactions import FormReactionClosedError, FormReactionHandlerError, FormReactionRequestError
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import PresetBody
from tai42_contract.storage import ObjectStat, Storage
from tai42_contract.tools import RetryLevel
from tai42_contract.versioning import ActiveVersion
from tai42_kit.settings import reset_all_settings
from tests._fakes.rebuild import empty_manifest
from tests._route_door import TEST_ROUTES_DOOR
from tests.app._admitted_request import served_request

import tai42_skeleton.monitoring
from tai42_skeleton.app.channels_facet import ChannelsFacet
from tai42_skeleton.app.connectors_facet import ConnectorsFacet
from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.app.facets import (
    AdminFacet,
    BackendsFacet,
    BackupFacet,
    ConfigFacet,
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
from tai42_skeleton.channels.settings import ChannelsSettings
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.interactions import callback_claim, reaction
from tai42_skeleton.operations import record_target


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
    assert f.tools_beneath("wv_exta") is app._tool_binding.tools_beneath.return_value
    app._tool_binding.tools_beneath.assert_called_once_with("wv_exta")
    assert f.is_branch("wv_exta") is app._tool_binding.is_branch.return_value
    app._tool_binding.is_branch.assert_called_once_with("wv_exta")
    assert f.mcp_bound_names("svc") is app._tool_binding.mcp_bound_names.return_value
    app._tool_binding.mcp_bound_names.assert_called_once_with("svc")


def _settling_every_name_on_itself(app: MagicMock) -> None:
    """``app`` with no preset and no extension branch, its tools facet the real one."""
    app.tools = ToolsFacet(app)
    app.preset_manager.is_registered.return_value = False
    app._tool_binding.base_of.side_effect = lambda name: name


def test_tools_and_presets_facets_share_one_tier_registry():
    # The tools-facet ``register_tier`` / ``tier`` and the presets-facet
    # ``register_registration_tier`` / ``registration_tier`` reach the SAME
    # ``_registration_tier_registry`` object — one registry, two facet names, no copy.
    app = _app()
    _settling_every_name_on_itself(app)
    tools = app.tools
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
    assert await f.get_client_tools(["a"], retry=RetryLevel.NOT_KNOWN) == "get_client_tools-result"
    app._tool_binding.get_client_tools.assert_awaited_once_with(["a"], retry=RetryLevel.NOT_KNOWN)
    assert await f.run_tool("k", {"x": 1}, retry=RetryLevel.NOT_KNOWN) == "run_tool-result"
    app._tool_binding.run_tool.assert_awaited_once_with(
        "k",
        {"x": 1},
        offload_sync=False,
        continues_chain=None,
        extras=None,
        raise_failed_result=False,
        retry=RetryLevel.NOT_KNOWN,
    )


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
    # ``export_section`` and ``import_section`` are async on the registry, so the facet awaits them.
    app._backup_registry.export_section = AsyncMock(return_value="export-section-result")
    app._backup_registry.import_section = AsyncMock(return_value="import-section-result")
    f = BackupFacet(app)

    def _importer(payload: object) -> None: ...

    result = f.register_section("n", _noop, _importer, secret=True)
    assert result is app._backup_registry.register_section.return_value
    app._backup_registry.register_section.assert_called_once_with("n", _noop, _importer, secret=True)
    assert f.sections() is app._backup_registry.sections.return_value
    app._backup_registry.sections.assert_called_once_with()
    assert await f.export_section("n") == "export-section-result"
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
        conversions=None,
    )


async def test_presets_facet_bind_threads_input_schema_maps_and_conversions():
    app = _app()
    app._preset_bind = AsyncMock(return_value="bound")
    f = PresetsFacet(app)
    lines = [ConversionLine(from_format="application/pdf", to_format="text/plain")]
    await f.bind(
        "base",
        {},
        name="p",
        description="d",
        input_schema={"type": "object"},
        input_map="{x: .y}",
        output_map=".",
        conversions=lines,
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
        conversions=lines,
    )


def test_presets_facet_input_schema_and_tier_forwarding():
    app = _app()
    _settling_every_name_on_itself(app)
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
        "a": ActiveVersion(
            record_id=7,
            version=3,
            body=PresetBody(
                base_tool="echo", description="d", fixed_kwargs={"x": 1}, extensions=[["exta"]]
            ).model_dump(),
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


async def test_presets_facet_active_reads_answer_the_record_s_identity_with_its_version_and_body(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    app = _app()
    body = PresetBody(base_tool="echo", description="d")
    stored = ActiveVersion(record_id=7, version=3, body=body.model_dump())
    app._versioned_store = MagicMock()
    app._versioned_store.list_active_version_and_body = AsyncMock(return_value={"a": stored})
    app._versioned_store.get_active_version_and_body = AsyncMock(return_value=stored)
    f = PresetsFacet(app)
    active = ActiveVersion(record_id=7, version=3, body=body)
    assert await f.list_active_versioned_bodies() == {"a": active}
    assert await f.get_active_versioned_body("a") == active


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
    own = MagicMock()
    assert (
        await f.ingest_media(
            source=source,
            kind_hint="image",
            declared_mime="image/png",
            filename="p.png",
            declared_size=10,
            origin=origin,
            own=own,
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
        own=own,
    )
    assert await f.bind_media("mid", origin=origin) == "bound"
    app._media_bind_media.assert_awaited_once_with("mid", origin=origin)
    assert await f.read_media("mid", max_bytes=10) == "read"
    app._media_read_media.assert_awaited_once_with("mid", max_bytes=10)


async def test_media_facet_lets_go_of_what_a_record_no_longer_names(monkeypatch):
    acts: list[tuple[str, str]] = []

    def recorded(act: str):
        async def record(media_id: str, **_: str) -> None:
            acts.append((act, media_id))

        return record

    monkeypatch.setattr(record_target, "let_go_owned_media", recorded("mark"))
    monkeypatch.setattr(record_target, "release_owned_media", recorded("release"))
    monkeypatch.setattr(record_target, "keep_named_media", recorded("keep"))
    f = MediaFacet(_app())
    async with f.record_media_let_go("schedule", "nightly", ["m1", "m2"], ["m2"]):
        acts.append(("write", "nightly"))
    assert acts == [("mark", "m1"), ("write", "nightly"), ("release", "m1")]

    acts.clear()
    with pytest.raises(ConnectionError, match=r"^the store is gone$"):
        async with f.record_media_let_go("schedule", "nightly", ["m1"], []):
            raise ConnectionError("the store is gone")
    assert acts == [("mark", "m1"), ("keep", "m1")]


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
        tool_refs=None,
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


def test_the_connectors_facet_registers_a_connector_and_its_plugins_steps(monkeypatch):
    from tai42_skeleton.connectors import connect_ask_steps, connection_steps
    from tai42_skeleton.connectors.providers import registry

    register_connector, register_steps, register_ask_step = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(registry, "register_connector", register_connector)
    monkeypatch.setattr(connection_steps, "register_connection_steps", register_steps)
    monkeypatch.setattr(connect_ask_steps, "register_connect_ask_step", register_ask_step)
    f = ConnectorsFacet()
    f.register_connector("entry")  # pyright: ignore[reportArgumentType]
    register_connector.assert_called_once_with("entry")
    f.register_connection_steps("acme", "steps")  # pyright: ignore[reportArgumentType]
    register_steps.assert_called_once_with("acme", "steps")
    f.register_connect_ask_step("step")  # pyright: ignore[reportArgumentType]
    register_ask_step.assert_called_once_with("step")


def test_the_connectors_facet_reads_the_one_token_store(monkeypatch):
    from tai42_skeleton.app import connectors_facet

    monkeypatch.setattr(connectors_facet, "token_store", lambda: "ts")
    assert ConnectorsFacet().token_store == "ts"


@pytest.mark.parametrize(
    ("resolver", "args"),
    [
        ("resolve_connection", ("acme", "user:alice", "c1")),
        ("resolve_shared_connection", ("ACME_CONNECTION", "c2")),
        ("resolve_named_connection", ("c3", "user:alice")),
        ("resolve_by_account", ("acme", "acct-1")),
        ("resolve_by_id", ("c4",)),
        ("list_connections", ("acme",)),
    ],
)
async def test_the_connectors_facet_hands_its_arguments_to_each_resolver(monkeypatch, resolver, args):
    import tai42_skeleton.connectors.runtime.resolver as resolver_mod

    resolve = AsyncMock(return_value="resolved")
    monkeypatch.setattr(resolver_mod, resolver, resolve)
    assert await getattr(ConnectorsFacet(), resolver)(*args) == "resolved"
    resolve.assert_awaited_once_with(*args)


async def test_the_connectors_facet_hands_an_error_to_the_connection_service(monkeypatch):
    from tai42_skeleton.connectors.service import connection_service

    write_error = AsyncMock()
    monkeypatch.setattr(connection_service, "write_error", write_error)
    await ConnectorsFacet().write_error("c1", "the token was refused")
    write_error.assert_awaited_once_with("c1", "the token was refused")


async def test_the_shared_resolver_fails_closed_before_any_lookup_without_identity(monkeypatch):
    # With no execution identity bound the shared resolver refuses BEFORE any lookup, so an
    # identity-less door never receives the deployment's credential.
    from tai42_contract.connectors.errors import ConnectionRefusedByResolverError

    import tai42_skeleton.connectors.runtime.resolver as resolver_mod

    monkeypatch.setattr(resolver_mod, "get_execution_identity", lambda: None)

    async def _must_not_load(*args: object, **kwargs: object) -> object:
        raise AssertionError("no lookup runs before the identity fail-close")

    monkeypatch.setattr(resolver_mod, "load_as_stored", _must_not_load)
    with pytest.raises(ConnectionRefusedByResolverError, match="no execution identity bound"):
        await ConnectorsFacet().resolve_shared_connection("ACME_CONNECTION", "c2")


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

    async def cancel() -> None: ...

    f.register_periodic_loop(cancel)
    app._register_periodic_loop.assert_called_once_with(cancel)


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


async def test_lifecycle_facet_exempts_the_current_request_from_its_generation_s_drain():
    epoch = Epoch(number=0)
    counted: list[int] = []

    async def body() -> None:
        counted.append(epoch.in_flight)
        LifecycleFacet(_app()).exempt_current_request_from_drain()
        counted.append(epoch.in_flight)

    await served_request(epoch, body)
    assert counted == [1, 0]
    assert epoch.in_flight == 0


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
    for name in ("_reload_mcp", "_deregister_mcp", "_reload_config", "_reload_from", "_reload_failed_mcps"):
        setattr(app, name, AsyncMock(return_value=f"{name}-result"))
    f = AdminFacet(app)
    assert await f.reload_mcp("t") == "_reload_mcp-result"
    app._reload_mcp.assert_awaited_once_with("t")
    assert await f.deregister_mcp("t") == "_deregister_mcp-result"
    app._deregister_mcp.assert_awaited_once_with("t")
    assert await f.reload_config() == "_reload_config-result"
    app._reload_config.assert_awaited_once_with()
    ownership = DeploymentOwnership()
    assert await f.reload_from({"K": "v"}, empty_manifest, ownership=ownership) == "_reload_from-result"
    app._reload_from.assert_awaited_once_with(
        {"K": "v"}, empty_manifest, ownership=ownership, persist=None, settled=None
    )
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
        "declarations_in_reach",
        "get_declaration",
        "put_declaration",
        "delete_declaration",
        "stats",
        "templates_in_reach",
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

    assert await f.list_declarations() == "declarations_in_reach-result"
    assert await f.read("s", "subj") == "read-result"  # type: ignore[arg-type]
    svc.read.assert_awaited_once_with("s", "subj", principal=None)
    assert await f.apply("s", "subj", [], op_id="o", origin="orig") == "apply-result"  # type: ignore[arg-type]
    svc.apply.assert_awaited_once_with("s", "subj", [], op_id="o", origin="orig")
    assert await f.attach("s", "m", "body") == "attach-result"  # type: ignore[arg-type]
    svc.attach.assert_awaited_once_with("s", "m", "body", origin=None)

    assert (
        await f.update_attachment_declarations("s", "m", {"n": 1}, options={"x": 2})
        == "update_attachment_declarations-result"
    )  # type: ignore[arg-type]
    svc.update_attachment_declarations.assert_awaited_once_with("s", "m", {"n": 1}, options={"x": 2})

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


# -- ChannelsFacet: the in-process claims ---------------------------------------

_CALLBACK_URL = "https://host.example/api/interactions/callback/TKT"


def _resolving(monkeypatch: pytest.MonkeyPatch, resolved: tuple[str, object] | None) -> AsyncMock:
    resolve = AsyncMock(return_value=resolved)
    monkeypatch.setattr(callback_claim, "resolve_claim", resolve)
    return resolve


async def test_channels_facet_claims_an_answer_with_the_url_s_ticket(monkeypatch: pytest.MonkeyPatch):
    state = SimpleNamespace(request=SimpleNamespace(channel=None))
    resolve = _resolving(monkeypatch, ("i-1", state))
    claimed = AnswerClaim(AnswerClaimOutcome.ANSWERED)
    claim = AsyncMock(return_value=claimed)
    monkeypatch.setattr(callback_claim, "claim_typed_answer", claim)

    given = await ChannelsFacet(_app()).claim_answer(
        _CALLBACK_URL, "yes", medium_message_id="m-1", params={"reply_id": "r"}, locale=None
    )

    assert given is claimed
    resolve.assert_awaited_once_with("TKT")
    claim.assert_awaited_once_with(
        "i-1",
        state,
        "yes",
        ticket="TKT",
        params={"reply_id": "r"},
        medium_message_id="m-1",
        reply_to_medium_message_id=None,
        replies=ANY,
    )


async def test_channels_facet_finds_a_ticket_of_nothing_gone(monkeypatch: pytest.MonkeyPatch):
    _resolving(monkeypatch, None)
    facet = ChannelsFacet(_app())

    claim = await facet.claim_answer(_CALLBACK_URL, "yes", medium_message_id=None, params=None, locale=None)

    assert claim == AnswerClaim(AnswerClaimOutcome.GONE)
    assert await facet.react(_CALLBACK_URL, {"kind": "field"}, {}, locale=None) == ReactionClaim(gone=True)


@pytest.mark.parametrize(
    ("ending", "claim"),
    [
        ({"return_value": {"values": {"a": 1}}}, ReactionClaim(update={"values": {"a": 1}})),
        ({"side_effect": FormReactionClosedError("not open")}, ReactionClaim(gone=True)),
        ({"side_effect": FormReactionRequestError("bad event")}, ReactionClaim(refused="bad event")),
        (
            {"side_effect": FormReactionHandlerError("timed out")},
            ReactionClaim(failed="Sorry, this form could not be updated right now. Please try again."),
        ),
    ],
)
async def test_channels_facet_says_how_a_reaction_ended(monkeypatch: pytest.MonkeyPatch, ending, claim):
    _resolving(monkeypatch, ("i-1", SimpleNamespace(request=SimpleNamespace(channel=None))))
    react = AsyncMock(**ending)
    monkeypatch.setattr(reaction, "react", react)

    assert await ChannelsFacet(_app()).react(_CALLBACK_URL, {"kind": "field"}, {"a": 0}, locale=None) == claim

    react.assert_awaited_once_with("i-1", {"kind": "field"}, {"a": 0}, log_invalid_update=True, locale=None)


async def test_channels_facet_logs_a_reaction_handler_s_failure(monkeypatch: pytest.MonkeyPatch, caplog):
    _resolving(monkeypatch, ("i-1", SimpleNamespace(request=SimpleNamespace(channel=None))))
    failure = FormReactionHandlerError("timed out")
    monkeypatch.setattr(reaction, "react", AsyncMock(side_effect=failure))

    await ChannelsFacet(_app()).react(_CALLBACK_URL, {"kind": "field"}, {"a": 0}, locale=None)

    [record] = [record for record in caplog.records if record.name == "tai42_skeleton.app.channels_facet"]
    assert record.levelname == "ERROR"
    assert "i-1" in record.getMessage()
    assert record.exc_info is not None
    assert record.exc_info[1] is failure


def test_channels_facet_gives_the_deployment_s_probe_interval(monkeypatch: pytest.MonkeyPatch):
    facet = ChannelsFacet(_app())
    assert facet.probe_interval_seconds() == 300

    monkeypatch.setenv("CHANNELS_PROBE_INTERVAL_SECONDS", "45")
    reset_all_settings()

    assert facet.probe_interval_seconds() == 45


@pytest.mark.parametrize("seconds", [0, -1])
def test_a_probe_interval_that_is_not_positive_is_refused(seconds: int):
    with pytest.raises(ValidationError):
        ChannelsSettings(probe_interval_seconds=seconds)
