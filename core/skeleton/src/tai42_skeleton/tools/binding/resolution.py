"""Tool lookup, the execution-identity authorization seam, and retry-policy resolution over the live server."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastmcp.tools.base import Tool
from fastmcp.tools.tool_transform import TransformedTool
from tai42_contract.tools import TOOL_META_TURN_TIMEOUT_SECONDS, ToolRetryPolicy, ToolRunKind
from tai42_kit.utils.data.recorded_arguments import recorded_tool_arguments

from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.binding.state import _ToolBindingBase
from tai42_skeleton.tools.binding.surface import remove_surface_tool, surface_name_holder, tool_surface_generation
from tai42_skeleton.tools.declared_listing import declared_schema_listing

if TYPE_CHECKING:
    from tai42_skeleton.authz.identity import CallerIdentity

# Namespace for the synthetic modules that own remote-MCP wrapper functions, so
# a manifest title can never shadow (or be shadowed by) a real importable module
# in ``sys.modules``.
MCP_VIRTUAL_MODULE_PREFIX = "tai42_mcp_virtual."


def mcp_server_title(module: str) -> str | None:
    """The title of the MCP server whose tools are of ``module``, or ``None`` where it is no server's."""
    if not module.startswith(MCP_VIRTUAL_MODULE_PREFIX):
        return None
    return module.removeprefix(MCP_VIRTUAL_MODULE_PREFIX)


class _ResolutionMixin(_ToolBindingBase):
    """Resolves a tool name to its bound ``Tool``, authorizes a dispatch, and reads a dispatch's retry policy."""

    # -- execution-identity seam ----------------------------------------------

    @staticmethod
    def _bound_execution_identity() -> "CallerIdentity | None":
        """The execution identity bound to the current fire, or ``None`` outside one.

        Imported inside the function: ``authz`` reaches back into this module.
        """
        from tai42_skeleton.authz.execution_identity import get_execution_identity

        return get_execution_identity()

    async def _authorize_execution_dispatch(
        self, identity: "CallerIdentity", tool_name: str, call_arguments: dict[str, Any]
    ) -> None:
        """Authorize one tool dispatch against the bound execution ``identity``.

        A denial raises ``PermissionDeniedError`` out of the dispatch.

        Call ONLY with a non-``None`` identity. The registries handed to the decision are
        the live ones, so a reload is reflected immediately; an unsettled surface is
        retried once behind the reload gate, since a background fire has no client to
        retry it and would otherwise be lost.
        """
        from tai42_skeleton.app.reload_gate import reload_gate
        from tai42_skeleton.authz.execution import authorize_execution_tool_call
        from tai42_skeleton.authz.resolver import OperationSurfaceUnsettledError

        async def _authorize() -> None:
            await authorize_execution_tool_call(
                identity,
                tool_name,
                call_arguments,
                tool_registry=self._tool_registry,
                preset_manager=self._app.preset_manager,
            )

        try:
            await _authorize()
        except OperationSurfaceUnsettledError:
            if not await reload_gate.wait_out():
                raise
            await _authorize()

    # -- lookup / invocation ---------------------------------------------------

    async def get_tools(self) -> dict[str, Tool]:
        """Every listed tool by name, with its schemas as the server shapes them for a client.

        Read through the server's middleware chain, so a schema reaches every in-process reader
        exactly as an MCP ``tools/list`` advertises it (``$ref`` inlined), except that a pausing
        tool keeps its declared output schema: the park markers are advertised on the MCP
        listing only (:func:`declared_schema_listing`).
        """
        with declared_schema_listing():
            tools = await self._fast_mcp.list_tools()
        return {t.name: t for t in tools}

    async def served_bases(self) -> dict[str, Tool]:
        """Every tool the LIVE serving core's server serves, by name, as the bind registered it.

        The live core even while a build is in flight, the core the combo check's extension
        registry is read from. Read past the server's middleware chain, so a tool is the
        registered object a combo binds over, never the client-shaped listing :meth:`get_tools`
        returns; the server's visibility filter applies as it does to :meth:`get_tool`.
        """
        fast_mcp = self._app._live_serving_core._fast_mcp
        return {t.name: t for t in await fast_mcp.list_tools(run_middleware=False)}

    async def get_tool(self, key: str) -> Tool:
        """The tool bound to ``key`` on the serving core, from that core's index when it holds it.

        The index and the server it answers for come from ONE core read (the core under
        construction in an epoch build's own work, else the live one), and the generation is read
        before the server is asked, so an answer given while the surface moved is never served after it.
        """
        core = self._app._serving_core
        index, fast_mcp = core._tool_index, core._fast_mcp
        generation = tool_surface_generation()
        held = index.lookup(key, generation)
        if held is not None:
            return held
        mcp_tool = await fast_mcp.get_tool(key)
        if mcp_tool is None:
            # FastMCP returns None for an unregistered name; the contract promises
            # a Tool, so fail loud with the name rather than leaking None. Never stored,
            # so a tool registered after this miss is found on the next call.
            raise UnknownToolError(key)
        index.store(key, mcp_tool, generation)
        return mcp_tool

    async def has_tool(self, key: str) -> bool:
        """Whether a tool is bound to ``key``: the one-name lookup :meth:`get_tool` answers, never a full listing."""
        try:
            await self.get_tool(key)
        except UnknownToolError:
            return False
        return True

    async def _resolve_run_target(self, key: str) -> Tool:
        """Resolve ``key`` to its bound tool for a RUN, waiting out an in-flight reload.

        A reload rebuilds the tool registry non-atomically (the FastMCP server is torn
        down and re-registered under the reload gate), so a run that resolves mid-rebuild
        can miss a tool that is bound both before and after — e.g. a backend worker job
        dispatched while the boot self-resync reload is still rebuilding. This is the
        run-surface half of the retriable ``reloading`` contract the HTTP/MCP edges
        answer with a 503/``ToolError``: on a miss, wait for any reload holding the gate
        to release, then re-resolve once. A genuinely unknown tool (no reload in flight)
        still fails fast — the gate is uncontended and the second lookup raises again — and one
        asked for by the reload's own work, a reload handler say, fails at once: the reload
        waits for that work, so waiting for the reload would end neither.
        """
        from tai42_skeleton.app.reload_gate import reload_gate

        try:
            return await self.get_tool(key)
        except UnknownToolError:
            if not await reload_gate.wait_out():
                raise
            return await self.get_tool(key)

    def remove_tool(self, name: str) -> None:
        """Remove the bound tool ``name``, with its pause mark, its run kind and its tool-references extractor."""
        remove_surface_tool(self._fast_mcp, name)
        self._tool_pause_registry.unregister(name)
        self._tool_run_kind_registry.unregister(name)
        self._tool_refs_registry.unregister(name)

    def name_holder(self, name: str) -> str | None:
        """Who holds the bound tool name ``name``, a tool's or a branch's, as its bind recorded it.

        ``preset <name>``, ``connector <name>``, ``the manifest entry <title>`` (a ``tools`` or an ``mcp`` entry's) or
        ``the platform``; ``None`` where nothing is bound under ``name``.
        """
        return surface_name_holder(self._fast_mcp, name)

    def tool_title(self, func) -> str:
        manifest = self._require_manifest()
        title = mcp_server_title(func.__module__)
        return manifest.find_title(func.__module__) if title is None else title

    async def resolve_door_target(self, key: str) -> Tool | None:
        """The tool of a call's name, resolved as for a run, or ``None`` where the name is of none.

        The seam reads its retry policy and the connector its item names, and hands it to the door's
        ``DoorCall``, whose ``target`` says what an unknown name is: a refusal in the door's own words, or for a
        handle with no identity bound the tool it was built over, run with no retry policy and no connection.
        """
        try:
            return await self._resolve_run_target(key)
        except UnknownToolError:
            return None

    async def recorded_arguments(self, key: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """``arguments`` of a call of ``key`` as a record holds them: each its tool's schema marks a secret is wrapped.

        A name of no tool has no schema to read them by: they are recorded as given.
        """
        return recorded_tool_arguments(arguments, await self.resolve_door_target(key))

    async def declared_extras(self, name: str) -> frozenset[str]:
        """The door ``extras`` keys a dispatch of ``name`` is declared to read, resolved from the live target.

        Declared keys key on the REGISTERED tool name (the ``extras_keys`` parameter of
        ``@app.tools.tool``). A preset-backed dispatch carries its own name but runs the base tool's
        body, so an undeclared transformed tool walks its ``parent_tool`` chain and inherits the
        first declared ancestor's keys — the base tool's declared read surface travels with the
        body. A target with no declaration anywhere in its chain reads no extras (an empty set). An
        unknown name reads none — the caller's own dispatch surfaces the not-found, never this
        lookup.
        """
        declared = self._tool_extras_registry.get(name)
        if declared is not None:
            return declared
        try:
            tool_obj: Tool = await self._resolve_run_target(name)
        except UnknownToolError:
            return frozenset()
        while isinstance(tool_obj, TransformedTool):
            tool_obj = tool_obj.parent_tool
            declared = self._tool_extras_registry.get(tool_obj.name)
            if declared is not None:
                return declared
        return frozenset()

    async def pauses(self, key: str) -> bool:
        """Whether a dispatch of ``key`` can return a park signal.

        ``key`` was recorded as able to pause at bind (a declared tool, a branch of one, a branch
        minted by a ``pauses=True`` extension), or it resolves to a preset whose ``parent_tool``
        chain reaches such a tool. An unknown name answers ``False``: its own dispatch surfaces
        the not-found.
        """
        recorded = await self._first_recorded_along_chain(
            key, lambda name: True if name in self._tool_pause_registry else None
        )
        return recorded is True

    async def run_kind(self, key: str) -> ToolRunKind:
        """The run kind an outermost dispatch of ``key`` starts.

        ``key``'s own record (a branch whose stack relocates execution is recorded ``"tool"``), else
        the first of its ``parent_tool`` chain's (a preset over a declaring tool), else ``"tool"``. An
        unknown name answers ``"tool"``: its own dispatch surfaces the not-found.
        """
        declared = await self._first_recorded_along_chain(key, self._tool_run_kind_registry.get)
        return declared if declared is not None else "tool"

    async def declared_turn_timeout(self, key: str) -> Any:
        """The turn timeout the tool ``key`` declares in its meta, as declared; ``None`` where it declares none.

        An unknown name answers ``None``: its own dispatch surfaces the not-found.
        """
        try:
            tool = await self.get_tool(key)
        except UnknownToolError:
            return None
        return (tool.meta or {}).get(TOOL_META_TURN_TIMEOUT_SECONDS)

    async def _first_recorded_along_chain[T](self, key: str, recorded: Callable[[str], T | None]) -> T | None:
        """What ``recorded`` answers for ``key``, else for the first tool of its ``parent_tool`` chain it answers for.

        ``None`` where no name of the chain is recorded, and for an unknown name.
        """
        own = recorded(key)
        if own is not None:
            return own
        try:
            tool_obj: Tool = await self._resolve_run_target(key)
        except UnknownToolError:
            return None
        while isinstance(tool_obj, TransformedTool):
            tool_obj = tool_obj.parent_tool
            found = recorded(tool_obj.name)
            if found is not None:
                return found
        return None

    def _retry_policy_for(self, key: str, mcp_tool: Tool) -> ToolRetryPolicy | None:
        """The declared retry policy governing a dispatch of ``key``, or ``None``.

        Declared policies key on the REGISTERED base tool name (the ``retry``
        parameter of ``@app.tools.tool``). A preset-backed dispatch carries its own
        name but runs the base tool's body with baked constants, so an undeclared
        transformed tool walks its ``parent_tool`` chain and inherits the first
        declared ancestor's policy — the idempotency claim travels with the body.
        An extension BRANCH tool inherits nothing: its stack may compose or
        relocate execution the base's declaration never spoke for (a chain re-fires
        OTHER tools), so only an exact-name declaration could ever arm it —
        deliberately conservative on the double-send side.
        """
        policy = self._tool_retry_registry.get(key)
        tool_obj = mcp_tool
        while policy is None and isinstance(tool_obj, TransformedTool):
            tool_obj = tool_obj.parent_tool
            policy = self._tool_retry_registry.get(tool_obj.name)
        return policy
