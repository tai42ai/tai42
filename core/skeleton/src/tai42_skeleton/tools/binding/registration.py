"""The ``@app.tools.tool`` / ``toolkit`` / ``mcp_tools`` registration decorators and the tool-info registry surface."""

import logging
import sys
import types
from collections.abc import Iterable, Sequence
from inspect import Parameter
from typing import TYPE_CHECKING, Annotated, Any, Final

from fastmcp.tools.base import Tool
from pydantic import Field
from tai42_contract.manifest import ExtensionElement, TaiMCPConfig
from tai42_contract.tools import ToolRetryPolicy

from tai42_skeleton.connectors.entry_settings import entry_settings
from tai42_skeleton.connectors.managed_listing import served_prefix
from tai42_skeleton.manifest import selection_admits
from tai42_skeleton.tools.adapters.lc_tool_to_func import lc_tool_to_func
from tai42_skeleton.tools.adapters.mcp_tool_to_func import mcp_tool_to_func
from tai42_skeleton.tools.binding.branch import _BranchBindingMixin, branch_names, layers_beneath
from tai42_skeleton.tools.binding.call_connection import (
    CONNECTION_ARGUMENT,
    connection_argument_description,
    refuse_an_own_connection_argument,
    takes_connection_argument,
)
from tai42_skeleton.tools.binding.resolution import MCP_VIRTUAL_MODULE_PREFIX
from tai42_skeleton.tools.binding.surface import surface_name_holder
from tai42_skeleton.tools.naming import (
    name_length_refusal,
    name_taken_refusal,
    normalized_name,
    toolkit_tool_name,
)

if TYPE_CHECKING:
    import mcp
    from tai42_contract.app import RouteAction
    from tai42_contract.tools import TemplateRefsExtractor, ToolRefsExtractor

    from tai42_skeleton.manifest import Manifest

logger = logging.getLogger(__name__)

#: Why a listed tool is skipped whose input schema cannot be adapted.
UNUSABLE_SCHEMA: Final = "unusable_schema"


def adapt_mcp_tool(config: TaiMCPConfig, tool: "mcp.types.Tool", name: str, schema_max_depth: int) -> Any:
    """The callable an MCP server's ``tool`` binds as under ``name``; raises on an unusable schema.

    A managed entry whose connector is ``many`` gives the callable the ``connection`` argument.
    """
    return mcp_tool_to_func(
        config=config,
        tool=tool,
        name=name,
        module=MCP_VIRTUAL_MODULE_PREFIX + config.title,
        schema_max_depth=schema_max_depth,
        connection_parameter=_connection_parameter(config, tool),
    )


def _connection_parameter(config: TaiMCPConfig, tool: "mcp.types.Tool") -> Parameter | None:
    if config.managed is None or not takes_connection_argument(config.managed.connector_id):
        return None
    connector_id = config.managed.connector_id
    refuse_an_own_connection_argument(tool.name, connector_id, (tool.inputSchema or {}).get("properties", {}))
    return Parameter(
        CONNECTION_ARGUMENT,
        kind=Parameter.KEYWORD_ONLY,
        default=None,
        annotation=Annotated[str | None, Field(description=connection_argument_description(connector_id))],
    )


def _refuse_unread_options(options: dict[str, Any]) -> None:
    """Raise ``TypeError`` where ``options`` name an option of fastmcp's tool that no run of a tool reads."""
    for option in ("timeout", "run_in_thread"):
        if option in options:
            raise TypeError(f"a tool takes no {option!r} option: no run of a tool reads one")


class _RegistrationMixin(_BranchBindingMixin):
    """Registers tools/toolkits/remote-MCP tools onto the live server and exposes the tool-info registry surface."""

    def tool(
        self,
        *args,
        force=False,
        tool_refs: "ToolRefsExtractor | None" = None,
        template_refs: "TemplateRefsExtractor | None" = None,
        retry: ToolRetryPolicy | None = None,
        tier: "RouteAction | None" = None,
        extras_keys: frozenset[str] | None = None,
        **kwargs,
    ) -> Any:
        _refuse_unread_options(kwargs)
        func_to_register = None
        decorator_args = args

        # A prebuilt FastMCP ``Tool`` object (e.g. a preset's baked transform) is
        # registered DIRECTLY, preserving its typed schema — it is not callable, so
        # detect it explicitly alongside the callable/decorator forms.
        if args and (callable(args[0]) or isinstance(args[0], Tool)):
            func_to_register = args[0]
            decorator_args = args[1:]

        def decorator(func):
            if not self._manifest:
                return func

            name = kwargs.get("name") or (func.name if isinstance(func, Tool) else func.__name__)
            module = "" if isinstance(func, Tool) else func.__module__
            if not (force or self._manifest.should_include_tool(name, module)):
                return func
            # A malformed policy (a dict is accepted and coerced) is refused before anything binds.
            policy = None if retry is None else ToolRetryPolicy.model_validate(retry)
            bound = self.bind_tool_func(*decorator_args, tool_refs=tool_refs, **kwargs)(func)
            self._register_declarations(
                name,
                tool_refs=tool_refs,
                template_refs=template_refs,
                retry=policy,
                tier=tier,
                extras_keys=extras_keys,
            )
            return bound

        if func_to_register is not None:
            return decorator(func_to_register)

        return decorator

    def _register_declarations(
        self,
        name: str,
        *,
        tool_refs: "ToolRefsExtractor | None",
        template_refs: "TemplateRefsExtractor | None",
        retry: ToolRetryPolicy | None,
        tier: "RouteAction | None",
        extras_keys: frozenset[str] | None,
    ) -> None:
        """Register a tool's declarations under ``name``, once it is bound there.

        A refused bind so leaves what the holder of the name declared.
        """
        # Each declared refs extractor lands keyed by the bound name.
        if tool_refs is not None:
            self._tool_refs_registry.register(name, tool_refs)
        if template_refs is not None:
            self._template_refs_registry.register(name, template_refs)
        if retry is not None:
            self._tool_retry_registry.register(name, retry)
        # Likewise for the declared registration tier — the declarative form of
        # ``app.tools.register_tier``, keyed by the bound name so both the authoring
        # gate and the run-time fence read it.
        if tier is not None:
            self._registration_tier_registry.register(name, tier)
        # Likewise for the declared door-extras keys — keyed by the bound name so the
        # visit's extras check (and a preset's inherited-keys walk) reads it. An empty
        # declaration is the default (no extras), so only a non-empty set is registered.
        if extras_keys:
            self._tool_extras_registry.register(name, frozenset(extras_keys))

    def tool_refs_extractor(self, name: str) -> "ToolRefsExtractor | None":
        """The tool-references extractor of the tool ``name``: a base tool's declared one, a branch's composed one.

        ``None`` when there is none.
        """
        return self._tool_refs_registry.get(name)

    def template_refs_extractor(self, name: str) -> "TemplateRefsExtractor | None":
        """The declared template-references extractor a base tool registered under ``name``.

        ``None`` when it declared none.
        """
        return self._template_refs_registry.get(name)

    def toolkit(self, *args, **kwargs):
        _refuse_unread_options(kwargs)
        func_to_register = None
        decorator_args = args

        if args and callable(args[0]):
            func_to_register = args[0]
            decorator_args = args[1:]

        def decorator(func):
            if not self._manifest:
                return func

            for t in func().get_tools():
                toolkit_name = kwargs.get("name", func.__name__)
                name = toolkit_tool_name(toolkit_name, t.name)

                if not self._manifest.should_include_tool(name=name, module=func.__module__):
                    continue

                adapted_tool = lc_tool_to_func(t, name=name, module=func.__module__)

                tool_kwargs = kwargs.copy()
                tool_kwargs["name"] = name
                self.bind_tool_func(*decorator_args, **tool_kwargs)(adapted_tool)

            return func

        if func_to_register:
            return decorator(func_to_register)

        return decorator

    def mcp_tools(self, config: TaiMCPConfig, tools) -> None:
        manifest = self._require_manifest()
        virtual_module = MCP_VIRTUAL_MODULE_PREFIX + config.title
        if virtual_module not in sys.modules:
            sys.modules[virtual_module] = types.ModuleType(virtual_module)

        # Reset so a reload cleanly re-tracks what this MCP binds now, and keep the full
        # listing this bind consumes: the advertised-tools read and the selection check
        # answer from it, a read during the bind included. A bind that raises drops the
        # listing again, so a server whose bind failed holds none and its failed record answers.
        self._mcp_bound_tools[config.title] = set()
        self._app._mcp_skipped_tools[config.title] = {}
        tools = list(tools)
        self._app._mcp_listed_tools[config.title] = tools
        try:
            self._bind_listed_mcp_tools(manifest, config, tools)
        except BaseException:
            self._app._mcp_listed_tools.pop(config.title, None)
            raise

    def _bind_listed_mcp_tools(self, manifest: "Manifest", config: TaiMCPConfig, tools: list["mcp.types.Tool"]) -> None:
        """Bind the selected tools of ``config``'s listing ``tools``, recording each one it skips and why.

        A connector's mounted server carries its selection and its tools' extensions on ``config``; a
        manifest entry's are the manifest's.

        A tool is skipped whose served name is too long, whose served name or a branch's of it is
        taken, or whose input schema cannot be adapted; every other tool of the server still binds.
        """
        # Resolve the schema-depth bound ONCE, up front and outside the per-tool skip
        # guard below, so a malformed TAI_MCP_SCHEMA_MAX_DEPTH surfaces loudly as a
        # config error instead of being caught per tool and mis-logged as every tool
        # advertising an unusable schema.
        schema_max_depth = entry_settings(config).schema_max_depth
        skipped = self._app._mcp_skipped_tools[config.title]
        servers = self._app._mounted_servers
        mounted = config.title in servers
        prefix = served_prefix(servers, config.title)

        for t in tools:
            name = normalized_name(prefix, t.name)
            if mounted:
                self._tool_registry.attach(name, config.extensions.get(name, []))
                selected = selection_admits(name, config.include, config.exclude)
            else:
                selected = manifest.should_include_mcp_tool(name=name, title=config.title)
            if not selected:
                continue

            refusal = name_length_refusal(name) or self._taken_refusal(name)
            if refusal is not None:
                logger.warning("MCP server %r: its tool %r is skipped: %s", config.title, t.name, refusal)
                skipped[name] = refusal
                continue

            try:
                adapted_tool = adapt_mcp_tool(config, t, name, schema_max_depth)
            except Exception:
                # A single tool advertising an unusable schema (empty anyOf/oneOf,
                # over-depth nesting) is SKIPPED with a loud log, never allowed to
                # take down the whole binding pass / startup — every other tool this
                # server advertises still binds. ``bind_tool_func`` stays OUTSIDE
                # this guard so a genuine registration bug still raises loudly.
                logger.error(
                    "MCP server %r advertised tool %r with an unusable schema; "
                    "skipping this tool (every other tool still binds)",
                    config.title,
                    t.name,
                    exc_info=True,
                )
                skipped[name] = UNUSABLE_SCHEMA
                continue
            # The server's display and behaviour-hint fields ride onto the bound tool (and
            # every branch of it) verbatim; its ``_meta`` and ``execution`` do not (see
            # ``mcp_tool_to_func``).
            self.bind_tool_func(owner=config.title, title=t.title, annotations=t.annotations, icons=t.icons)(
                adapted_tool
            )

    def _taken_refusal(self, name: str) -> str | None:
        """Why a tool cannot bind as ``name``: that name or a branch's its extensions give it is held."""
        branches = branch_names(name, self._tool_registry.tool_extensions_iterator(name))
        for wanted in (name, *sorted(branches)):
            holder = surface_name_holder(self._fast_mcp, wanted)
            if holder is not None:
                return name_taken_refusal(wanted, holder)
        return None

    def register_tool_info(self, name: str, combos: Sequence[Sequence[ExtensionElement]] | None = None) -> None:
        self._tool_registry.register_tool(name, combos)

    def unregister_tool_info(self, name: str) -> None:
        self._tool_registry.unregister_tool(name)

    def unregister_tool_base(self, tool_name: str) -> list[str]:
        return self._tool_registry.unregister_tool_base(tool_name)

    def base_of(self, name: str) -> str:
        return self._tool_registry.base_of(name)

    def tools_beneath(self, name: str) -> list[str]:
        """The tools the branch ``name`` stands on: its base, then each layer beneath it; none for any other name."""
        base = self.base_of(name)
        if base == name:
            return []
        return [base, *layers_beneath(base, self._tool_registry.tool_extensions_iterator(base), name)]

    def branches_of(self, base: str) -> list[str]:
        return self._tool_registry.branches_of(base)

    def is_branch(self, name: str) -> bool:
        return self._tool_registry.is_branch(name)

    def mcp_bound_names(self, title: str) -> frozenset[str]:
        """The tool names currently bound by the MCP server ``title``.

        A read-only snapshot of the per-title bound-tool map (empty for an unknown title).
        """
        return frozenset(self._mcp_bound_tools.get(title, set()))

    def serving_connectors(self, names: Iterable[str]) -> dict[str, str]:
        """The id of the connector whose mounted server's tool each of ``names`` is, or is a branch of, by name.

        A name no mounted server bound is left out.
        """
        asked = frozenset(names)
        return {
            name: server.ref.connector_id
            for title, server in dict(self._app._mounted_servers).items()
            for name in asked & self.mcp_bound_names(title)
        }

    def available_extensions(self) -> list[dict[str, Any]]:
        return self._extension_registry.available_extensions()
