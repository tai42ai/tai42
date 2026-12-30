"""Expands a base tool into its extension-combo branches and registers each resulting tool onto the FastMCP server."""

import inspect
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from functools import cached_property, partial
from typing import Any

from fastmcp.decorators import get_fastmcp_meta
from fastmcp.tools.base import Tool
from fastmcp.tools.function_tool import FunctionTool
from fastmcp.tools.tool_transform import TransformedTool
from mcp.types import ToolAnnotations
from tai42_contract.manifest import ExtensionElement
from tai42_contract.tools import TOOL_META_PAUSES, ToolRefsExtractor, ToolRunKind, declared_run_kind
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.connectors.providers.registry import get_connector_staged
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.extensions.registry import ExtensionRegistry, extension_config, extension_name
from tai42_skeleton.manifest import nearest_parent_package
from tai42_skeleton.tools.binding.branch_tool_refs import layer_tool_refs
from tai42_skeleton.tools.binding.call_connection import declare_connection_argument
from tai42_skeleton.tools.binding.errors import ExtensionComboRefusedError
from tai42_skeleton.tools.binding.extension_schema import _enforce_extension_schema
from tai42_skeleton.tools.binding.handed_callable import handed_callable
from tai42_skeleton.tools.binding.preset_tool import PresetTool
from tai42_skeleton.tools.binding.schema import (
    _declares_own_output_schema,
    _declaring_function,
    _derive_output_schema,
    presented_function,
)
from tai42_skeleton.tools.binding.secret_tool import _SecretRevealingTool
from tai42_skeleton.tools.binding.state import _ToolBindingBase
from tai42_skeleton.tools.binding.surface import PLATFORM_HOLDER, add_surface_tool
from tai42_skeleton.tools.binding.transformed_run import transformed_tool_runner


@dataclass(frozen=True)
class _Branch:
    """One branch tool an expansion binds: its callable (or prebuilt tool), description and stack facts.

    ``preserves_output`` — every extension in its stack preserves the base's output shape;
    ``stack_pauses`` — an extension in its stack is registered ``pauses=True``;
    ``relocates_execution`` — an extension in its stack relocates the body's execution;
    ``tool_refs`` — what reads the tool names a kwargs blob handed to the branch composes.
    """

    func: Callable[..., Any] | Tool
    description: str | None
    preserves_output: bool
    stack_pauses: bool
    relocates_execution: bool
    tool_refs: ToolRefsExtractor | None


def _composed(tool: str, combo: Sequence[ExtensionElement]) -> Iterator[tuple[str, Sequence[ExtensionElement]]]:
    """Each branch ``combo`` binds on ``tool``: its name, and the extensions that make it, innermost first."""
    name = tool
    for depth, element in enumerate(combo, start=1):
        name = f"{name}_{extension_name(element)}"
        yield name, combo[:depth]


def branch_names(tool: str, combos: Iterable[Sequence[ExtensionElement]]) -> frozenset[str]:
    """The name of every branch ``combos`` bind on ``tool``, bound or not."""
    return frozenset(name for combo in combos for name, _ in _composed(tool, combo))


def layers_beneath(tool: str, combos: Iterable[Sequence[ExtensionElement]], branch: str) -> list[str]:
    """The branches of ``tool`` that ``combos`` stack beneath its branch ``branch``, innermost first."""
    for combo in combos:
        stack = [name for name, _ in _composed(tool, combo)]
        if branch in stack:
            return stack[: stack.index(branch)]
    return []


def added_branch_names(
    tool: str, combos: Iterable[Sequence[ExtensionElement]], replaced: Iterable[Sequence[ExtensionElement]]
) -> frozenset[str]:
    """The names of the branches ``combos`` bind on ``tool`` that ``replaced`` does not."""
    return branch_names(tool, combos) - branch_names(tool, replaced)


def renamed_branches(tool: str, new_tool: str, combos: Iterable[Sequence[ExtensionElement]]) -> list[tuple[str, str]]:
    """Each branch ``combos`` bind on ``tool`` with its name under ``new_tool``, once each, in the order composed."""
    pairs: dict[str, str] = {}
    for combo in combos:
        for (old, _), (new, _) in zip(_composed(tool, combo), _composed(new_tool, combo), strict=True):
            pairs.setdefault(old, new)
    return list(pairs.items())


def refuse_ambiguous_branches(tool: str, combos: Iterable[Sequence[ExtensionElement]]) -> None:
    """Refuse ``combos`` of ``tool`` two of which make different branches of one name.

    A layer two combos share, the same extensions with the same settings, is one branch. Raises
    :class:`TaiValidationError` naming the tool and the branch, never a setting, which may hold a secret.
    """
    made: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for combo in combos:
        for name, elements in _composed(tool, combo):
            stack = [(extension_name(element), extension_config(element)) for element in elements]
            if made.setdefault(name, stack) != stack:
                raise TaiValidationError(
                    f"tool '{tool}': two extension combos make its branch '{name}' "
                    "with different extensions or settings"
                )


def _refuse_permission_check(name: str, func: Any, auth: Any = None) -> None:
    """Refuse a tool ``name`` that carries the server library's own permission check.

    ``auth`` is the check given as an option of the bind; ``func`` may carry one as a ready-made
    tool or as a function the library's own decorator marked. Only a direct MCP call would ask it.
    """
    carried = func.auth if isinstance(func, Tool) else getattr(get_fastmcp_meta(func), "auth", None)
    if auth is not None or carried is not None:
        raise TypeError(f"tool {name!r} carries an 'auth' option: a tool takes none, for no run of a tool asks one")


def _identity(value: Callable[..., Any]) -> Callable[..., Any]:
    return value


def _declares_pauses(meta: dict[str, Any] | None) -> bool:
    return (meta or {}).get(TOOL_META_PAUSES) is True


@dataclass(frozen=True)
class _BranchBase:
    """The resolved base a branch expansion builds from.

    The original registered object/callable, its name, description, output schema and tool-references
    extractor, and the typed callable extensions wrap with its inherited docstring. The callable is
    resolved on first read, so a base with no combo builds none.
    """

    func: Callable[..., Any] | Tool
    is_obj: bool
    resolve_branch_base: Callable[[], Callable[..., Any]]
    orig_name: str
    orig_desc: str | None
    base_output_schema: dict[str, Any] | None
    base_annotations: ToolAnnotations | None
    base_meta: dict[str, Any] | None
    tool_refs: ToolRefsExtractor | None

    @cached_property
    def branch_base(self) -> Callable[..., Any]:
        """The typed callable an extension wraps."""
        return self.resolve_branch_base()

    @cached_property
    def base_doc(self) -> str | None:
        """The docstring an extension inherits from the layer it wraps: the branch base callable's.

        Not a ``Tool`` object's ``__doc__`` (the fastmcp class docstring). A wrapper that leaves
        the docstring at this value has not authored its own, so the running description survives.
        """
        return self.branch_base.__doc__


def combo_layers(
    extension_registry: ExtensionRegistry, prepared: _BranchBase, extensions: Sequence[ExtensionElement]
) -> Iterator[tuple[str, _Branch]]:
    """Apply one combo's extension chain left-to-right, yielding the ``(name, branch)`` of EACH layer.

    Per extension: resolve name/config/factory, check the settings against the declared
    schema, enforce the locality-vs-relocation ordering, apply the factory, enforce the
    schema rule, track whether the stack still preserves the output shape, compose what reads the
    layer's tool names, and carry the running description forward. A branch's name is composed here,
    whatever its factory names the callable it returns. The bind and the dry-run check both walk it,
    so they refuse the same combos with the same words.
    """
    if not extensions:
        return
    curr_func, curr_name, curr_desc = prepared.branch_base, prepared.orig_name, prepared.orig_desc
    stack_preserves_output = True
    stack_pauses = False
    curr_refs = prepared.tool_refs
    # The relocating extension already applied in this stack, if any:
    # extensions apply left-to-right, so a later element wraps (sits
    # OUTSIDE) everything applied before it, and a relocating layer
    # ships exactly the callable it received to the worker.
    relocating_name: str | None = None
    for (branch_name, _), extension in zip(_composed(prepared.orig_name, extensions), extensions, strict=True):
        # A combo element is an extension name or a ``{"name",
        # "config"}`` mapping binding author config. The registry keys
        # on the name; the config is threaded to the factory so an
        # extension closes over author-bound values (e.g.
        # ``ask_external``'s verifier) never exposed as a tool param.
        ext_name = extension_name(extension)
        ext_config = extension_config(extension)
        extension_func = extension_registry.get_extension(extension)
        # The settings are checked against the extension's declared schema before
        # the factory sees them; an extension without a schema accepts none.
        extension_registry.validate_config(extension)
        kind = extension_registry.get_kind(extension)
        # A locality-requiring extension's wrapper only works in the
        # process running the tool body. Applied AFTER a relocating
        # extension it would wrap the worker-submitting stub in this
        # process — the wrapper stays behind and silently never
        # applies — so the combo is rejected loudly at bind time.
        if relocating_name is not None and extension_registry.requires_body_locality(extension):
            raise TaiValidationError(
                f"tool '{prepared.orig_name}': extension '{ext_name}' requires body locality but is "
                f"stacked outside the execution-relocating extension '{relocating_name}'; "
                f"a locality-requiring extension must bind INSIDE the relocating one — "
                f"place '{ext_name}' before '{relocating_name}' in the combo so its wrapper "
                f"travels with the tool body to the worker"
            )
        if kind.relocates_execution:
            relocating_name = ext_name
        # Capture the layer's INPUT function: wrapper schema
        # enforcement compares against what this extension received,
        # not the original tool, so a transformer->wrapper stack is
        # judged against the transformer's composed schema.
        prev_func = curr_func
        handed = handed_callable(prev_func)
        # A factory is handed text: a tool with no description has none to give.
        described = curr_desc or ""
        # Author config is threaded (by keyword) only to a factory that
        # declares a settings schema (registration ties the schema to the
        # ``config`` parameter); a config-agnostic factory keeps its
        # three-argument signature.
        if extension_registry.config_schema(extension) is not None:
            curr_func = extension_func(handed, curr_name, described, config=ext_config)
        else:
            curr_func = extension_func(handed, curr_name, described)

        _refuse_permission_check(branch_name, curr_func)
        if not callable(curr_func):
            raise TypeError(f"extension '{ext_name}' returned a {type(curr_func).__name__}, not a callable")

        # The extension may have written to the callable it was handed: the check reads one it never held.
        received = handed_callable(prev_func)
        _enforce_extension_schema(ext_name, kind, extension_func, received, curr_func, prepared.orig_name)

        stack_preserves_output = stack_preserves_output and kind.preserves_output_shape
        stack_pauses = stack_pauses or extension_registry.pauses(extension)
        curr_refs = layer_tool_refs(kind, extension_func, extension_registry.tool_refs(extension), curr_name, curr_refs)
        curr_name = branch_name
        # Carry the running description forward so each stacked
        # extension composes on the previous one's output, not the
        # original. Adopt the extension's docstring only when it set a
        # NEW non-None one; a wrapper that left the docstring unchanged
        # — or has none at all (``__doc__`` is ``None``, e.g. no
        # ``functools.wraps``), or repeats what it was handed — keeps the
        # running description rather than dropping it.
        if curr_func.__doc__ not in (None, prepared.base_doc, described):
            curr_desc = curr_func.__doc__
        yield (
            curr_name,
            _Branch(curr_func, curr_desc, stack_preserves_output, stack_pauses, relocating_name is not None, curr_refs),
        )


def _layer_refusal(element: ExtensionElement, tool: str, exc: BaseException) -> str:
    """The dry-run refusal naming the extension whose settings or layer refused."""
    return f"extension '{extension_name(element)}' on tool '{tool}' cannot bind: {error_text(exc)}"


class _BranchBindingMixin(_ToolBindingBase):
    """Builds the extension-combo branch set for a base tool and binds each resulting tool onto the live server."""

    def bind_tool_func(self, *args, owner: str | None = None, tool_refs: ToolRefsExtractor | None = None, **kwargs):
        def bind(func):
            # ``func`` is either a callable (the ordinary decorator path) or a
            # prebuilt ``Tool`` object (a preset's baked transform). A Tool object
            # is registered DIRECTLY for its bare name (preserving its typed
            # schema), and its BRANCHES wrap a reconstructed typed callable — a
            # transformed tool exposes no plain callable of its own.
            prepared = self._prepared_branch(func, kwargs, tool_refs)
            extend_tools = self._expanded_tools(prepared)
            self._register_expanded(prepared, extend_tools, args, kwargs, owner)
            return func

        return bind

    def _prepared_branch(
        self, func: Callable[..., Any] | Tool, kwargs: dict[str, Any], tool_refs: ToolRefsExtractor | None = None
    ) -> _BranchBase:
        """Resolve the branch base for ``func``.

        Yields the typed callable extensions wrap, the inherited docstring, name, description, and derived output
        schema. ``tool_refs`` is the extractor the base declares; a prebuilt tool's is the one its names are read by.

        Pops ``name``/``description`` off ``kwargs`` so each reaches ``bind_tool`` exactly
        once (as the carried value), never a second time through ``**kwargs``.
        """
        is_obj = isinstance(func, Tool)
        orig_name = kwargs.pop("name", None) or (func.name if is_obj else func.__name__)
        _refuse_permission_check(orig_name, func, kwargs.get("auth"))
        orig_desc = kwargs.pop("description", None) or (
            func.description if is_obj else inspect.getdoc(func) or inspect.getdoc(_declaring_function(func))
        )

        # The base tool's declared OUTPUT schema, which a shape-preserving branch that declares
        # none of its own inherits. A preset advertises its own; any other base's is
        # derived from its callable (the base is bound AFTER its branches, so it is not yet a
        # registered Tool to read from).
        resolve_branch_base: Callable[[], Callable[..., Any]]
        if isinstance(func, PresetTool):
            resolve_branch_base = partial(self._branch_base_callable, func)
            base_output_schema = func.output_schema
        else:
            branch_base = self._branch_base_callable(func) if is_obj else func
            resolve_branch_base = partial(_identity, branch_base)
            base_output_schema = _derive_output_schema(branch_base)
        # A prebuilt Tool object's behaviour hints and meta, which its branches serve: a branch wraps
        # the same body, and both describe that body. A callable base's already ride in the
        # caller's kwargs, which every branch copies.
        base_annotations = func.annotations if is_obj else None
        base_meta = func.meta if is_obj else None
        return _BranchBase(
            func=func,
            is_obj=is_obj,
            resolve_branch_base=resolve_branch_base,
            orig_name=orig_name,
            orig_desc=orig_desc,
            base_output_schema=base_output_schema,
            base_annotations=base_annotations,
            base_meta=base_meta,
            tool_refs=self._prebuilt_tool_refs(func) if tool_refs is None and is_obj else tool_refs,
        )

    def _expanded_tools(self, prepared: _BranchBase) -> dict[str, _Branch]:
        """The full branch set for ``prepared``'s base, keyed by branch name.

        Each combo is expanded one layer at a time (:meth:`_apply_combo`), and EVERY
        intermediate layer is registered as its own branch tool, a layer two combos share once;
        two combos that make one name from different layers are refused. The bare base comes last.
        """
        combos = list(self._tool_registry.tool_extensions_iterator(prepared.orig_name))
        refuse_ambiguous_branches(prepared.orig_name, combos)
        # A branch preserves the base's output shape only when EVERY extension
        # in its stack does (one TRANSFORMER anywhere reshapes the result).
        extend_tools: dict[str, _Branch] = {}
        for extensions in combos:
            self._extension_registry.validate(extensions)
            extend_tools.update(self._apply_combo(prepared, extensions))

        # The base tool takes its pinned output schema or derives its own on
        # registration, so it never needs propagation (preserves=False).
        extend_tools[prepared.orig_name] = _Branch(prepared.func, prepared.orig_desc, False, False, False, None)
        return extend_tools

    def _apply_combo(self, prepared: _BranchBase, extensions: Any) -> list[tuple[str, _Branch]]:
        """Apply one combo's extension chain left-to-right; the ``(name, branch)`` produced at EACH layer."""
        return list(combo_layers(self._extension_registry, prepared, extensions))

    def check_combo(self, tool: str, combo: Sequence[ExtensionElement], *, base: Tool | None) -> None:
        """Dry-run bind ``combo`` on ``tool`` against the live registry; nothing is mounted or stored.

        ``base`` is the tool the combo binds over; ``None`` is a tool the live server does not
        serve. Checks every registered element's settings against its declared schema first. When
        every element is registered, it then checks the combo's names and cardinality and, over a
        ``base``, walks the bind's own layers, so each factory runs once and its branch is
        discarded. A combo naming an unregistered extension, or a ``None`` base, leaves the rest to
        the bind after the reload. Raises :class:`ExtensionComboRefusedError` carrying the refusal
        as text, with nothing chained.
        """
        refusal = self._combo_refusal(tool, combo, base)
        if refusal is not None:
            raise ExtensionComboRefusedError(refusal)

    def _combo_refusal(self, tool: str, combo: Sequence[ExtensionElement], base: Tool | None) -> str | None:
        """The refusal text of :meth:`check_combo`, or ``None`` when the combo passes."""
        registry = self._app._live_serving_core._extension_registry
        registered = {entry["name"] for entry in registry.available_extensions()}
        for element in combo:
            if extension_name(element) not in registered:
                continue
            try:
                registry.validate_config(element)
            except Exception as exc:
                return _layer_refusal(element, tool, exc)
        if any(extension_name(element) not in registered for element in combo):
            return None
        try:
            registry.validate(combo)
            if base is None:
                return None
            prepared = self._prepared_branch(base, {})
        except Exception as exc:
            return f"extensions on tool '{tool}' cannot bind: {error_text(exc)}"
        finished = 0
        try:
            for _ in combo_layers(registry, prepared, combo):
                finished += 1
        except Exception as exc:
            return _layer_refusal(combo[finished], tool, exc)
        return None

    def _register_expanded(
        self,
        prepared: _BranchBase,
        extend_tools: dict[str, _Branch],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        owner: str | None,
    ) -> None:
        """Bind every branch (and the bare base) onto the server with shape-aware output-schema propagation.

        A branch of a prebuilt Tool object also serves that object's behaviour hints and meta. Everything
        recorded under a name is recorded once the name is bound, so a refused bind leaves what
        another tool holds under it. Tracks each name under ``owner`` when given, and records every
        bound name that can pause:
        the base declares ``TOOL_META_PAUSES`` (a decorated tool through its ``meta``, a prebuilt
        tool through its own or its parent chain's), or the branch's stack holds a ``pauses=True``
        extension; and records the run kind an outermost dispatch of every bound name starts — the
        base's declared ``TOOL_META_RUN_KIND`` (any other value refused before anything binds), or
        ``tool`` for a branch whose stack relocates execution, whose body's kind is read where it runs; and
        records what reads the tool names a branch's kwargs blob composes. An extension can pause or
        relocate execution whatever the base's ``meta`` declares, so the registries, not a branch's own
        meta, answer for the pause and the run kind.
        """
        if isinstance(prepared.func, Tool):
            base_pauses = self._prebuilt_pauses(prepared.func)
            base_run_kind = self._prebuilt_run_kind(prepared.func)
        else:
            base_pauses = _declares_pauses(kwargs.get("meta"))
            base_run_kind = declared_run_kind(prepared.orig_name, kwargs.get("meta"))
        holder = self._holder_of_bind(prepared, owner)
        for curr_name, branch in extend_tools.items():
            bind_kwargs = self._branch_options(prepared, curr_name, branch, kwargs)
            self.bind_tool(
                branch.func,
                curr_name,
                prepared.orig_name,
                *args,
                description=branch.description,
                holder=holder,
                **bind_kwargs,
            )
            if base_pauses or branch.stack_pauses:
                self._tool_pause_registry.register(curr_name)
            if branch.relocates_execution:
                self._tool_run_kind_registry.register(curr_name, "tool")
            elif base_run_kind is not None:
                self._tool_run_kind_registry.register(curr_name, base_run_kind)
            if branch.tool_refs is not None:
                self._tool_refs_registry.register(curr_name, branch.tool_refs)
            if owner is not None:
                self._mcp_bound_tools.setdefault(owner, set()).add(curr_name)

    @staticmethod
    def _branch_options(prepared: _BranchBase, name: str, branch: _Branch, options: dict[str, Any]) -> dict[str, Any]:
        """The bind's ``options`` as the tool ``name``, the base or one of its branches, takes them."""
        taken = dict(options)
        if name == prepared.orig_name or isinstance(branch.func, Tool):
            return taken
        # Shape-aware output-schema propagation: carry the base's output schema, the one the
        # caller pinned else the derived one, onto a branch ONLY when the branch preserves the
        # output shape (WRAPPER/BACKEND stack) AND declares none of its own. Any other branch (a
        # shape-changing TRANSFORMER's among them) declares its own output schema or none, never
        # the base's.
        if not branch.preserves_output or _declares_own_output_schema(branch.func, prepared.base_output_schema):
            taken.pop("output_schema", None)
        elif prepared.base_output_schema is not None:
            taken.setdefault("output_schema", prepared.base_output_schema)
        # A branch of a prebuilt Tool object serves that object's behaviour hints and meta unless
        # the caller pinned its own for every branch.
        if prepared.base_annotations is not None:
            taken.setdefault("annotations", prepared.base_annotations)
        if prepared.base_meta is not None:
            taken.setdefault("meta", prepared.base_meta)
        return taken

    def _holder_of_bind(self, prepared: _BranchBase, owner: str | None) -> str:
        """Who holds the names a bind of ``prepared`` takes.

        The preset it is, else the connector whose mounted server ``owner`` is, the manifest's ``mcp``
        entry ``owner`` or the ``tools`` entry of its module, else the platform.
        """
        if isinstance(prepared.func, PresetTool):
            return f"preset {prepared.orig_name}"
        if owner is not None:
            server = self._app._mounted_servers.get(owner)
            if server is not None:
                return f"connector {get_connector_staged(server.ref.connector_id).name}"
            return f"the manifest entry {owner}"
        manifest = self._manifest
        module = getattr(prepared.func, "__module__", None)
        if manifest is not None and isinstance(module, str):
            row = nearest_parent_package(module, manifest.tools_map)
            if row is not None:
                return f"the manifest entry {manifest.tools_map[row].title}"
        return PLATFORM_HOLDER

    def _prebuilt_pauses(self, tool_obj: Tool) -> bool:
        """Whether a prebuilt tool can pause: it or a tool in its ``parent_tool`` chain declares or is recorded."""
        current: Tool | None = tool_obj
        while current is not None:
            if _declares_pauses(current.meta) or current.name in self._tool_pause_registry:
                return True
            current = current.parent_tool if isinstance(current, TransformedTool) else None
        return False

    def _prebuilt_run_kind(self, tool_obj: Tool) -> ToolRunKind | None:
        """The run kind a prebuilt tool starts: the first record along its ``parent_tool`` chain, else its root's.

        A transformed tool's ``meta`` is its parent's copy, so only the record speaks for it: a branch
        that relocates execution is recorded ``tool`` while it carries its base's ``meta``.
        """
        current: Tool = tool_obj
        while True:
            recorded = self._tool_run_kind_registry.get(current.name)
            if recorded is not None:
                return recorded
            if not isinstance(current, TransformedTool):
                return declared_run_kind(current.name, current.meta)
            current = current.parent_tool

    def _prebuilt_tool_refs(self, tool_obj: Tool) -> ToolRefsExtractor | None:
        """What reads the tool names a kwargs blob handed to a prebuilt tool composes.

        A preset hands the blob to its base, so it is the extractor of the tool under its presets; one with an
        authored input hands it on in another shape, so nothing reads it.
        """
        current = tool_obj
        while isinstance(current, PresetTool):
            if current.authored_input:
                return None
            current = current.parent_tool
        return self._tool_refs_registry.get(current.name)

    def bind_tool(
        self,
        func,
        curr_name,
        orig_name,
        *args,
        description: str | None = None,
        holder: str = PLATFORM_HOLDER,
        **kwargs,
    ):
        bound = add_surface_tool(self._fast_mcp, self._built_tool(func, curr_name, description, kwargs), holder=holder)
        # The registry's record is what a teardown removes, so it holds bound names alone.
        self._tool_registry.register_extend_tool(orig_name, curr_name)
        return bound

    def _built_tool(self, func: Any, curr_name: str, description: str | None, kwargs: dict[str, Any]) -> Tool:
        """The tool ``func`` binds as under ``curr_name``."""
        if isinstance(func, Tool):
            # A prebuilt Tool object is registered DIRECTLY so its typed schema
            # (hidden baked args, remaining real arg types/descriptions) survives
            # unchanged; wrapping it in a function would flatten that to one opaque
            # blob. Its own name/description/tags ride on the object. A prebuilt
            # ``FunctionTool`` is built as the secret-revealing surface subclass by its
            # constructor; a ``TransformedTool`` delegates to its parent's conversion.
            return func
        if not callable(func):
            raise TypeError(
                f"cannot bind {type(func).__name__} as tool {curr_name!r}: expected a callable or a FastMCP Tool object"
            )

        # Build the tool as the secret-revealing subclass and register it — the
        # single MCP-facing seam every ``tools/call`` result flows through. FastMCP's
        # ``.tool()`` is ``from_function`` + ``add_tool``; building the subclass here
        # reproduces that while making the MCP edge reveal wrapped secrets.
        tool_obj = _SecretRevealingTool.from_function(
            presented_function(func),
            name=curr_name,
            description=description if description is not None else inspect.getdoc(func),
            **kwargs,
        )
        manifest = self._manifest
        if manifest is not None:
            # With no manifest started, no ``tools`` row names a connector.
            declare_connection_argument(manifest, tool_obj)
        return tool_obj

    def _branch_base_callable(self, tool_obj: Tool) -> Callable[..., Any]:
        """The callable an extension branch wraps when the bound base is a prebuilt Tool object.

        A ``FunctionTool`` exposes its real ``fn`` directly. A ``PresetTool`` has no plain
        callable (its ``fn`` takes one opaque ``**kwargs`` and returns a ``ToolResult``), so a
        branch wraps its typed runner (:func:`transformed_tool_runner`): it presents the
        preset's arguments, runs the preset itself and returns the preset's return, so a branch wraps
        it as it wraps a base's function. Anything else has no branchable body and raises loudly.
        """
        if isinstance(tool_obj, FunctionTool):
            return tool_obj.fn
        if isinstance(tool_obj, PresetTool):
            return transformed_tool_runner(tool_obj, lambda: self._fast_mcp)
        raise TypeError(
            f"cannot branch-bind {type(tool_obj).__name__} {tool_obj.name!r}: expected a FunctionTool or PresetTool"
        )
