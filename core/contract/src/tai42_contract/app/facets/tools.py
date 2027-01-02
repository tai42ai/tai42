"""The tool facet: registration, lookup and dispatch of tools and toolkits.

The vendor return type fastmcp ``Tool`` is ``TYPE_CHECKING``-only; an in-process tool is the
framework-neutral :class:`~tai42_contract.tools.ClientTool` handle.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, overload, runtime_checkable

from tai42_contract.app.facets.routing import RouteAction
from tai42_contract.manifest import ExtensionElement
from tai42_contract.retry import RetryLevel
from tai42_contract.tools import (
    TOOLS_REFEREE_KIND,
    ClientTool,
    StateTemplateDetachReferee,
    TemplateRef,
    TemplateRefsExtractor,
    ToolDeleteCascade,
    ToolDeleteReferee,
    ToolRefsExtractor,
    ToolRenameCascade,
    ToolRenameReferee,
    ToolRunKind,
)

if TYPE_CHECKING:
    from fastmcp.tools import Tool

# Preserves the decorated callable's type through ``tool`` / ``toolkit`` so
# ``@app.tools.tool`` keeps the wrapped function's signature instead of ``Any``.
F = TypeVar("F", bound=Callable[..., Any])


@runtime_checkable
class AppTools(Protocol):
    """Tool + toolkit registration / lookup surface."""

    # Bare ``@app.tools.tool`` decorates the function directly (returns it
    # unchanged); parameterized ``@app.tools.tool(...)`` returns the decorator.
    # Both keep the wrapped function's type. ``tool_refs`` is the optional declared
    # :data:`ToolRefsExtractor`: called with any kwargs blob this base tool receives,
    # unvalidated, it returns one :class:`ComposedToolRef` per place the blob names a
    # tool (none when it names none), raises ``ValueError`` with a value-free text for
    # an off-shape blob, and any other exception is a plugin bug (registered only when
    # the manifest includes the tool). ``template_refs`` is the optional declared
    # :data:`TemplateRefsExtractor`, with the same calling contract, answering one
    # :class:`TemplateRef` per stored template id the blob names (likewise registered only
    # when the manifest includes the tool). ``tier`` is the optional declared registration tier (a
    # :data:`RouteAction`): ``fenced``/``secret`` gates both AUTHORING a preset over the
    # tool AND RUNNING it (admin-only); ``read``/``write`` carry no execution gate. It is
    # the declarative form of :meth:`register_tier` and, like the two above, registers
    # only when the manifest includes the tool. ``extras_keys`` declares the door
    # ``extras`` keys this tool reads through :meth:`extras`; a key a target does not
    # declare is refused before the run, and a preset inherits its base tool's keys
    # (likewise registered only when the manifest includes the tool). A tool that can
    # pause declares ``meta={TOOL_META_PAUSES: True}`` (see :meth:`pauses`). A registration
    # raises :class:`ToolAlreadyRegisteredError` when a tool of that name is already bound.
    @overload
    def tool(self, func: F, /) -> F: ...
    @overload
    def tool(
        self,
        *args: Any,
        force: bool = False,
        tool_refs: ToolRefsExtractor | None = None,
        template_refs: TemplateRefsExtractor | None = None,
        tier: RouteAction | None = None,
        extras_keys: frozenset[str] | None = None,
        **kwargs: Any,
    ) -> Callable[[F], F]: ...

    @overload
    def toolkit(self, target: F, /) -> F: ...
    @overload
    def toolkit(self, *args: Any, **kwargs: Any) -> Callable[[F], F]: ...

    def tool_title(self, func: Callable[..., object]) -> str:
        """Return the human-facing title of the tool implemented by ``func``."""
        ...

    async def get_tool(self, key: str) -> Tool:
        """Return the assembled tool registered under ``key``."""
        ...

    async def has_tool(self, key: str) -> bool:
        """Whether a tool is registered under ``key``, answered by a lookup of that one name."""
        ...

    async def get_tools(self) -> dict[str, Tool]:
        """Return every assembled tool keyed by name."""
        ...

    async def get_client_tools(
        self, names: list[str] | None = None, *, retry: RetryLevel = RetryLevel.NEVER_REACHED
    ) -> list[ClientTool]:
        """The tools named in ``names`` (all when ``None``) as framework-neutral handles; an unknown name raises.

        Every call a handle makes is dispatched at ``retry``.
        """
        ...

    async def run_tool(
        self,
        key: str,
        arguments: dict[str, Any],
        *,
        offload_sync: bool = False,
        continues_chain: Sequence[str] | None = None,
        extras: Mapping[str, Any] | None = None,
        raise_failed_result: bool = False,
        retry: RetryLevel = RetryLevel.NEVER_REACHED,
    ) -> Any:
        """Execute the tool registered under ``key`` with ``arguments`` and return its result.

        ``offload_sync`` runs a synchronous tool body off the event loop in a worker thread.

        ``continues_chain`` is an in-process seam keyword ONLY (no request model, MCP
        argument, or tool argument sets it): when given, the dispatch's call frame SETS
        the ambient call chain to it rather than pushing ``key``, so a continuation
        runner restores a parked run's chain on the one dispatch that resumes it.

        ``extras`` is likewise an in-process seam keyword ONLY (no request model, MCP
        argument, or tool argument sets it): the mapping a door carries into the run it
        starts. It is set on the dispatch's call frame — ambient and read-only for THAT
        frame, so the started tool reads it through :meth:`extras` and every nested frame
        starts empty. A visit checks the keys against the target's declaration before the
        run; ``None`` binds an empty mapping.

        ``raise_failed_result`` raises a failed call's result as
        :class:`~tai42_contract.errors.FailedCallResultError` once the call has settled, for a caller
        no live receiver reads the value of; without it the result is returned as its MCP envelope.

        ``retry`` says after which failures the call is made once more, at once, inside the one
        dispatch; the second call's outcome is final. A dispatch inherits no other's choice.
        """
        ...

    def checked_return(self, name: str, returned: Any, check: Callable[[Any], None]) -> Any:
        """Have an extension's ``check`` read the answer ``returned`` gives, and return what the extension hands on.

        ``returned`` is what the wrapped tool ``name`` returned to the extension. ``check`` is called once with the
        JSON value a run answers for it, a secret in it still a
        :class:`~tai42_contract.secrets.SecretValue`; what ``check`` raises propagates. The return is the value the
        check read, each content block kept as a block and a tool-result object as itself. A failed call's result,
        a park signal and a :class:`~tai42_contract.interactions.RunEnd` are no answer: they are returned as they are
        and ``check`` is not called. A value JSON cannot hold raises, naming ``name`` and the place in it.
        """
        ...

    def extras(self) -> Mapping[str, Any]:
        """The ambient door ``extras`` mapping the current run was started with (empty when none).

        A door carries author-configured ``extras`` into a run; a tool reads the keys it declared
        (``@app.tools.tool(extras_keys=...)``) here. The mapping is read-only and scoped to the
        started target's own frame — every nested dispatch reads an empty mapping, so nothing leaks
        down. No request model, MCP argument, or tool argument can set it.
        """
        ...

    async def declared_extras(self, name: str) -> frozenset[str]:
        """The door ``extras`` keys tool ``name`` is declared to read (empty when it declares none).

        A preset inherits its base tool's declared keys. The visit checks a door's ``extras`` against
        this set before starting the target and refuses an undeclared key.
        """
        ...

    async def pauses(self, key: str) -> bool:
        """Whether a dispatch of ``key`` can return a park signal.

        The tool registered under ``key`` declares ``TOOL_META_PAUSES``, or it is an extension
        branch whose base declares it or whose extension stack holds an extension registered
        with ``pauses=True``, or it is a preset (transformed tool) whose ``parent_tool`` chain
        reaches such a tool. An unknown name answers ``False`` (its own dispatch surfaces the
        not-found). A dispatch of a tool that answers ``False`` and returns a park signal is
        refused with :class:`UndeclaredPauseError`.
        """
        ...

    async def run_kind(self, key: str) -> ToolRunKind:
        """The run kind an outermost dispatch of ``key`` starts.

        The ``TOOL_META_RUN_KIND`` the tool registered under ``key`` declares, else the first declaration
        of its ``parent_tool`` chain (a preset, an extension branch), else ``"tool"``; read as
        :meth:`pauses` reads a pause declaration. An unknown name answers ``"tool"`` (its own dispatch
        surfaces the not-found).
        """
        ...

    def base_of(self, name: str) -> str:
        """The tool ``name`` was produced from, and ``name`` itself when it is no extension branch.

        A branch answers the one tool its extensions were applied to, however many it stacks. A preset is no branch, so
        it answers itself, and a preset's branch answers the preset. An unknown name answers itself.
        """
        ...

    def remove_tool(self, name: str) -> None:
        """Remove the tool registered under ``name``."""
        ...

    def surface_generation(self) -> int:
        """A number that changes whenever the set of tools this process lists changes.

        Monotonic within a process; never compared across processes. A consumer that caches
        anything derived from ``get_tools``/``get_client_tools`` keys the cache on it.
        """
        ...

    # ``combos`` is the tool's list of extension combos (each combo a stack of
    # extension elements — a bare name or a ``{"name", "config"}`` mapping);
    # ``register`` attaches them to the base ``name``.
    def register_tool_info(self, name: str, combos: Sequence[Sequence[ExtensionElement]] | None = None) -> None:
        """Register base tool ``name``'s extension combos, attaching each combo stack to the base."""
        ...

    def unregister_tool_info(self, name: str) -> None:
        """Drop the registered tool-info for ``name``."""
        ...

    def unregister_tool_base(self, tool_name: str) -> list[str]:
        """Unregister base tool ``tool_name`` and return the names removed."""
        ...

    # The declared tool-references extractor a base tool registered under ``name``,
    # or ``None`` when it declared none — the preset reference collector consults it
    # for a body's ``base_tool``.
    def tool_refs_extractor(self, name: str) -> ToolRefsExtractor | None:
        """Return the tool-references extractor base tool ``name`` registered, or ``None`` when it declared none."""
        ...

    def template_refs_extractor(self, name: str) -> TemplateRefsExtractor | None:
        """Return the template-references extractor base tool ``name`` registered, or ``None`` when it declared none."""
        ...

    async def kwargs_template_refs(self, tool: str, kwargs: Mapping[str, Any]) -> list[TemplateRef]:
        """The stored template ids a call of ``tool`` with ``kwargs`` names, one ``TemplateRef`` per id.

        ``site`` is the place inside ``kwargs`` (``system_prompt``, ``subagents[0].system_prompt``), in the
        walk's order; ``[]`` when the blob names none. A tool the registry does not serve names nothing:
        ``[]``, as the platform's delete referees read a stored call of it; the call itself fails where it
        runs. Reads the ids with the same walk the platform's write check and delete referees run. Raises
        ``ValueError`` naming the place, quoting no value, for a blob the tool's input refuses, and
        ``RuntimeError`` for a fault of a declared ``tool_refs`` or ``template_refs`` extractor.
        """
        ...

    def register_rename_referee(self, provider: ToolRenameReferee) -> None:
        """Register a :data:`ToolRenameReferee` consulted before a tool rename.

        A plugin holding tool-name references calls this through the ``tai42_app``
        handle when its module loads. Every registered referee is asked once, with the
        old name and every extension branch tool bound off it together, on a rename and
        on the rename preview; it answers holders keyed by asked name and has no side
        effect. Any holder blocks the rename and the holders are named. Registering
        the same provider object twice raises loudly — a double registration is a
        plugin bug, never a silent duplicate consult. Re-keying what the plugin holds under
        the name belongs in a rename cascade (:meth:`register_rename_cascade`).
        """
        ...

    def register_rename_cascade(self, provider: ToolRenameCascade) -> None:
        """Register a :data:`ToolRenameCascade` run when a preset rename proceeds.

        A plugin holding records keyed by a preset/tool name calls this through the
        ``tai42_app`` handle when its module loads. A cascade is called once for each tool
        the rename moves (the preset, then each extension branch tool bound off it), with
        that tool's old and new name, only after every veto and guard has passed and the
        new name is bound, before the old name is torn down; a cascade raising fails the
        rename and undoes it. A cascade also runs, for the record's own name alone and with no
        holder or referee asked, for a displaced preset's rename and for a record's move to its
        displaced key, a name nothing is bound under. Registering the same provider object
        twice raises loudly — a double registration is a plugin bug, never a silent duplicate
        re-key.
        """
        ...

    def rename_cascades(self) -> list[ToolRenameCascade]:
        """Every registered :data:`ToolRenameCascade`, in registration order."""
        ...

    def register_delete_referee(self, provider: ToolDeleteReferee, kind: str = TOOLS_REFEREE_KIND) -> None:
        """Register a :data:`ToolDeleteReferee` that answers who uses the things of ``kind`` a delete removes.

        ``kind`` is the key of the owned kind whose names the referee answers, or
        :data:`TOOLS_REFEREE_KIND` for tool names. A plugin holding resources keyed on such a
        name calls this through the ``tai42_app`` handle when its module loads, once per kind
        its records name. Every referee of a kind is asked once, with every name of that kind
        the delete removes together — for tools, the preset and every extension branch tool
        bound off it — on a delete and on its preview, and is never asked a name of
        another kind; it answers holders keyed by asked name and has no side effect. Whoever
        asks decides what to do with the answer: for tools any holder VETOES the delete and
        the holders are named. Cleanup after a preset's delete belongs in a delete cascade
        (:meth:`register_delete_cascade`). Registering the same provider object twice for one
        kind raises loudly — a double registration is a plugin bug, never a silent duplicate
        consult.
        """
        ...

    def register_delete_cascade(self, provider: ToolDeleteCascade) -> None:
        """Register a :data:`ToolDeleteCascade` run when a preset delete proceeds.

        A plugin holding resources keyed on a preset/tool name calls this through the
        ``tai42_app`` handle when its module loads. A cascade is called once for each tool
        the delete removes (the preset, then each extension branch tool bound off it), with
        that tool's name, only after every veto and guard has passed and before the record
        is removed; a cascade raising fails the delete. Registering the same provider object
        twice raises loudly — a double registration is a plugin bug, never a silent
        duplicate cleanup.
        """
        ...

    def delete_cascades(self) -> list[ToolDeleteCascade]:
        """Every registered :data:`ToolDeleteCascade`, in registration order."""
        ...

    def register_detach_referee(self, provider: StateTemplateDetachReferee) -> None:
        """Register a :data:`StateTemplateDetachReferee` consulted before a state-template detach.

        A holder of door bindings that name templates (e.g. a plugin's state bindings, or the
        platform's own preset/route/hook/schedule bindings) calls this through the
        ``tai42_app`` handle when its module loads. Every registered referee is asked for the
        ``(state, template)`` on a detach and on the detach preview; it answers holders and
        has no side effect. Any non-empty answer blocks the detach and the holders are named.
        Registering the same provider object twice raises loudly — a double registration is a
        bug, never a silent duplicate consult.
        """
        ...

    def register_tier(self, base_tool: str, tier: RouteAction) -> None:
        """Declare ``base_tool``'s registration tier (a :data:`RouteAction`).

        The authorization character enforced everywhere the tier is consulted.

        A ``fenced`` or ``secret`` tier gates BOTH authoring a preset over the base tool
        (admin-only) AND running the tool: a ``fenced``/``secret`` tool runs only for an
        administrator, at every execution door, and a preset authored over it inherits
        that fence at run time. ``read``/``write`` carry no execution gate. This is the
        programmatic form of ``@app.tools.tool(tier=...)``; both write the one shared
        registry (also read on the authoring side as ``app.presets.registration_tier``).
        One declaration per base tool; a duplicate raises loudly.
        """
        ...

    def tier(self, base_tool: str) -> RouteAction | None:
        """The registration tier ``base_tool`` declared, or ``None`` when it declared none.

        None means no execution fence; authoring keeps the presets' default ``write`` action.
        """
        ...
