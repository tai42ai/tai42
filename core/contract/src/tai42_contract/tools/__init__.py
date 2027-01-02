"""Tools contract: what a tool is, the references it declares, and the context its run is dispatched in.

An in-process tool is the framework-neutral :class:`ClientTool` handle. Registration and lookup
are the ``app.tools`` namespace of the assembled facade (:class:`tai42_contract.app.AppTools`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.errors import ErrorKind
from tai42_contract.tools.call_frame import (
    DeliveryAddress,
    NestedDoorFrameError,
    RunDelivery,
    current_call_chain,
    current_extras,
    get_park_completion,
    get_run_delivery,
    get_run_delivery_id,
    reset_park_completion,
    run_delivery,
    set_park_completion,
    tool_call_frame,
)
from tai42_contract.tools.dispatch_usage import (
    collect_dispatch_usage,
    collect_nested_dispatch_usage,
    report_dispatch_usage,
)
from tai42_contract.tools.invocation import (
    ToolInvocation,
    current_tool_invocation,
    reset_current_tool_invocation,
    set_current_tool_invocation,
)
from tai42_contract.tools.meta import (
    DECLARABLE_RUN_KINDS,
    TOOL_EXTRA_IDEMPOTENCY_KEY,
    TOOL_META_BADGES,
    TOOL_META_HIDDEN,
    TOOL_META_PAUSES,
    TOOL_META_RUN_KIND,
    TOOL_META_TURN_TIMEOUT_SECONDS,
    ToolRunKind,
    UndeclarableRunKindError,
    UndeclaredPauseError,
    declared_run_kind,
)
from tai42_contract.tools.name_limit import TOOL_NAME_MAX_LEN
from tai42_contract.tools.person_wait import (
    PersonWait,
    carried_person_wait,
    current_person_wait,
    note_person_waited,
    person_wait_scope,
)


class ReferenceHolder(BaseModel):
    """One live holder of a name: what it is, which one, where inside it, and a one-line description.

    ``kind`` is the holder's kind (``"hook"``, ``"preset version"``; a plugin declares its own),
    ``tag`` the feature tag the holder's own doors are registered under (the tag a role's grant
    map names), ``name`` the holder's own name, ``locator`` the fields that place the reference
    inside the holder (a version, an element id), ``summary`` the line a person reads, and
    ``owned_kind`` the key of the owned kind whose record ``name`` is (``None``: no owned record).
    A caller whose role may not read ``tag``, or who may not read the record a holder is, reads
    those holders of one kind as a single count holder: ``kind`` and ``tag`` as above, ``name``
    the tag, ``locator`` only ``count``, a ``summary`` that names no holder, and no ``owned_kind``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str = Field(min_length=1)
    tag: str = Field(min_length=1)
    name: str = Field(min_length=1)
    locator: dict[str, str | int] = Field(default_factory=dict)
    summary: str = Field(min_length=1)
    owned_kind: str | None = Field(default=None, min_length=1)


class ComposedToolRef(BaseModel):
    """One tool name a kwargs blob composes, and where the base tool's own config names it.

    ``site`` is the base tool's own words for where the name sits (``None`` when the place has no
    inner position); ``tool_kwargs`` is the kwargs that place passes to the composed tool, as
    stored (``None`` when the config passes none).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    site: str | None = Field(default=None, min_length=1)
    tool_kwargs: dict[str, Any] | None = None


@dataclass(frozen=True)
class ToolKwargsOf:
    """Declares a mapping field the kwargs of a call of the tool its sibling ``tool_field`` names.

    The mark is read on a model's field and on a tool's input parameter, each beside the string field
    ``tool_field`` names in the same record. It goes on the whole type of that field or parameter, as
    ``Annotated[dict[str, Any] | None, ToolKwargsOf("tool")]``; inside a union or on a list item the
    platform refuses it as a declaration it cannot read. The platform reads the stored names the kwargs
    hold over that tool, with the one walk it reads a composed tool's ``tool_kwargs`` with.
    """

    tool_field: str


#: A base tool's declared tool-references extractor. It is called with a kwargs blob the base
#: tool receives — a preset body's ``fixed_kwargs``, a hook's or schedule's ``tool_kwargs``, an
#: inline preset's ``fixed_kwargs``, the ``tool_kwargs`` a composed site passes — as given, before
#: any validation of its own. It returns one :class:`ComposedToolRef` per place the blob names a
#: tool, and none when the blob names no tool (its config key absent or ``None``, or a form the
#: base resolves only at run). ``site`` is printed verbatim after the quoted name in a refusal
#: (``at <site>``), so it is a short phrase in the base tool's own vocabulary; the platform never
#: parses it. ``tool_kwargs`` is walked by the platform with the same function; the extractor
#: never interprets it. A blob off the shape the base accepts is answered by raising
#: ``ValueError`` whose text names the place and the fault and quotes no value from the blob;
#: any other exception, or an entry that is not a ``ComposedToolRef``, is a plugin bug answered
#: as a server fault naming the base tool.
ToolRefsExtractor = Callable[[dict[str, Any]], Iterable[ComposedToolRef]]

#: A tool extension's declared tool-references extractor, with the calling contract of
#: :data:`ToolRefsExtractor` over a kwargs blob a branch of the extension receives. It is called with
#: the name of the tool the extension extends in that branch, then the blob. An extension of a kind
#: that presents its own input schema (``ExtensionKind.declares_schema``) answers for the whole
#: blob: each call of the extended tool is an entry under that name, its arguments the entry's
#: ``tool_kwargs``. For any other kind the platform reads the extended tool's own names out of the
#: blob itself, and the extractor answers only those the extension's own parameters hold.
ExtensionToolRefsExtractor = Callable[[str, dict[str, Any]], Iterable[ComposedToolRef]]


class TemplateRef(BaseModel):
    """One stored template id a kwargs blob names, and where the base tool's own config names it.

    ``site`` is the base tool's own words for the place, printed as given.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    site: str = Field(min_length=1)


#: A base tool's declared template-references extractor, with the calling contract of
#: :data:`ToolRefsExtractor`: called with a kwargs blob the base tool receives, as given, it
#: returns one :class:`TemplateRef` per place the blob names a stored template id, and none
#: when it names none. A blob off the shape the base accepts is answered by raising
#: ``ValueError`` whose text names the place and quotes no value from the blob; any other
#: exception, or an entry that is not a ``TemplateRef``, is a plugin bug answered as a server
#: fault naming the base tool.
TemplateRefsExtractor = Callable[[dict[str, Any]], Iterable[TemplateRef]]

#: A rename referee: given the set of tool names a rename moves — the renamed tool and every
#: extension branch tool bound off it, or every tool one check moves at once — answers, keyed
#: by asked name, one :class:`ReferenceHolder` per live reference the rename would strand. A
#: name it holds nothing on is left out or maps to an empty list (no objection); a key that was
#: not asked is the referee's bug and fails the rename. It answers holders and has no side
#: effect: the rename preview calls it. It is asked once per gather, for all of those names
#: together, and a holder's summary names the name it holds. A referee raising is a hard failure
#: of the rename — never a silent bypass. The platform gathers every registered referee's answers
#: and blocks the rename when any holds.
ToolRenameReferee = Callable[[frozenset[str]], Awaitable[dict[str, list[ReferenceHolder]]]]

#: A rename cascade: given the old and the new name of one tool a rename moves, re-keys
#: what its owner holds against the old name onto the new. The platform calls it once for
#: each tool the rename moves (the preset, then each extension branch tool), only after
#: every veto and guard has passed and the new name is bound, before the old name is torn
#: down. It is called too, once and for the record's own name alone, with no holder or referee
#: asked: when a displaced preset (a stored preset whose name another tool took) is renamed, and
#: when a record is moved to its displaced key ``<name>~<n>``, a new name nothing is bound
#: under. A cascade raising fails the rename loudly: the platform calls every cascade it
#: already applied with the names swapped, unbinds the new name where it was bound, re-points
#: the record and answers the cascade's own message. A cascade is its own undo — called with
#: the names swapped it re-keys back — so a re-key onto a name that already holds records is an
#: error it raises, never a merge. The platform does not order the cascades among themselves.
ToolRenameCascade = Callable[[str, str], Awaitable[None]]

#: The kind of a delete referee that answers for tool names.
TOOLS_REFEREE_KIND: Final = "tools"

#: A delete referee: given the set of names of the one kind it is registered for that a delete
#: is about to remove — for :data:`TOOLS_REFEREE_KIND` the preset and every extension branch
#: tool bound off it — answers, keyed by asked name, one :class:`ReferenceHolder` per live
#: reference the delete would strand. A name it holds nothing on is left out or maps to an empty
#: list; a key that was not asked is the referee's bug and fails the gather. It answers who uses
#: the names and has no side effect: a preview calls it. It is asked once per gather, for all of
#: those names together, and a holder's summary names the name it holds. A referee raising fails
#: the gather — it is never read as nothing held. The platform gathers the answers of every
#: referee registered for the kind, and whoever asks decides what a holder means for the delete:
#: for :data:`TOOLS_REFEREE_KIND` any holder is a VETO, and cleanup belongs in a
#: :data:`ToolDeleteCascade`.
ToolDeleteReferee = Callable[[frozenset[str]], Awaitable[dict[str, list[ReferenceHolder]]]]

#: A delete cascade: given a tool name a delete removes, cleans up what its owner holds
#: against that name. The platform calls it once for each tool the delete removes (the
#: preset, then each extension branch tool), only after every veto and guard has passed and
#: before the record is removed. A cascade raising fails the delete loudly. The platform does
#: not order the cascades among themselves.
ToolDeleteCascade = Callable[[str], Awaitable[None]]

#: A state-template detach referee: given the ``(state name, template name)`` about to be
#: DETACHED, returns one :class:`ReferenceHolder` per live door binding (a preset version, a
#: conversation config, a hook, a schedule) whose ``state_binding`` still names that template
#: on that state (empty = no objection). It answers holders and has no side effect: the detach
#: preview calls it. A referee raising is a hard failure of the detach — never a silent
#: bypass. The platform gathers every registered referee's answers and blocks the detach when
#: any is non-empty.
StateTemplateDetachReferee = Callable[[str, str], Awaitable[list[ReferenceHolder]]]

#: A stored-template delete referee: answers every stored template id its owner's rows name,
#: each with one :class:`ReferenceHolder` per place that names it (``{}`` = holds nothing). It
#: is asked nothing and changes nothing: the platform decides which of those ids a delete
#: breaks — one the delete removes, or one whose text includes, extends or imports a removed
#: one at any depth — and names those holders. A referee raising is a hard failure of the
#: delete — never a silent bypass.
TemplateDeleteReferee = Callable[[], Awaitable[dict[str, list[ReferenceHolder]]]]


@runtime_checkable
class ClientTool(Protocol):
    """A registered tool bound for in-process use by an agent engine, framework-neutral.

    ``name`` is the full registered name (never truncated); ``input_schema`` is the JSON Schema of
    the arguments, the schema the MCP edge advertises. ``invoke`` returns the tool's value with
    secrets masked — a media, or a list with a media among its items, that is no error as its MCP
    content, a list of MCP content blocks; any other result as the JSON-native value a run of the
    tool makes, an error result as its whole MCP envelope with its ``isError`` — or a
    :data:`~tai42_contract.interactions.ParkSignal` (by type, unadapted) when a tool that declares it
    can pause parked. It raises :class:`ClientToolError` for a failure the model should see: the
    arguments do not validate; the call is refused before the body runs (the tier fence, the
    caller's reach, the identity's authorization, the call's connection, the tool no longer
    registered), in the refusal's own words; the body raised; a driver reached a FAILED terminal;
    the result cannot be handed (it cannot be JSON-encoded); a preset's output stage refused it.
    Every other error is raised raw (a park signal from a tool that does not declare it can pause —
    :class:`UndeclaredPauseError` —, the ask park seam's refusal of a caller ask that cannot land —
    :class:`~tai42_contract.interactions.CallerAskNoLanding` —, a dispatch under no door context,
    cancellation).
    """

    @property
    def name(self) -> str:
        """The full registered tool name."""
        ...

    @property
    def description(self) -> str:
        """The tool's description, as the model reads it."""
        ...

    @property
    def input_schema(self) -> dict[str, Any]:
        """The JSON Schema of the tool's arguments."""
        ...

    async def invoke(self, arguments: Mapping[str, Any]) -> Any:
        """Run the tool once with ``arguments``."""
        ...


class ClientToolError(Exception):
    """One call's model-visible failure; the message is worded for the model and names the tool."""

    def __init__(self, tool_name: str, message: str) -> None:
        """Carry the failed tool's name beside the model-facing ``message``."""
        super().__init__(message)
        self.tool_name = tool_name


class ToolAlreadyRegisteredError(ValueError):
    """A tool of this name is already bound on the live tool surface."""

    __tai_error_kind__ = ErrorKind.CONFLICT

    def __init__(self, name: str) -> None:
        """Name the tool whose name is taken."""
        super().__init__(f"tool {name!r} is already registered")
        self.name = name


class ToolInfo(BaseModel):
    """Descriptor for a registered tool.

    ``name`` is the registered key; ``base`` is the underlying tool it was
    bound from (a branch tool names itself, e.g. ``name_chain``).
    """

    name: str
    base: str = ""
    title: str = ""
    description: str = ""


__all__ = [
    "DECLARABLE_RUN_KINDS",
    "TOOLS_REFEREE_KIND",
    "TOOL_EXTRA_IDEMPOTENCY_KEY",
    "TOOL_META_BADGES",
    "TOOL_META_HIDDEN",
    "TOOL_META_PAUSES",
    "TOOL_META_RUN_KIND",
    "TOOL_META_TURN_TIMEOUT_SECONDS",
    "TOOL_NAME_MAX_LEN",
    "ClientTool",
    "ClientToolError",
    "ComposedToolRef",
    "DeliveryAddress",
    "ExtensionToolRefsExtractor",
    "NestedDoorFrameError",
    "PersonWait",
    "ReferenceHolder",
    "RunDelivery",
    "StateTemplateDetachReferee",
    "TemplateDeleteReferee",
    "TemplateRef",
    "TemplateRefsExtractor",
    "ToolAlreadyRegisteredError",
    "ToolDeleteCascade",
    "ToolDeleteReferee",
    "ToolInfo",
    "ToolInvocation",
    "ToolKwargsOf",
    "ToolRefsExtractor",
    "ToolRenameCascade",
    "ToolRenameReferee",
    "ToolRunKind",
    "UndeclarableRunKindError",
    "UndeclaredPauseError",
    "carried_person_wait",
    "collect_dispatch_usage",
    "collect_nested_dispatch_usage",
    "current_call_chain",
    "current_extras",
    "current_person_wait",
    "current_tool_invocation",
    "declared_run_kind",
    "get_park_completion",
    "get_run_delivery",
    "get_run_delivery_id",
    "note_person_waited",
    "person_wait_scope",
    "report_dispatch_usage",
    "reset_current_tool_invocation",
    "reset_park_completion",
    "run_delivery",
    "set_current_tool_invocation",
    "set_park_completion",
    "tool_call_frame",
]
