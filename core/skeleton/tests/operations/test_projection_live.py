"""LIVE-stack verification of the MCP projection.

Boots the app through the real ``app.app_context`` harness with an ``api_tools``
manifest that loads no management tool modules and enables projection, then
asserts the projected surface end-to-end:

1. the projected tool surface is exactly the expected op surface — the 293
   default-projected ops (351 total - 54 tier-2 default-excluded - 4 tier-1
   hardcode-blocked);
2. ``destructiveHint`` is present on destructive ops (a DELETE, a mutating POST)
   and absent on reads (a GET);
3. a manifest that BOTH hand-binds a tool named after a projected op AND
   projects that op fails boot loudly (the duplicate-bind collision guard);
4. a tier-2 op (access-control / ``update_manifest``) is absent by default but
   projects when named in ``api_tools.include``;
5. a tier-1 meta-executor (``run_tool`` + ``submit_run`` + ``create_schedule``) stays
   hardcode-absent even when explicitly listed in ``api_tools.include`` (loud startup
   log);
6. ``user_tools`` curation still works alongside ``api_tools``.

These boot the FULL product router set so every operation carries its route
template + method, matching a realistic production manifest shape.
"""

from __future__ import annotations

import asyncio
import logging
import pkgutil
from types import SimpleNamespace

import pytest
from tai42_contract.manifest import ApiToolsConfig

import tai42_skeleton.routers as _routers_pkg
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.scan import load_all_routes
from tai42_skeleton.app.sub_mcp_lifespan import app_whose_lifespan_runs
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.projection import is_tier2, project_operations
from tai42_skeleton.operations.registry import operation_registry
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.conversation_operations import check_route_keys_by, serve_operations_manager
from .._fakes.projected_tools import ProjectedToolsRecorder
from .._http_responses import response_data
from .._operation_faces import faced_operation
from ._hardcode_blocked import hardcode_blocked

pytestmark = pytest.mark.usefixtures("door_context", "as_the_platform")

# Infra router modules that carry NO projectable operation (metrics/health/native
# helpers). Excluded from the boot list so the stack loads only the operation-bearing
# routers — importing the prometheus/metrics modules mutates process-global
# multiproc state, which would leak into the metrics-CLI tests.
_INFRA_ROUTERS = frozenset(
    {
        "_tool_call",
        "health",
        "metrics",
        "metrics_settings",
        "observability_query",
        "observability_views",
        "prometheus",
        "tool_runs_settings",
    }
)


# The operations off the default surface, includable by name.
_TIER2_OPS = frozenset(
    {
        "add_scope_url",
        "apply_profile",
        "create_api_key",
        "create_claim_link",
        "create_conversation_route",
        "create_principal",
        "create_role",
        "create_sandbox_profile",
        "create_trigger_link",
        "delete_principal",
        "delete_role",
        "delete_scope",
        "delete_topic_verifier",
        "delete_trigger_link",
        "edit_api_key",
        "edit_sandbox_profile",
        "exchange_claim_token",
        "get_capabilities",
        "import_backup",
        "invoke_member_action",
        "list_member_actions",
        "list_members",
        "list_policy_versions",
        "list_principals",
        "list_public_routes",
        "list_role_versions",
        "list_roles",
        "list_routes",
        "list_scopes",
        "list_tokens_payload",
        "logout",
        "marketplace_install",
        "marketplace_uninstall",
        "marketplace_update",
        "marketplace_upgrade_all",
        "modify_api_key_scopes",
        "modify_role_grants",
        "pin_public_route",
        "put_vendor_app",
        "read_principal_end",
        "reencrypt_connector_tokens",
        "register_hook",
        "remove_scope_url",
        "revoke_api_key",
        "rollback_policy",
        "rollback_role",
        "set_topic_verifier",
        "setup_deployment",
        "unpin_public_route",
        "update_api_tools",
        "update_manifest",
        "update_principal",
        "update_role",
        "validate_condition",
    }
)


def _all_router_modules() -> list[str]:
    """Every OPERATION-bearing module in the product ``routers`` package — the HTTP
    surface a realistic deployment mounts, so each op's route template + method
    attach before projection."""
    return [
        info.name
        for info in pkgutil.iter_modules(_routers_pkg.__path__, _routers_pkg.__name__ + ".")
        if info.name.rsplit(".", 1)[-1] not in _INFRA_ROUTERS
    ]


@pytest.fixture(scope="module", autouse=True)
def _restore_global_app_surface():
    """Snapshot and restore the global router/manifest state around this module so the
    full suite stays order-independent."""
    manifest_before = app._manifest
    app._manifest = None
    surface_before = {(m.path, m.methods) for m in load_all_routes()}  # offline full import
    routes_before = dict(route_registry._routes)
    routing_before = [(m, m.route_template, m.http_method) for m in operation_registry.all()]
    try:
        with operation_registry.registrations_kept():
            yield
    finally:
        app._manifest = manifest_before
        route_registry._routes.clear()
        route_registry._routes.update(routes_before)
        for metadata, template, method in routing_before:
            metadata.route_template, metadata.http_method = template, method
        # The restored table must read back the complete offline surface — a partial
        # restore would leave the started/curated boot state leaking to the next reader.
        assert {(m.path, m.methods) for m in load_all_routes()} == surface_before


def _manifest(**api_tools: object) -> Manifest:
    body: dict = {"enabled": True}
    body.update(api_tools)
    # "none" pins the surface to exactly the operation-bearing routers listed here
    # (the infra routers are deliberately excluded), so the default core set does
    # not re-introduce the prometheus/metrics multiproc-state imports.
    return Manifest.model_validate(
        {"api_tools": body, "routers_modules": _all_router_modules(), "default_routers": "none"}
    )


# -- the projected surface is exactly the 293 default ops ---------


def test_projected_surface_is_the_expected_op_count():
    async def run():
        async with app.app_context(_manifest()):
            reg = operation_registry
            ops = reg.all()
            total = len(ops)
            tier1 = sorted(op.name for op in ops if hardcode_blocked(op, reg))
            tier2 = sorted(op.name for op in ops if is_tier2(op) and not hardcode_blocked(op, reg))

            # The registered surface decomposes by projection tier (each asserted below):
            # 351 total = 4 tier-1 (hardcode-blocked from projection) + 54 tier-2
            # (default-excluded, includable) + 293 tier-0 (default-projected). A destructive
            # tier-0 op is still default-projected under ``expose_destructive`` — a data write
            # or purge (``delete_*``, ``erase_*``, ``prune_runs``, ``prune_state_retention``)
            # is destructive but not authority_changing, so it stays tier-0 like
            # ``delete_conversation_config``; authority_changing writes (roles, api keys,
            # api_tools) and the ``access-control`` feature are the tier-2 set. The 36 states-surface
            # doors (module + state ``list``/``get``/``put``/``delete``, the record CRUD plus
            # ``search``/``fold``/``apply`` doors, the schema ``validate``/``check`` doors, the
            # mount/subjects/consumers/stats reads, ``prune_state_retention``, the pending-save
            # ``list``/``retry``/``discard`` doors, the migration history and the attachment holders reads, the
            # attach's check, the share and unshare of a state and of a template) are all
            # tier-0 CRUD over the states service, and the three hook-run doors (``list_hook_runs``,
            # ``retry_hook_run``, ``discard_hook_run``) and the four jq library doors are tier-0 like
            # them.
            assert total == 351, total
            # Tier-1 (never projectable): the three meta-executors, each running a
            # caller-named tool, plus ``get_me`` (``caller_context=True``).
            assert tier1 == ["create_schedule", "get_me", "run_tool", "submit_run"], tier1
            # The tier-2 set is the api_keys ops (all under /api/auth/*, including
            # create_claim_link) + the five role-management ops (create/edit/delete/
            # versions/rollback under /api/auth/roles*) + logout + exchange_claim_token
            # (authority_changing — a public credential door that must never project) +
            # import_backup + update_manifest + the four marketplace mutators + the two
            # plus the trigger-link mutators, register_hook, the two topic-verifier ops
            # (binding a lock REPLACES it, reaching the same state as unbinding),
            # create_conversation_route and apply_profile (the env-replace + fleet-recycle
            # door), plus the granular-config authority ops update_api_tools and
            # modify_role_grants (authority_changing) and modify_api_key_scopes (tier-2 by the
            # ``access-control`` tag, like the sibling api-key ops) plus setup_deployment
            # (authority_changing — the public deployment-initialize door, off /api/auth, that
            # must never project) — plus ``reencrypt_connector_tokens`` (the connector-token
            # KEK-rotation convergence sweep, authority_changing) plus ``put_vendor_app`` (stores a
            # connector's vendor app and its client secret, authority_changing) plus the five principals doors
            # (all under /api/auth/principals*) plus list_members (under /api/auth/members) plus the
            # two member-actions doors (list_member_actions under /api/auth/member-actions and
            # invoke_member_action, authority_changing, under /api/auth/member-actions/invoke) plus the
            # sandbox profiles' create and edit (the deployment's compute, authority_changing) — 54 in
            # all. ``get_me`` is tier-1 hardcode-blocked, not tier-2.
            assert set(tier2) == _TIER2_OPS, tier2

            # The default-projected surface = 293 (every op that is neither tier-1 nor
            # tier-2, destructive tier-0 ops included under the default ``expose_destructive``),
            # measured two ways.
            recorder = SimpleNamespace(tools=ProjectedToolsRecorder())
            projected = project_operations(recorder, ApiToolsConfig(), registry=reg)
            assert len(projected) == 293, len(projected)
            assert total - len(tier2) - len(tier1) == 293

            # The LIVE booted tool surface is the 293 projected ops PLUS the four
            # force-registered hidden mechanism tools installed at startup: the conversations
            # router's ``deliver_tool_completion`` (a parked TOOL turn's terminal, mapped via
            # reply_expr), the sessions' ``session_answer`` (a session ask's end put on its
            # session's queue), and the model call's ``model_call_resume`` (an answer to a paused
            # model call's question) and ``model_call_deliver_chained`` (a nested run's end), each
            # fired through ``run_tool`` by the resumer. None is an api_tools projection
            # (``projected`` stays 293) — they are mandatory mechanisms registered independently
            # of the api_tools toggle and carried on the live surface like any hidden tool, so
            # the live count is 297.
            hidden_bridges = {
                "deliver_tool_completion",
                "session_answer",
                "model_call_resume",
                "model_call_deliver_chained",
            }
            live = await app.tools.get_tools()
            assert set(live) == set(projected) | hidden_bridges
            for name in hidden_bridges:
                assert (live[name].meta or {}).get("tai42/hidden") is True
            assert len(live) == 297

            # Tier-1 and default tier-2 never appear on the live surface.
            assert "run_tool" not in live
            assert "submit_run" not in live
            assert "create_schedule" not in live
            # The pending-save operator doors project as tools by their operation names.
            assert {
                "list_state_pending_saves",
                "retry_state_pending_save",
                "discard_state_pending_save",
            } <= set(live)
            assert "update_manifest" not in live  # tier-2, not included
            assert "delete_scope" not in live  # tier-2 by the access-control tag

    asyncio.run(run())


# -- destructiveHint on destructive ops, absent on reads ----------


def test_destructive_hint_present_on_mutations_absent_on_reads():
    async def run():
        async with app.app_context(_manifest()):
            live = await app.tools.get_tools()

            def hint(name: str) -> object:
                assert name in live, f"{name} not projected"
                ann = live[name].annotations
                return getattr(ann, "destructiveHint", None) if ann is not None else None

            # A DELETE op (declared destructive).
            assert hint("unregister_hook") is True
            # A mutating POST op tagged destructive.
            assert hint("remove_tool") is True
            assert hint("notify_user") is True
            # A GET read carries no destructive hint.
            assert hint("list_system_kinds") in (None, False)
            assert hint("list_hooks") in (None, False)
            assert hint("list_channels") in (None, False)

    asyncio.run(run())


def test_stored_entry_reads_project_as_reads_and_get_template_returns_its_schema(monkeypatch):
    """``read_resource`` projects at the tier of ``stat_resource``; ``get_template`` keeps its
    projection and its tool result is the ``TemplateEntry``: the content and the inferred
    schema side by side."""
    from .._fakes.memory_storage import InMemoryBytesStorage
    from .._fakes.ownership_check import set_ownership_gate
    from .._fakes.stored_file_ownership import install_stored_file_ownership, records_of

    read_op = faced_operation(operation_registry, "read_resource")
    stat_op = faced_operation(operation_registry, "stat_resource")
    assert [(hardcode_blocked(op, operation_registry), is_tier2(op)) for op in (read_op, stat_op)] == [
        (False, False),
        (False, False),
    ]
    store = InMemoryBytesStorage()
    store.put("greet.txt", b"Hello {{ name }}", "text/plain")

    async def run():
        async with app.app_context(_manifest()):
            monkeypatch.setattr(app._storage_registry, "_provider", store)
            install_stored_file_ownership(monkeypatch, records_of(store.items))
            set_ownership_gate(monkeypatch, enable=False)
            live = await app.tools.get_tools()
            for name in ("read_resource", "stat_resource", "get_template"):
                ann = live[name].annotations
                assert (getattr(ann, "destructiveHint", None) if ann is not None else None) in (None, False)
            entry = await app.tools.run_tool("get_template", {"template_id": "greet.txt"})
            assert entry["kind"] == "text"
            assert entry["content"] == "Hello {{ name }}"
            assert entry["schema"]["required"] == ["name"]
            assert entry["schema_error"] is None
            read = await app.tools.run_tool("read_resource", {"resource_id": "greet.txt"})
            assert read == {
                "kind": "text",
                "id": "greet.txt",
                "content_type": "text/plain",
                "size": 16,
                "content": "Hello {{ name }}",
            }

    asyncio.run(run())


# -- interactions read tools are agent-callable through the projected surface ---


def test_interactions_read_tools_are_agent_callable():
    """``list_interactions`` and ``list_pending_interactions`` are agent-callable platform
    tools via the SAME operation-projection surface (and the SAME ``tai42_app.tools``
    registry + ``run_tool`` dispatch) that carries ``ask`` and ``answer_interaction``:
    both are default-projected reads, so an agent dispatches them by name. A same-named
    ``tools/builtin`` shim is impossible — it would trip the duplicate-bind boot guard —
    so the projected surface IS the agent tool. This pins registration +
    invocation returning the operation's own result."""

    async def run():
        async with app.app_context(_manifest()):
            live = await app.tools.get_tools()
            assert "list_interactions" in live
            assert "list_pending_interactions" in live

            # Dispatched by name through the shared run_tool seam, returning the
            # operation's own result. The interactions store is unconfigured in this
            # harness, so each read answers its honest empty payload.
            page = await app.tools.run_tool("list_interactions", {})
            assert page == {
                "items": [],
                "total": 0,
                "page_size": 50,
                "next_cursor": None,
                "truncated": False,
                "unreadable": [],
            }
            parked = await app.tools.run_tool("list_pending_interactions", {})
            assert parked == {"items": [], "count": 0, "unreadable": []}

    asyncio.run(run())


# -- the duplicate-bind collision guard fires at boot -------------


def test_duplicate_bind_of_builtin_and_projection_fails_boot():
    """A manifest that hand-binds a tool named ``reload_config`` (via a
    ``tools[]`` module) while ``api_tools`` projects the SAME op name must fail
    boot loudly — never a running window with both surfaces. The tool binding
    raises on the duplicate name."""

    async def run():
        manifest = Manifest.model_validate(
            {
                "api_tools": {"enabled": True},
                "routers_modules": _all_router_modules(),
                "default_routers": "none",
                "tools": [{"title": "collide", "module": "tests.operations._fixtures.collide_projected"}],
            }
        )
        async with app.app_context(manifest):
            pass

    with pytest.raises(Exception, match="is already registered"):
        asyncio.run(run())


# -- tier-2 absent by default, includable ------------------------


def test_tier2_absent_by_default_but_projects_when_included():
    async def run():
        # Default: the tier-2 ops are off the live surface.
        async with app.app_context(_manifest()):
            live = await app.tools.get_tools()
            assert "update_manifest" not in live  # authority_changing flag
            assert "add_scope_url" not in live  # access-control tag

        # Explicitly included: they project as real live tools.
        async with app.app_context(_manifest(include=["update_manifest", "add_scope_url"])):
            live = await app.tools.get_tools()
            assert "update_manifest" in live
            assert "add_scope_url" in live

    asyncio.run(run())


def test_an_include_of_an_operation_whose_router_is_not_mounted_is_skipped_with_a_warning(caplog):
    """No router serving the operation is mounted, so its tool is not projected, even named in ``include``,
    and the skip is a WARNING naming why."""

    def manifest(**api_tools: object) -> Manifest:
        return Manifest.model_validate({"api_tools": {"enabled": True, **api_tools}, "default_routers": "none"})

    async def run():
        with caplog.at_level(logging.WARNING, logger="tai42_skeleton.operations.projection"):
            async with app.app_context(manifest(include=["create_api_key"])):
                live = await app.tools.get_tools()
                assert "create_api_key" not in live
                assert "list_system_kinds" not in live
                assert sorted(_TIER2_OPS & live.keys()) == []

    asyncio.run(run())

    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("'create_api_key'" in m and "its route is not served" in m for m in warned)


def test_every_operation_a_mounted_router_serves_is_served_by_the_route_registrys_own_answer():
    """Whether an operation's route is served is the route registry's answer, the one the projection reads."""

    async def run():
        async with app.app_context(_manifest()):
            routed = [op.name for op in operation_registry.all() if op.route_template is not None]
            assert "model_call" in routed
            assert [name for name in routed if not route_registry.serves_operation(name)] == []

    asyncio.run(run())


# -- tier-1 hardcode-blocked even when included -------------------


def test_tier1_blocked_even_when_explicitly_included(caplog):
    async def run():
        with caplog.at_level(logging.WARNING, logger="tai42_skeleton.operations.projection"):
            async with app.app_context(_manifest(include=["run_tool", "submit_run", "create_schedule"])):
                live = await app.tools.get_tools()
                # No meta-executor is projected despite the explicit include.
                assert "run_tool" not in live
                assert "submit_run" not in live
                assert "create_schedule" not in live

    asyncio.run(run())

    # The block is loud: a WARNING names each meta-executor kept off the surface.
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("run_tool" in m and "hardcode-blocked meta-executor" in m for m in warned)
    assert any("submit_run" in m and "hardcode-blocked meta-executor" in m for m in warned)
    assert any("create_schedule" in m and "hardcode-blocked meta-executor" in m for m in warned)


# -- get_me (caller-context identity op) is tier-1, never projectable --


def test_get_me_is_caller_context_tier1_never_projectable(caplog):
    """``get_me`` returns the caller's OWN capability projection from identity params
    the HTTP edge injects; as an MCP tool a caller would supply those params itself and
    read ANY principal's projection. It is ``caller_context=True`` (tier-1), so it must
    never reach the tool surface — not by default, and not even when explicitly
    included — with a loud, accurately-reasoned block log."""

    async def run():
        async with app.app_context(_manifest()):
            reg = operation_registry
            get_me_op = faced_operation(reg, "get_me")
            # Classified tier-1 (never projectable), NOT tier-2 (includable).
            assert hardcode_blocked(get_me_op, reg)
            assert not (is_tier2(get_me_op) and not hardcode_blocked(get_me_op, reg))

            # Absent from the default live surface AND from the raw projected set.
            live = await app.tools.get_tools()
            assert "get_me" not in live
            projected = project_operations(
                SimpleNamespace(tools=ProjectedToolsRecorder()), ApiToolsConfig(), registry=reg
            )
            assert "get_me" not in projected

        # Even when explicitly included it stays off the surface, with a loud log naming
        # it a caller-context identity op (not a meta-executor — the reason is accurate).
        with caplog.at_level(logging.WARNING, logger="tai42_skeleton.operations.projection"):
            async with app.app_context(_manifest(include=["get_me"])):
                live = await app.tools.get_tools()
                assert "get_me" not in live

    asyncio.run(run())

    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("get_me" in m and "caller-context identity op" in m for m in warned)


# -- user_tools curation coexists with api_tools -----------------


def test_user_tools_curation_coexists_with_api_tools():
    """``api_tools`` decides what is REGISTERED (projection); ``user_tools`` is the
    read-time user-facing tool view filter, carried in the live manifest and exposed
    to the tool-picking surface. Both apply: the projected op is registered AND the
    curated ``user_tools`` subset is preserved."""

    async def run():
        manifest = Manifest.model_validate(
            {
                "api_tools": {"enabled": True},
                "routers_modules": _all_router_modules(),
                "default_routers": "none",
                "user_tools": ["remove_tool", "list_hooks"],
            }
        )
        async with app.app_context(manifest):
            # api_tools projected the surface: the 293 projected ops plus the four
            # force-registered hidden mechanisms installed at startup (``deliver_tool_completion``,
            # ``session_answer``, ``model_call_resume`` and ``model_call_deliver_chained``), so 297
            # live.
            live = await app.tools.get_tools()
            assert "remove_tool" in live
            assert "list_hooks" in live
            assert len(live) == 297

            # user_tools curation is preserved and surfaced to the tool-picking surface (the
            # read-time view over the registered set). It lives on the LIVE in-process
            # manifest — asserted via ``live_manifest_typed`` here, NOT via ``get_manifest``:
            # ``GET /api/manifest`` serves the PERSISTED store view (markers intact, no secret
            # leak), which this in-process harness does not persist, so ``get_manifest`` would
            # return the empty persisted view. The curation verified here is the live one.
            assert sorted(app.admin.live_manifest_typed.user_tools) == ["list_hooks", "remove_tool"]

    asyncio.run(run())


# -- a tool whose operation needs nothing takes a call with no arguments ---


def test_the_route_list_tool_answers_the_routes_the_route_answers(monkeypatch):
    from starlette.requests import Request

    from tai42_skeleton.access_control import management
    from tai42_skeleton.app.epoch import current_epoch
    from tai42_skeleton.operations.api_keys import routes as route_doors
    from tai42_skeleton.routers import api_keys as api_keys_router

    async def _mappings() -> dict[str, str]:
        return {"/api/tools": "things"}

    monkeypatch.setattr(management, "get_all_route_mappings", _mappings)
    monkeypatch.setattr(route_doors, "access_control_settings", lambda: AccessControlSettings(enable=True))

    async def run():
        async with app.app_context(_manifest(include=["list_routes"])):
            serving = app_whose_lifespan_runs(app.http_app())
            current_epoch().record_serving_surface(serving)
            listed = await app.tools.run_tool("list_routes", {})
            served = await api_keys_router.list_routes(Request({"type": "http", "method": "GET", "headers": []}))
            assert served.status_code == 200
            assert listed == response_data(served)
            by_path = {entry["path"]: entry for entry in listed}
            assert by_path["/api/tools"]["mapped"] == "things"
            assert "/mcp" in by_path

    asyncio.run(run())


def test_the_fleet_restart_tool_called_with_no_arguments_reaches_the_whole_fleet(monkeypatch):
    from tai42_skeleton.config.service.service import ConfigService

    asked: list[list[str] | None] = []

    class _AskedError(Exception):
        pass

    async def _reload_fleet(self, targets, *, change):
        asked.append(targets)
        raise _AskedError

    monkeypatch.setattr(ConfigService, "reload_fleet", _reload_fleet)

    async def run():
        async with app.app_context(_manifest()):
            with pytest.raises(_AskedError):
                await app.tools.run_tool("fleet_reload_config", {})

    asyncio.run(run())
    assert asked == [None]


# -- a listing tool refuses a status its declared query does not take, as the HTTP door does ---


@pytest.mark.parametrize("listing", ["list_hook_runs", "list_state_pending_saves"])
def test_a_listing_tool_refuses_a_status_it_does_not_know(listing: str) -> None:
    async def run():
        async with app.app_context(_manifest()):
            with pytest.raises(ToolArgumentsRefusedError, match=r"invalid arguments: status: Input should be "):
                await app.tools.run_tool(listing, {"status": "held"})

    asyncio.run(run())


# -- the channel listing tool carries each channel's identity hint ---


def test_list_channels_tool_returns_entries_with_identity_hints():
    """The ``list_channels`` tool projected from the operation answers the same entries as
    ``GET /api/channels``: each registered channel's name and its declared hint."""
    from starlette.requests import Request
    from tai42_contract.channels import ChannelDelivery, SendOutcome

    from tai42_skeleton.routers import channels as channels_router

    from .._fakes.addressing_channels import DeliverOnlyChannel

    class _Plain(DeliverOnlyChannel):
        async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
            return self.outcome(delivery, [])

    class _Hinted(_Plain):
        identity_hint = "The number clients text."

    async def run():
        async with app.app_context(_manifest()):
            app.channels.register("b-plain", _Plain())
            app.channels.register("a-hinted", _Hinted())
            try:
                listing = await app.tools.run_tool("list_channels", {})
                served = await channels_router.list_channels(Request({"type": "http", "method": "GET", "headers": []}))
            finally:
                app._channel_registry.reset()
            assert served.status_code == 200
            assert listing == response_data(served)

    asyncio.run(run())


# -- the route tool refuses an unregistered channel like the HTTP door ---


def test_create_conversation_route_tool_refuses_an_unregistered_channel(monkeypatch):
    """The projected ``create_conversation_route`` tool (authority-changing, so present only when
    named in ``api_tools.include``) runs the same reference check as the HTTP door: a channel
    no plugin registered is refused before anything is bound or stored."""
    from fastmcp.exceptions import ToolError

    from tai42_skeleton.operations.errors import BadRequestError

    class _DurableManager:
        durable = True

    def _no_bind(*_args, **_kwargs):
        raise AssertionError("the channel refusal comes before the bind check")

    serve_operations_manager(monkeypatch, lambda: _DurableManager())
    check_route_keys_by(monkeypatch, _no_bind)

    async def run():
        async with app.app_context(_manifest(include=["create_conversation_route"])):
            live = await app.tools.get_tools()
            assert "create_conversation_route" in live
            with pytest.raises(ToolError, match=r"^route channel 'ghost' is not a registered channel$") as refused:
                await app.tools.run_tool(
                    "create_conversation_route",
                    {
                        "route_name": "line",
                        "door": "channel:ghost",
                        "target_kind": "tool",
                        "target_name": "list_channels",
                        "runs_as": "svc",
                        "our_identity": "+15550001111",
                    },
                )
            assert isinstance(refused.value.__cause__, BadRequestError)

    asyncio.run(run())


# -- the message-reaction tool ---


def test_the_reaction_operation_is_listed_as_send_conversation_reaction_alone():
    async def run():
        async with app.app_context(_manifest()):
            live = await app.tools.get_tools()
            assert "react_to_message" not in live
            assert sorted(live["send_conversation_reaction"].parameters["properties"]) == [
                "emoji",
                "message_id",
                "route_name",
            ]

    asyncio.run(run())


def test_the_reaction_tool_is_decided_on_the_reaction_route_and_answers_a_refusal_in_its_words(monkeypatch):
    """A run whose key the reaction route is not open to is refused before the operation; one whose key it is
    open to meets the operation, whose refusal reaches it in its own words."""
    from fastmcp.exceptions import ToolError
    from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM

    from tai42_skeleton.access_control import role_grants
    from tai42_skeleton.access_control.role_gate import reset_route_index
    from tai42_skeleton.authz.execution import bind_execution_identity
    from tai42_skeleton.operations.errors import NotFoundError, PermissionDeniedError

    from .._fakes.access_control_gate import set_access_control
    from ..access_control.conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores

    class _NoRoute:
        durable = True

        async def get_route(self, _name: str) -> None:
            return None

    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    pg.add_route("/api/conversations/line/messages/m-1/reaction", "reactions")
    pg.add_policy("k-open", scopes=["reactions"], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    pg.add_policy("k-narrow", scopes=["other"], policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    reset_route_index()
    role_grants.reset_role_grants_cache()
    serve_operations_manager(monkeypatch, _NoRoute)
    manifest = Manifest.model_validate(
        {
            "api_tools": {"enabled": True},
            "routers_modules": ["tai42_skeleton.routers.conversations"],
            "default_routers": "none",
        }
    )

    async def react_as(key: str) -> None:
        async with bind_execution_identity(key, bound_fingerprint="fp", door="schedule", owner=None):
            await app.tools.run_tool(
                "send_conversation_reaction", {"route_name": "line", "message_id": "m-1", "emoji": "👍"}
            )

    async def run():
        async with app.app_context(manifest):
            with pytest.raises(PermissionDeniedError, match="insufficient scope"):
                await react_as("k-narrow")
            with pytest.raises(ToolError, match=r"^conversation route not found: 'line'$") as refused:
                await react_as("k-open")
            assert isinstance(refused.value.__cause__, NotFoundError)

    asyncio.run(run())
