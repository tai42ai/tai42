"""The operation metadata record and the process-wide operation registry.

An :class:`OperationMetadata` carries everything the four downstream consumers
need from one declaration: the route adapter (route template + method + request
model + declared errors), the OpenAPI emitter (``destructive`` → ``x-destructive``),
the tool projection (name, destructive → ``destructiveHint``, reload gate), and
the tool-edge authorization (route template + method for the concrete-path
synthesis the scope verifier and fences key on).

The decorator fills the operation-level fields; the adapter registration attaches
the route template and HTTP method to the SAME record, because authz's path
synthesis and the fences' ``{"method", "path"}`` context need both.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic import BaseModel
from tai42_kit.registry import StagedGeneration

if TYPE_CHECKING:
    from tai42_contract.errors import OperationError
    from tai42_contract.tools import ToolRunKind


@dataclass
class OperationMetadata:
    """One operation's declared metadata.

    The single source the route, the CLI, the OpenAPI spec, the MCP tool, and the authorization check all
    derive from.
    """

    name: str
    func: Callable[..., Awaitable[object]]
    summary: str
    # The name the operation's tool face is registered and curated under where it differs from ``name``.
    tool_name: str | None = None
    tags: tuple[str, ...] = ()
    destructive: bool = False
    reload_gated: bool = False
    # Whether the operation changes this worker's own configuration or fleet: its edge holds the
    # worker's exit from before the handler runs (``WriterExitScope.hold_exit``) and refuses it on a
    # worker that decided to leave (``WorkerLeavingError``, 503).
    holds_writer_exit: bool = False
    meta_executor: bool = False
    caller_context: bool = False
    authority_changing: bool = False
    error_classes: tuple[type[OperationError], ...] = ()
    request_model: type[BaseModel] | None = None
    response_model: type[BaseModel] | None = None
    # A model whose fields are published as ``in: query`` parameters for ANY method,
    # additive to ``request_model`` — the channel a WRITE-method door declares the query
    # it reads at the edge (a read door's ``request_model`` already emits as query).
    query_model: type[BaseModel] | None = None

    # Attached by the route-adapter registration (not the decorator): the route
    # template (``/api/tools/{name}``) and the HTTP method the operation serves.
    # Authz synthesizes the concrete path from these + the call's path args.
    route_template: str | None = None
    http_method: str | None = None

    # Filled from the adapter's ``path_params`` so authz knows which call
    # arguments name path segments in ``route_template``.
    path_params: tuple[str, ...] = field(default_factory=tuple)

    # The required-when-``response_model``-is-``None`` justification for an operation that
    # serves no ``{"data": <model>}`` JSON body. Mutually exclusive with ``response_model``.
    no_body_reason: str | None = None

    # Whether ``response_model`` is wrapped in the ``{"data": ...}`` success envelope (the
    # default) or published as the model's schema DIRECTLY at the top level (a RAW
    # non-enveloped body). ``enveloped=False`` requires a ``response_model``.
    enveloped: bool = True

    # The run kind a dispatch of the operation's projected tool starts, carried into its ``meta`` as the
    # ``TOOL_META_RUN_KIND`` declaration at projection; ``None``: a ``tool`` run.
    run_kind: ToolRunKind | None = None

    @property
    def face_name(self) -> str:
        """The name of the operation's tool face: its declared ``tool_name``, else its own name."""
        return self.tool_name or self.name


@dataclass
class _OperationGeneration:
    """One generation's operations, by name and by the name of their tool face."""

    by_name: dict[str, OperationMetadata] = field(default_factory=dict[str, OperationMetadata])
    by_face: dict[str, OperationMetadata] = field(default_factory=dict[str, OperationMetadata])

    def __copy__(self) -> _OperationGeneration:
        return _OperationGeneration(dict(self.by_name), dict(self.by_face))

    def clear(self) -> None:
        self.by_name.clear()
        self.by_face.clear()


class OperationRegistry:
    """In-memory map of every registered operation, keyed by operation name and by tool face name.

    Registering the SAME name, or the same face name, twice raises loudly — mirroring the tool
    binding's duplicate-name guard — so two operations cannot silently claim one name or one face.

    The registry also states whether it is SETTLED, i.e. whether its silence about a
    name is an answer. A boot/reload tears it down and replays it while the serving
    loop keeps dispatching, so a reader that must distinguish "not an operation" from
    "not replayed yet" consults :attr:`settled` rather than guessing from the contents.
    """

    def __init__(self) -> None:
        """Initialize the empty committed and staged operation generations."""
        # The COMMITTED generation is what the request path (authz/dispatch) resolves
        # against; an epoch build stages into a fresh generation promoted in ONE reference
        # assignment only on a successful build. A failed build drops it and never touches
        # the committed surface, so the request path never observes a torn rebuild.
        self._generation: StagedGeneration[_OperationGeneration] = StagedGeneration(_OperationGeneration)
        self._rebuild_depth = 0

    def register(self, metadata: OperationMetadata) -> None:
        """Register ``metadata``, raising when its name or its face name is already registered."""
        target = self._generation.write_target()
        existing = target.by_name.get(metadata.name)
        if existing is not None and existing is not metadata:
            raise ValueError(
                f"Operation {metadata.name!r} is already registered; "
                "an operation name must be unique across the registry."
            )
        facing = target.by_face.get(metadata.face_name)
        if facing is not None and facing is not metadata:
            raise ValueError(
                f"{metadata.face_name!r} is already the tool face of operation {facing.name!r}; "
                "a tool face name must be unique across the registry."
            )
        target.by_name[metadata.name] = metadata
        target.by_face[metadata.face_name] = metadata

    def get(self, name: str) -> OperationMetadata:
        """Return the committed operation registered under ``name``, raising ``KeyError`` when absent."""
        try:
            return self._generation.committed().by_name[name]
        except KeyError:
            raise KeyError(f"Operation {name!r} is not registered.") from None

    def has(self, name: str) -> bool:
        """Whether an operation is registered under ``name`` in the committed generation."""
        return name in self._generation.committed().by_name

    def face(self, name: str) -> OperationMetadata | None:
        """The committed operation whose tool face is named ``name``, else ``None``."""
        return self._generation.committed().by_face.get(name)

    def all(self) -> list[OperationMetadata]:
        """Every COMMITTED operation, ordered by name — the request-path surface."""
        committed = self._generation.committed().by_name
        return [committed[name] for name in sorted(committed)]

    def names(self) -> frozenset[str]:
        """The names of every committed operation."""
        return frozenset(self._generation.committed().by_name)

    def all_staged(self) -> list[OperationMetadata]:
        """Every operation in the STAGED generation if a build is staging, else the committed one.

        The build's own view (the projection reads this so it projects the generation being assembled, not
        the live one).
        """
        target = self._generation.write_target().by_name
        return [target[name] for name in sorted(target)]

    def face_names_staged(self) -> frozenset[str]:
        """The tool face names in the STAGED generation if a build is staging, else committed.

        The build's own view (the projection's include validation).
        """
        return frozenset(self._generation.write_target().by_face)

    def clear(self) -> None:
        """Drop every registration from the write target.

        The write target is the staged generation while a build is staging, else the committed surface.
        Kept for tests; the epoch build opens an empty staged generation via :meth:`begin_staging` rather
        than clearing.
        """
        self._generation.write_target().clear()

    def begin_staging(self) -> None:
        """Open a fresh staged generation the epoch build populates.

        Leaves the committed surface serving the live generation untouched.
        """
        self._generation.begin()

    def commit_staging(self) -> None:
        """Promote the staged generation to committed in one reference assignment (atomic under the GIL).

        A no-op if no build staged.
        """
        self._generation.commit()

    def abort_staging(self) -> None:
        """Drop the staged generation on a failed build — the committed surface never saw its registrations.

        A no-op if no build staged.
        """
        self._generation.abort()

    def registrations_kept(self) -> AbstractContextManager[None]:
        """Run the block; on exit the committed operations are again those registered on entry."""
        return self._generation.committed_kept()

    @contextmanager
    def rebuilding(self) -> Iterator[None]:
        """Mark the surface UNSETTLED for the duration of a teardown + replay.

        The boot/reload body wraps the whole rebuild in this — the ``clear()``, the
        snapshot replay, and the router re-attachment that puts each record's route
        template back — because a record is only usable once all three have run. It
        nests (a reload reached from inside another rebuild keeps the mark held until
        the outermost one finishes) and releases in a ``finally``, so a rebuild that
        raises cannot leave the surface permanently marked torn.
        """
        self._rebuild_depth += 1
        try:
            yield
        finally:
            self._rebuild_depth -= 1

    @property
    def settled(self) -> bool:
        """Whether this registry's contents are an ANSWER: no rebuild is in flight AND it is non-empty.

        Emptiness alone is decisive: a started app always holds this package's leaf
        operations, so an empty registry is only ever the cleared half of a rebuild (or
        an app that never started). Both halves must hold — a rebuild that has already
        replayed some records is populated but not yet an answer about the rest.
        """
        return self._rebuild_depth == 0 and bool(self._generation.committed().by_name)


# The one process-wide operation registry. The ``@operation`` decorator records
# into it; the adapter, the emitter, the projection, and authz read it.
operation_registry = OperationRegistry()
