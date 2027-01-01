"""Tests for the app-facade composition — the per-feature sub-protocols partitioned into
``tai42_contract.app.facets`` and re-assembled into ``TaiApp``."""

from __future__ import annotations

import dataclasses
import inspect
import typing
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import BaseModel

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_PROTOCOL_SCAFFOLDING = {
    "_is_protocol",
    "_is_runtime_protocol",
    "__protocol_attrs__",
    "__init__",
    "__subclasshook__",
    "__class_getitem__",
}


def protocol_members(proto: type) -> set[str]:
    """Public members of a ``typing.Protocol`` (dunders + scaffolding stripped)."""
    members = set(typing.get_protocol_members(proto))
    return {m for m in members if m not in _PROTOCOL_SCAFFOLDING and not m.startswith("__")}


# The frozen facade surface: the distinct flat names of every sub-protocol's members. This is the
# contract's own source of truth — no external lookup needed. Four leaf names
# are shared: ``store`` (versioning + presets + tool_meta), ``register``
# (webhook_verifiers + channels + ownership + agent_kinds), ``get``
# (webhook_verifiers + channels + agent_kinds) and ``react`` (channels + interactions), so
# the distinct-name union is eight fewer than the pair count.
EXPECTED_FACADE = {
    # tools (31)
    "tool",
    "base_of",
    "surface_generation",
    "toolkit",
    "get_tool",
    "has_tool",
    "get_tools",
    "get_client_tools",
    "run_tool",
    "checked_return",
    "tool_title",
    "remove_tool",
    "register_tool_info",
    "unregister_tool_info",
    "unregister_tool_base",
    "register_rename_referee",
    "register_rename_cascade",
    "rename_cascades",
    "register_delete_referee",
    "register_delete_cascade",
    "delete_cascades",
    "register_detach_referee",
    "tool_refs_extractor",
    "template_refs_extractor",
    "kwargs_template_refs",
    "register_tier",
    "tier",
    "extras",
    "declared_extras",
    "pauses",
    "run_kind",
    # backends (2)
    "register_backend",
    "backend",
    # sandboxes (4)
    "register_sandbox",
    "sandbox",
    "require_sandbox",
    "sandbox_policy",
    # storage (7)
    "register_storage",
    "resource_manager",
    "resolve_image",
    "on_template_evicted",
    "template_reads",
    "template_ownership",
    "register_template_delete_referee",
    # connectors (11)
    "register_connector",
    "register_connect_ask_step",
    "register_connection_steps",
    "token_store",
    "resolve_connection",
    "resolve_shared_connection",
    "resolve_named_connection",
    "resolve_by_account",
    "resolve_by_id",
    "list_connections",
    "write_error",
    # accounts (2)
    "active_provider",
    "authenticated_credential",
    # webhook_verifiers (2)
    "register",
    "get",
    # channels (9) — ``register`` and ``get`` share their leaf names with
    # webhook_verifiers above, ``react`` with interactions below; ``names``,
    # ``declare_door`` (a channel route module's door declaration), ``handle_inbound_answer`` (the shared
    # inbound-answer ladder), ``claim_answer`` (the claim of one answer),
    # ``probe_interval_seconds`` and ``record_send_receipt`` (the tier-2 send
    # delivery-receipt seam) channel plugins reach through the contract are distinct
    "names",
    "declare_door",
    "handle_inbound_answer",
    "claim_answer",
    "probe_interval_seconds",
    "record_send_receipt",
    # conversations (10)
    "accept",
    "accept_reaction",
    "pending_messages",
    "reads_route",
    "record_delivery_status",
    "await_delivery",
    "send_recorded",
    "reply_texts",
    "register_target_validator",
    "notify_inbound_rejected",
    # media (4)
    "ingest_media",
    "bind_media",
    "read_media",
    "record_media_let_go",
    # monitoring (2)
    "register_monitoring",
    "active",
    # sandboxes and interactions expose the facade seams a plugin reads without
    # importing the skeleton; ``ask`` and ``check_answer`` are the interactions facet's members,
    # ``visit`` and the generic ``list_parked``/``resume_parked``/``cancel_parked`` drive parked
    # runs, ``hand_over_record_input`` and ``hand_over_to_tool`` hand a record's fire to a session or a
    # tool, and the platform's resume/delivery authorization + redelivery-horizon facets a driver reaches.
    "ask",
    "check_answer",
    "form_shape_errors",
    "question_format",
    "react",
    "visit",
    "hand_over_record_input",
    "hand_over_to_tool",
    "run_answer",
    "settle_visit_claim",
    "normalise_started",
    "list_parked",
    "list_parked_for",
    "resume_parked",
    "cancel_parked",
    "current_fire_identity",
    "current_record_frames",
    "record_frames_bound",
    "note_waited_under",
    "waited_under",
    "run_record_frames",
    "bound_execution_identity_for_fire",
    "continuation_job_frame",
    "assert_resume_authorized",
    "assert_delivery_authorized",
    "claim_follow_up",
    "redelivery_horizon_seconds",
    "callback_url_prefix",
    "chain_keys_admitted",
    "settle_chained_terminal",
    "capture_run_end_record",
    "run_end_record_bound",
    "settle_run_end",
    "record_waiter",
    "keep_waiter",
    "forget_waiter",
    "owe_delivery",
    "waiter_frame",
    "deliver_run_end",
    "caller_questions",
    "kill_park",
    "kill_run_if_pending",
    "abort_parked_step",
    "withdraw_question",
    # extensions (2)
    "extension",
    "available_extensions",
    # http (6)
    "middleware",
    "custom_route",
    "mount_base",
    "public_base_url",
    "use_raw_path_key",
    "hosted_ui",
    # clients (1)
    "client_ctx",
    # lifecycle (10)
    "on_startup",
    "on_shutdown",
    "on_reload",
    "on_post_swap",
    "on_fleet_op_applied",
    "register_periodic_loop",
    "wait_until_ready",
    "waiting_on_fleet_work",
    "admitted_job",
    "exempt_current_request_from_drain",
    # admin (12)
    "reload_mcp",
    "deregister_mcp",
    "reload_config",
    "tool_reloader",
    "run_tool_reload",
    "reload_failed_mcps",
    "bind_listed_mcps",
    "list_entries_with_connection",
    "advertised_mcp_tools",
    "list_failed_mcps",
    "live_mcp_status",
    "live_manifest",
    # config (1)
    "config_manager",
    # backup (4)
    "register_section",
    "sections",
    "export_section",
    "import_section",
    # sub_app (1)
    "mcp_sub_app_router",
    # versioning (1)
    "store",
    # presets (14) — `store` shared with versioning above
    "bind",
    "create",
    "save_version",
    "register_write_validator",
    "register_activation_cascade",
    "register_seed",
    "register_input_schema_support",
    "input_schema_support",
    "register_registration_tier",
    "registration_tier",
    "get_active_versioned_body",
    "used_by",
    "reached",
    # tool_meta (2) — `store` shared with versioning and presets above
    "patch",
    # states (48)
    "list_declarations",
    "get_declaration",
    "put_declaration",
    "assert_usable",
    "assert_templates_usable",
    "delete_declaration",
    "stats",
    "list_templates",
    "get_template",
    "put_template",
    "delete_template",
    "get_rendered_template",
    "rendered_attachments",
    "render_template",
    "resolve_template_jq",
    "resolve_template_jq_batch",
    "resolve_subject",
    "list_attachments",
    "check_attach",
    "functions_of_attach",
    "attach",
    "update_attachment_declarations",
    "detach",
    "take_back_attachment",
    "read",
    "replace",
    "merge",
    "apply",
    "apply_batch",
    "open_unit",
    "save_staged",
    "eval_template_jq",
    "eval_template_jq_batch",
    "apply_template_jq",
    "erase",
    "fold",
    "list_subjects",
    "search",
    "validate_record",
    "check_records",
    "writes",
    "prune_expired",
    "context",
    "register_consumer_lister",
    "consumers",
    "register_template_seed",
    "register_attach_validator",
    "register_attach_reconciler",
    # compute (1)
    "run",
    # ownership (8) — ``register`` shares its leaf name with webhook_verifiers above
    "check",
    "check_share_with",
    "in_reach",
    "owned_create",
    "owners_upsert",
    "owners_write",
    "record_held",
}


# The names more than one facet exposes, each with the facets that do.
EXPECTED_SHARED = {
    "store": {"AppVersioning", "AppPresets", "AppToolMeta"},
    "register": {"AppWebhookVerifiers", "AppChannels", "AppOwnership", "AppAgentKinds", "AppPageKinds"},
    "get": {"AppWebhookVerifiers", "AppChannels", "AppAgentKinds"},
    "react": {"AppChannels", "AppInteractions"},
}


def test_declared_route_metadata_reexported():
    # The public imports the skeleton codes against (route registry + http facet).
    from tai42_contract import DeclaredRouteMetadata as TopLevel
    from tai42_contract.app import DeclaredRouteMetadata as FromApp
    from tai42_contract.app.facets import DeclaredRouteMetadata as Source

    assert TopLevel is Source
    assert FromApp is Source


def test_declared_route_metadata_body_and_family_default_none():
    from tai42_contract.app import DeclaredRouteMetadata

    meta = DeclaredRouteMetadata(reload_gated=False, reads_body=False, error_statuses=(), success_status=200)
    assert meta.max_body_bytes is None
    assert meta.resolve_max_body_bytes is None
    assert meta.max_body_refusal is None
    assert meta.request_models_by_media_type == {}
    assert meta.rate_limit_family is None
    assert meta.rate_limit_budget is None


def test_declared_route_metadata_carries_body_and_family_overrides():
    from tai42_contract.app import DeclaredRouteMetadata, RateLimitBudget

    class _Upload(BaseModel):
        file: bytes

    meta = DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(),
        success_status=200,
        max_body_bytes=26214400,
        max_body_refusal="the upload exceeds 26214400 bytes",
        request_models_by_media_type={"multipart/form-data": _Upload},
        rate_limit_family="synthetic_uploads",
        rate_limit_budget=RateLimitBudget(limit=20, burst=5),
    )
    assert meta.max_body_bytes == 26214400
    assert meta.max_body_refusal == "the upload exceeds 26214400 bytes"
    assert meta.request_models_by_media_type == {"multipart/form-data": _Upload}
    assert meta.rate_limit_family == "synthetic_uploads"
    assert meta.rate_limit_budget == RateLimitBudget(limit=20, burst=5)


def test_declared_route_metadata_carries_a_body_bound_resolved_per_request():
    from tai42_contract.app import DeclaredRouteMetadata

    async def bound_of(path_params: Mapping[str, str]) -> int:
        return len(path_params["name"])

    meta = DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(),
        success_status=200,
        resolve_max_body_bytes=bound_of,
    )
    assert meta.resolve_max_body_bytes is bound_of
    assert meta.max_body_bytes is None


def test_rate_limit_budget_is_a_frozen_value_reexported():
    import dataclasses

    from tai42_contract import RateLimitBudget as TopLevel
    from tai42_contract.app import RateLimitBudget as FromApp
    from tai42_contract.app.facets import RateLimitBudget as Source

    assert TopLevel is Source
    assert FromApp is Source
    budget = Source(limit=3, burst=2)
    assert budget == Source(limit=3, burst=2)
    with pytest.raises(dataclasses.FrozenInstanceError):
        budget.limit = 4  # type: ignore[misc]


def test_custom_route_declares_success_media_types_keyword():
    from tai42_contract.app import AppHttp

    param = inspect.signature(AppHttp.custom_route).parameters["success_media_types"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is None


def test_facade_partition_against_frozen_surface():
    from tai42_contract.app import (
        AppAccounts,
        AppAdmin,
        AppAgentKinds,
        AppBackends,
        AppBackup,
        AppChannels,
        AppClients,
        AppCompute,
        AppConfig,
        AppConnectors,
        AppConversations,
        AppExtensions,
        AppHttp,
        AppInteractions,
        AppLifecycle,
        AppMedia,
        AppMonitoring,
        AppOwnership,
        AppPageKinds,
        AppPresets,
        AppSandboxes,
        AppStates,
        AppStorage,
        AppSubApp,
        AppToolMeta,
        AppTools,
        AppVersioning,
        AppWebhookVerifiers,
    )

    subs = [
        AppTools,
        AppAgentKinds,
        AppPageKinds,
        AppBackends,
        AppSandboxes,
        AppStorage,
        AppConnectors,
        AppAccounts,
        AppWebhookVerifiers,
        AppChannels,
        AppConversations,
        AppMedia,
        AppMonitoring,
        AppExtensions,
        AppInteractions,
        AppHttp,
        AppClients,
        AppLifecycle,
        AppAdmin,
        AppConfig,
        AppBackup,
        AppSubApp,
        AppVersioning,
        AppPresets,
        AppToolMeta,
        AppStates,
        AppCompute,
        AppOwnership,
    ]
    union: set[str] = set()
    for sub in subs:
        union |= protocol_members(sub)
    assert union == EXPECTED_FACADE, (
        f"only-facade={sorted(union - EXPECTED_FACADE)} only-frozen={sorted(EXPECTED_FACADE - union)}"
    )
    shared = {
        name: {sub.__name__ for sub in subs if name in protocol_members(sub)}
        for name in union
        if sum(name in protocol_members(sub) for sub in subs) > 1
    }
    assert shared == EXPECTED_SHARED


def test_taiapp_exposes_twenty_eight_namespaces():
    from tai42_contract.app import TaiApp

    assert protocol_members(TaiApp) == {
        "tools",
        "agent_kinds",
        "page_kinds",
        "backends",
        "sandboxes",
        "storage",
        "connectors",
        "accounts",
        "webhook_verifiers",
        "channels",
        "conversations",
        "media",
        "monitoring",
        "extensions",
        "interactions",
        "http",
        "clients",
        "lifecycle",
        "admin",
        "config",
        "backup",
        "sub_app",
        "versioning",
        "presets",
        "tool_meta",
        "states",
        "compute",
        "ownership",
    }


@pytest.mark.parametrize("method", ["bind", "create", "save_version"])
def test_the_presets_facet_takes_the_conversions(method: str):
    from tai42_contract.app import AppPresets

    conversions = inspect.signature(getattr(AppPresets, method)).parameters["conversions"]
    assert conversions.default is None
    assert conversions.kind is inspect.Parameter.KEYWORD_ONLY


def test_backend_surface_is_task_runtime_only():
    # The Backend ABC is a task-execution contract: ``launch`` and the backend's own
    # ``drain_timeout`` are its ONLY abstract members, carrying no fleet control-plane
    # surface — a concrete backend implementing just those instantiates cleanly.
    from collections.abc import Sequence

    from tai42_contract.backend import Backend

    assert Backend.__abstractmethods__ == frozenset({"launch", "drain_timeout"})

    class TaskOnlyBackend(Backend):
        @property
        def drain_timeout(self) -> float:
            return 30.0

        async def launch(self, args: Sequence[str]) -> None: ...

    TaskOnlyBackend()  # implementing ``launch`` and ``drain_timeout`` satisfies the ABC


def test_config_manager_both_transaction_seams_required():
    # A ConfigManager implementing BOTH new seams (plus the existing abstracts)
    # satisfies the ABC. ``mutate_manifest`` is a whole-span transaction: a
    # mutator that raises persists nothing; ``replace_manifest`` deletes keys
    # absent from the new document.
    from tai42_contract.config import ConfigManager

    assert {
        "exclusive_write",
        "mutate_manifest",
        "replace_manifest",
        "replace_env",
    } <= ConfigManager.__abstractmethods__

    class FakeConfigManager(ConfigManager):
        def __init__(self) -> None:
            self._manifest: dict[str, Any] = {"a": 1, "b": 2}
            self._env: dict[str, str] = {}

        def exclusive_write(self) -> AbstractContextManager[None]:
            return nullcontext()

        def read_env(self) -> dict[str, str]:
            return dict(self._env)

        def write_env(self, config: dict[str, str]) -> None:
            self._env.update(config)

        def replace_env(self, config: dict[str, str]) -> None:
            self._env = {k: v for k, v in config.items() if v != ""}

        def read_manifest(self) -> dict[str, Any]:
            return dict(self._manifest)

        def read_manifest_preserved(self) -> dict[str, Any]:
            return dict(self._manifest)

        def read_defaults_manifest_preserved(self) -> dict[str, Any]:
            return {}

        def mutate_manifest(self, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
            working = dict(self._manifest)
            mutator(working)  # a raise here aborts before the commit below
            self._manifest = working
            return dict(self._manifest)

        def replace_manifest(self, document: dict[str, Any]) -> dict[str, Any]:
            self._manifest = dict(document)
            return dict(self._manifest)

    mgr = FakeConfigManager()  # both seams present → concrete, instantiable

    def _boom(doc: dict[str, Any]) -> None:
        doc["a"] = 99
        raise ValueError("mutator failed")

    with pytest.raises(ValueError, match="mutator failed"):
        mgr.mutate_manifest(_boom)
    assert mgr.read_manifest() == {"a": 1, "b": 2}  # nothing persisted on abort

    result = mgr.mutate_manifest(lambda doc: doc.update({"a": 10}))
    assert result == {"a": 10, "b": 2}

    replaced = mgr.replace_manifest({"a": 5})
    assert replaced == {"a": 5}  # ``b`` absent from the document → deleted

    # ``replace_env`` is a whole-map replace: a key present before but absent from the
    # new map is deleted, and an empty value is filtered out.
    mgr.write_env({"KEEP": "1", "DROP": "2"})
    mgr.replace_env({"KEEP": "1", "BLANK": ""})
    assert mgr.read_env() == {"KEEP": "1"}  # DROP deleted (absent), BLANK filtered


def test_app_lifecycle_fleet_op_handler_takes_the_applied_op():
    # ``on_fleet_op_applied`` sits alongside the zero-arg siblings; its handler takes ONE
    # argument, the applied op with its effects and budget. A registrar exposing every member
    # conforms to the runtime-checkable protocol.
    from tai42_contract.app import AppLifecycle

    assert "on_fleet_op_applied" in protocol_members(AppLifecycle)
    sig = inspect.signature(AppLifecycle.on_fleet_op_applied)
    assert "func" in sig.parameters
    assert sig.parameters["func"].annotation == "Callable[[FleetOpApplied], Any]"
    doc = AppLifecycle.on_fleet_op_applied.__doc__ or ""
    assert "effects" in doc
    assert "budget" in doc
    assert "must raise" in doc
    sibling_sig = inspect.signature(AppLifecycle.on_startup)
    assert sibling_sig.parameters["func"].annotation == "Callable[[], Any]"

    class Registrar:
        def on_startup(self, func: object) -> object:
            return func

        def on_shutdown(self, func: object) -> object:
            return func

        def on_reload(self, func: object) -> object:
            return func

        def on_post_swap(self, func: object) -> object:
            return func

        def on_fleet_op_applied(self, func: object) -> object:
            return func

        def register_periodic_loop(self, cancel: object) -> None:
            return None

        async def wait_until_ready(self) -> None:
            return None

        def waiting_on_fleet_work(self) -> object:
            return nullcontext()

        def admitted_job(self) -> object:
            return nullcontext()

        def exempt_current_request_from_drain(self) -> None:
            return None

    registrar = Registrar()
    assert isinstance(registrar, AppLifecycle)

    # A neutral handler receives the applied op and decides on its effects.
    from tai42_contract.backend import FleetOpApplied, FleetOpEffect

    seen: list[FleetOpApplied] = []

    def handler(applied: FleetOpApplied) -> None:
        if applied.effects:
            seen.append(applied)

    registered = registrar.on_fleet_op_applied(handler)
    assert registered is handler
    changed = FleetOpApplied(op="some_op", effects=frozenset({FleetOpEffect.registry}), budget=12.5)
    handler(changed)
    handler(FleetOpApplied(op="some_query", effects=frozenset(), budget=12.5))
    assert seen == [changed]

    class MissingHook:
        def on_startup(self, func: object) -> object:
            return func

        def on_shutdown(self, func: object) -> object:
            return func

        def on_reload(self, func: object) -> object:
            return func

    assert not isinstance(MissingHook(), AppLifecycle)


@pytest.mark.parametrize("hook", ["on_startup", "on_reload"])
def test_app_lifecycle_start_hooks_say_their_handlers_run_at_every_build(hook: str):
    from tai42_contract.app import AppLifecycle

    assert "every reload" in (getattr(AppLifecycle, hook).__doc__ or "")


def test_app_lifecycle_register_periodic_loop_takes_the_loops_cancel():
    from tai42_contract.app import AppLifecycle

    sig = inspect.signature(AppLifecycle.register_periodic_loop)
    assert sig.parameters["cancel"].annotation == "Callable[[], Awaitable[None]]"
    assert sig.return_annotation == "None"


def test_app_lifecycle_waiting_on_fleet_work_is_an_argless_async_span():
    # A plugin wraps a wait on work outside the process in this span; the retire of a reload
    # that work drives neither counts the waiter against its drain budget nor severs it.
    from tai42_contract.app import AppLifecycle

    sig = inspect.signature(AppLifecycle.waiting_on_fleet_work)
    assert list(sig.parameters) == ["self"]
    assert sig.return_annotation == "AbstractAsyncContextManager[None]"
    doc = AppLifecycle.waiting_on_fleet_work.__doc__ or ""
    assert "drain budget" in doc
    assert "never severs" in doc


def test_app_lifecycle_admitted_job_is_an_argless_sync_span():
    # The kit's job chokepoint enters this span around every backend job's run; the retire of a
    # reload on the serving loop waits for the job before it closes the generation's resources.
    from tai42_contract.app import AppLifecycle

    sig = inspect.signature(AppLifecycle.admitted_job)
    assert list(sig.parameters) == ["self"]
    assert sig.return_annotation == "AbstractContextManager[None]"
    doc = AppLifecycle.admitted_job.__doc__ or ""
    assert "drain budget" in doc
    assert "serving loop" in doc


@pytest.mark.parametrize("door", ["reload_mcp", "deregister_mcp", "reload_config", "reload_failed_mcps"])
def test_app_admin_reload_doors_are_coroutines(door: str):
    # A reload door runs on the caller's event loop: the host awaits it, it never blocks a thread.
    from tai42_contract.app import AppAdmin

    assert inspect.iscoroutinefunction(getattr(AppAdmin, door))


def test_custom_route_carries_self_describing_metadata():
    # custom_route registers a route AND its OpenAPI metadata: summary + tags +
    # response_model are keyword-only REQUIRED (no default, so a route cannot
    # silently omit them); request_model + query_model + authed are keyword-only
    # with defaults.
    from tai42_contract.app import AppHttp

    sig = inspect.signature(AppHttp.custom_route)
    for name in (
        "summary",
        "tags",
        "response_model",
        "request_model",
        "query_model",
        "authed",
        "no_body_reason",
        "enveloped",
    ):
        assert sig.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY, f"{name} must be keyword-only"
    empty = inspect.Parameter.empty
    assert sig.parameters["summary"].default is empty
    assert sig.parameters["tags"].default is empty
    assert sig.parameters["response_model"].default is empty
    assert sig.parameters["request_model"].default is None
    assert sig.parameters["query_model"].default is None
    assert sig.parameters["authed"].default is None
    # no_body_reason is the required-when-response_model-is-None justification (a route
    # declares a typed body OR a reasoned no-body): keyword-only, defaulting to None.
    assert sig.parameters["no_body_reason"].default is None
    # enveloped selects the {"data": ...} wrapper (default) vs a raw top-level body:
    # keyword-only, defaulting to True so an ordinary route wraps unchanged.
    assert sig.parameters["enveloped"].default is True


def test_custom_route_declares_route_reach_flags():
    # A route declares its reach beside ``self_service``: ``any_authenticated`` (any
    # authenticated identity, whatever its scopes) and ``pre_auth`` (a pre-authentication
    # surface whose presented credentials are never verified). Keyword-only, off by default.
    from tai42_contract.app import AppHttp

    sig = inspect.signature(AppHttp.custom_route)
    for name in ("self_service", "any_authenticated", "pre_auth"):
        assert sig.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY, f"{name} must be keyword-only"
        assert sig.parameters[name].default is False


def test_mount_base_is_a_zero_arg_str_query():
    # mount_base takes no arguments beyond self and returns the resolved absolute
    # mount base a declared plugin route module captures at import.
    from tai42_contract.app import AppHttp

    sig = inspect.signature(AppHttp.mount_base)
    assert list(sig.parameters) == ["self"]
    assert sig.return_annotation == "str"


def test_public_base_url_is_a_zero_arg_optional_str_query():
    from tai42_contract.app import AppHttp

    sig = inspect.signature(AppHttp.public_base_url)
    assert list(sig.parameters) == ["self"]
    assert sig.return_annotation == "str | None"


def test_hosted_ui_is_a_zero_arg_query_of_the_declared_paths():
    from tai42_contract.app import AppHttp, HostedUiPaths

    sig = inspect.signature(AppHttp.hosted_ui)
    assert list(sig.parameters) == ["self"]
    assert sig.return_annotation == "HostedUiPaths"
    assert [field.name for field in dataclasses.fields(HostedUiPaths)] == [
        "login_path",
        "claim_fragment_key",
        "invite_query_key",
        "oauth_callback_path",
        "connectors_path",
        "authorize_path",
    ]


def test_extension_registration_carries_requires_body_locality():
    # The registration surface stores the body-locality marker the apply site
    # reads to order stacked combos: keyword-only, defaulting to False so an
    # ordinary extension registers unchanged.
    from tai42_contract.app import AppExtensions

    sig = inspect.signature(AppExtensions.extension)
    param = sig.parameters["requires_body_locality"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is False


def test_extension_registration_carries_declares_output_schema():
    # An extension that declares the wrapped tool's output shape says so at registration:
    # keyword-only, defaulting to False.
    from tai42_contract.app import AppExtensions

    param = inspect.signature(AppExtensions.extension).parameters["declares_output_schema"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is False


def test_extension_registration_carries_config_schema():
    # An extension whose factory takes settings declares their JSON Schema at registration:
    # keyword-only, defaulting to None.
    from tai42_contract.app import AppExtensions

    param = inspect.signature(AppExtensions.extension).parameters["config_schema"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is None


def test_extension_registration_carries_tool_refs():
    # An extension that calls a tool one of its parameters names declares how to read that name:
    # keyword-only, defaulting to None.
    from tai42_contract.app import AppExtensions

    param = inspect.signature(AppExtensions.extension).parameters["tool_refs"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is None


def test_get_client_tools_returns_framework_neutral_handles():
    from tai42_contract.tools import AppTools

    assert inspect.signature(AppTools.get_client_tools).return_annotation == "list[ClientTool]"


def test_app_conversations_is_runtime_checkable_and_shaped():
    from tai42_contract.app import AppConversations

    class _Ok:
        async def accept(
            self, channel: str, our_identity: str, client_address: str, text: str, provider_message_id: str
        ) -> str:
            return "m-1"

        async def accept_reaction(
            self, channel: str, our_identity: str, client_address: str, cap_key: str, reaction: object
        ) -> None:
            return None

        async def record_delivery_status(
            self, channel: str, provider_message_id: str, status: object, *, errors: object = None
        ) -> None:
            return None

        async def await_delivery(self, channel: str, provider_message_id: str) -> None:
            return None

        async def reply_texts(self, **kwargs: object) -> object:
            return None

        async def send_recorded(self, **kwargs: object) -> object:
            return None

        async def pending_messages(self, *, after: str) -> list[object]:
            return []

        async def reads_route(self, channel: str, our_identity: str, *, principal: str) -> bool:
            return False

        def register_target_validator(self, target_kind: object, target_name: object, validator: object) -> None:
            return None

        async def notify_inbound_rejected(
            self,
            *,
            channel_id: str,
            recipient: str,
            sender_identity: str | None,
            kind: str,
            reason: object,
            locale: str | None = None,
        ) -> None:
            return None

    class _Missing:
        async def accept(
            self, channel: str, our_identity: str, client_address: str, text: str, provider_message_id: str
        ) -> str:
            return "m-1"

    assert isinstance(_Ok(), AppConversations)
    assert not isinstance(_Missing(), AppConversations)


def test_facet_methods_are_coroutines_with_the_expected_parameters():
    from tai42_contract.app import AppConversations

    assert inspect.iscoroutinefunction(AppConversations.accept)
    assert list(inspect.signature(AppConversations.accept).parameters) == [
        "self",
        "channel",
        "our_identity",
        "client_address",
        "cap_key",
        "text",
        "provider_message_id",
        "medium_message_id",
        "reply_to_medium_message_id",
        "params",
        "form",
        "attachments",
        "location",
        "locale",
        "form_tag",
    ]
    reply_to_param = inspect.signature(AppConversations.accept).parameters["reply_to_medium_message_id"]
    assert reply_to_param.default is inspect.Parameter.empty
    assert inspect.iscoroutinefunction(AppConversations.accept_reaction)
    assert list(inspect.signature(AppConversations.accept_reaction).parameters) == [
        "self",
        "channel",
        "our_identity",
        "client_address",
        "cap_key",
        "reaction",
    ]
    assert inspect.iscoroutinefunction(AppConversations.record_delivery_status)
    assert list(inspect.signature(AppConversations.record_delivery_status).parameters) == [
        "self",
        "channel",
        "provider_message_id",
        "status",
        "errors",
    ]
    assert inspect.iscoroutinefunction(AppConversations.await_delivery)
    assert list(inspect.signature(AppConversations.await_delivery).parameters) == [
        "self",
        "channel",
        "provider_message_id",
    ]
    assert inspect.iscoroutinefunction(AppConversations.reply_texts)
    assert list(inspect.signature(AppConversations.reply_texts).parameters) == [
        "self",
        "channel",
        "our_identity",
        "client_address",
        "inbound_locale",
    ]
    assert inspect.iscoroutinefunction(AppConversations.send_recorded)
    recorded_sig = inspect.signature(AppConversations.send_recorded)
    assert list(recorded_sig.parameters) == [
        "self",
        "channel",
        "our_identity",
        "client_address",
        "content",
        "send",
    ]
    assert all(
        param.kind is inspect.Parameter.KEYWORD_ONLY
        for name, param in recorded_sig.parameters.items()
        if name != "self"
    )
    assert inspect.iscoroutinefunction(AppConversations.pending_messages)
    pending_sig = inspect.signature(AppConversations.pending_messages)
    assert list(pending_sig.parameters) == ["self", "after"]
    assert pending_sig.parameters["after"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.iscoroutinefunction(AppConversations.reads_route)
    reads_sig = inspect.signature(AppConversations.reads_route)
    assert list(reads_sig.parameters) == ["self", "channel", "our_identity", "principal"]
    assert reads_sig.parameters["principal"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.iscoroutinefunction(AppConversations.notify_inbound_rejected)
    rejected_sig = inspect.signature(AppConversations.notify_inbound_rejected)
    rejected_names = ["channel_id", "recipient", "sender_identity", "kind", "reason", "locale"]
    assert list(rejected_sig.parameters) == ["self", *rejected_names]
    assert rejected_sig.parameters["locale"].default is None
    for name in rejected_names:
        assert rejected_sig.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
    # The receiving identity is the route key the notice's words are read from, so it is required.
    assert rejected_sig.parameters["sender_identity"].annotation == "str"


def test_app_media_facet_methods_have_the_expected_parameters():
    from tai42_contract.app import AppMedia

    assert inspect.iscoroutinefunction(AppMedia.ingest_media)
    ingest_sig = inspect.signature(AppMedia.ingest_media)
    assert list(ingest_sig.parameters) == [
        "self",
        "source",
        "kind_hint",
        "declared_mime",
        "filename",
        "declared_size",
        "origin",
        "own",
    ]
    for name in ("source", "kind_hint", "declared_mime", "filename", "declared_size", "origin", "own"):
        assert ingest_sig.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
    assert ingest_sig.parameters["own"].default is None
    assert inspect.iscoroutinefunction(AppMedia.bind_media)
    bind_sig = inspect.signature(AppMedia.bind_media)
    assert list(bind_sig.parameters) == ["self", "media_id", "origin"]
    assert bind_sig.parameters["media_id"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert bind_sig.parameters["origin"].kind is inspect.Parameter.KEYWORD_ONLY
    assert inspect.iscoroutinefunction(AppMedia.read_media)
    read_sig = inspect.signature(AppMedia.read_media)
    assert list(read_sig.parameters) == ["self", "media_id", "max_bytes"]
    assert read_sig.parameters["media_id"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert read_sig.parameters["max_bytes"].kind is inspect.Parameter.KEYWORD_ONLY
    assert read_sig.parameters["max_bytes"].default is inspect.Parameter.empty
    let_go = AppMedia.record_media_let_go
    assert list(inspect.signature(let_go).parameters) == ["self", "record_kind", "record_name", "held", "named"]
    assert protocol_members(AppMedia) == {"ingest_media", "bind_media", "read_media", "record_media_let_go"}


def test_stored_media_is_a_frozen_value_of_mime_and_bytes():
    from pydantic import ValidationError

    from tai42_contract.interactions import StoredMedia
    from tai42_contract.interactions.models import StoredMedia as ModelsStoredMedia

    assert StoredMedia is ModelsStoredMedia
    assert set(StoredMedia.model_fields) == {"mime", "data"}
    stored = StoredMedia(mime="image/png", data=b"\x89PNG")
    assert (stored.mime, stored.data) == ("image/png", b"\x89PNG")
    with pytest.raises(ValidationError):
        stored.mime = "image/jpeg"  # pyright: ignore[reportAttributeAccessIssue]


def test_accounts_facet_exposes_the_authenticated_credential():
    from tai42_contract.app import AppAccounts

    assert protocol_members(AppAccounts) == {"active_provider", "authenticated_credential"}
    signature = inspect.signature(AppAccounts.authenticated_credential)
    assert list(signature.parameters) == ["self", "request"]


def test_kwargs_template_refs_is_an_async_reader_documenting_its_answer_and_raises():
    from tai42_contract.app import AppTools

    assert inspect.iscoroutinefunction(AppTools.kwargs_template_refs)
    assert list(inspect.signature(AppTools.kwargs_template_refs).parameters) == ["self", "tool", "kwargs"]
    doc = inspect.getdoc(AppTools.kwargs_template_refs) or ""
    for phrase in ("one ``TemplateRef`` per id", "``site`` is the place inside", "``[]``", "``ValueError``"):
        assert phrase in doc, phrase
    assert "does not serve" in doc
    assert "``RuntimeError``" in doc
    assert "``tool_refs``" in doc
    assert "``template_refs``" in doc


def test_tool_decorator_takes_a_template_refs_extractor_beside_tool_refs():
    from tai42_contract.app import AppTools

    # A protocol's overloads have no runtime implementation to introspect, so the
    # declared signature is read from the class source.
    source = inspect.getsource(AppTools)
    assert (
        "        tool_refs: ToolRefsExtractor | None = None,\n"
        "        template_refs: TemplateRefsExtractor | None = None,\n"
    ) in source


def test_the_storage_referee_s_signature():
    from tai42_contract.app import AppStorage

    assert list(inspect.signature(AppStorage.register_template_delete_referee).parameters) == ["self", "referee"]


def test_a_template_delete_referee_is_asked_nothing_and_answers_holders_by_held_id():
    from collections.abc import Awaitable
    from typing import get_args

    from tai42_contract.tools import ReferenceHolder, TemplateDeleteReferee

    assert get_args(TemplateDeleteReferee) == ([], Awaitable[dict[str, list[ReferenceHolder]]])


def test_template_ref_is_frozen_and_refuses_an_empty_id_or_site_and_extra_fields():
    from pydantic import ValidationError

    from tai42_contract.tools import TemplateRef

    ref = TemplateRef(id="prompts/a.j2", site="system_prompt")
    assert (ref.id, ref.site) == ("prompts/a.j2", "system_prompt")
    with pytest.raises(ValidationError):
        TemplateRef(id="", site="system_prompt")
    with pytest.raises(ValidationError):
        TemplateRef(id="prompts/a.j2", site="")
    with pytest.raises(ValidationError):
        TemplateRef.model_validate({"id": "prompts/a.j2", "site": "s", "extra": 1})
    with pytest.raises(ValidationError):
        ref.id = "other"  # type: ignore[misc]


def test_template_reference_types_are_exported():
    import tai42_contract.tools as tools

    for name in ("TemplateRef", "TemplateRefsExtractor", "TemplateDeleteReferee"):
        assert name in tools.__all__
        assert hasattr(tools, name)


def test_app_states_eval_template_jq_batch_takes_calls_and_returns_results_in_order():
    # A door that evaluates several input programs of one subject makes one call; eval_template_jq
    # is the batch of one.
    from tai42_contract.app import AppStates

    sig = inspect.signature(AppStates.eval_template_jq_batch)
    assert list(sig.parameters) == ["self", "state", "subject", "calls"]
    assert sig.parameters["calls"].annotation == "Sequence[TemplateJqCall]"
    assert sig.return_annotation == "list[TemplateJqResult]"
    assert inspect.iscoroutinefunction(AppStates.eval_template_jq_batch)
    assert "batch of one" in (AppStates.eval_template_jq.__doc__ or "")
