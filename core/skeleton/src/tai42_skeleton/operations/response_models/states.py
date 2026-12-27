"""Wire models for the states operations.

Cover ``/api/states*``, ``/api/state-templates*`` and ``/api/state-retention/prune``. The persisted
wire shapes (``StateDeclaration``, ``StateTemplateDocument``, ``StateRecord``, ``ConsumerRow``,
``StateSubject``, ``HeldPendingSave``) live in :mod:`tai42_contract.states` and are imported and
reused (or extended) here, never re-authored. A state's base or effective schema, an attachment's
resolved parameters/declarations and a composed regime rule are typed ``JsonValue``.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, JsonValue, RootModel
from tai42_contract.states import (
    ConsumerRow,
    HeldPendingSave,
    StateDeclaration,
    StateMigration,
    StateMigrationEntry,
    StateRecord,
    StateSubject,
    StateTemplateDocument,
)

from tai42_skeleton.states.service.records import FoldMode


class HeldPendingSaveList(RootModel[list[HeldPendingSave]]):
    """The saves held by a failed save or by a reply's outcome that a door read past or was accepted beside.

    Each names the held save, the save holding it, and the subjects it writes.
    """


class StateDeclarationList(RootModel[list[StateDeclaration]]):
    """The bare-list body of ``list_states`` — every declared state as its full ``StateDeclaration``.

    Base + composed effective schema, regimes and ``updated_at`` included.
    """


class StateAttachmentView(BaseModel):
    """One template attached on a state, as the served declaration read carries it.

    The ``template`` name, the ``path`` in the document where its fragment lands, and the
    attachment's resolved ``parameters`` and static ``declarations`` (both arbitrary per-template JSON).
    """

    template: str
    path: list[str]
    parameters: dict[str, JsonValue]
    declarations: dict[str, JsonValue]


class ServedStateView(BaseModel):
    """The full served declaration read of ``get_state``.

    The base ``schema`` and the
    composed ``effective_schema`` (both open JSON-Schema objects), the ``subject_kinds``
    the state serves and its ``default_subject_kind``, an optional ``retention_days``
    (``null`` to keep records forever), the state's ``attachments``, the absolute write-regime
    rules ``regimes`` (each ``{path, regime}``), and ``updated_at`` (the ISO timestamp of
    the last write, ``null`` before any). The Python attribute for the wire ``schema`` key
    is suffixed to avoid shadowing a ``BaseModel`` member; the wire key stays ``schema``
    via the alias.
    """

    model_config = ConfigDict(populate_by_name=True)

    name: str
    description: str
    schema_: dict[str, JsonValue] = Field(alias="schema")
    effective_schema: dict[str, JsonValue]
    subject_kinds: list[str]
    default_subject_kind: str
    retention_days: int | None
    attachments: list[StateAttachmentView]
    regimes: list[dict[str, JsonValue]]
    updated_at: str | None


class StateDeleteResult(BaseModel):
    """A state (or state-template) delete confirmation — ``deleted`` and the ``name`` removed."""

    deleted: bool
    name: str


class StateStats(BaseModel):
    """A state's record statistics.

    The total ``records`` count, the ``per_field`` and ``per_kind`` breakdowns (each a name-keyed count map),
    and the number of live ``consumers`` binding the state.
    """

    records: int
    per_field: dict[str, int]
    per_kind: dict[str, int]
    consumers: int
    held: HeldPendingSaveList = Field(
        default_factory=lambda: HeldPendingSaveList([]),
        description=(
            "Saves held by a failed save or by a reply's outcome; "
            "the counts are over committed records and exclude them."
        ),
    )


class StateDeclarationPutResponse(StateDeclaration):
    """The stored declaration a create or re-declare answers.

    With the catalog ``version`` it was stored at, the held saves it was accepted beside, and how many
    records its migration rewrote (``migrated``, ``null`` when it carried none).
    """

    version: int
    held: HeldPendingSaveList = Field(default_factory=lambda: HeldPendingSaveList([]))
    migrated: int | None = None


class StatePutRequest(BaseModel):
    """A create or re-declare: the ``declaration``, and the ``migration`` of the documents stored under the old one."""

    model_config = ConfigDict(extra="forbid")

    declaration: dict[str, JsonValue] = Field(
        description=(
            "The state declaration: `schema`, `subject_kinds`, `default_subject_kind` and the optional `description` "
            "and `retention_days`. The state's name is the path's."
        )
    )
    migration: StateMigration | None = Field(
        default=None, description="Rewrites every stored document into the new shape; only for a state that exists."
    )


class StateDetachRequest(BaseModel):
    """A detach's optional body: the ``migration`` of the documents stored under the template's fields."""

    model_config = ConfigDict(extra="forbid")

    migration: StateMigration | None = Field(
        default=None, description="Rewrites every stored document into the state's shape without the template."
    )


class StateAttachmentUpdateRequest(BaseModel):
    """An attachment's new ``declarations``, and the ``options`` of this one update."""

    declarations: dict[str, JsonValue] = Field(
        description="The template's declared inputs, as its parameter schema takes them; they replace the stored ones."
    )
    options: dict[str, JsonValue] = Field(
        default_factory=dict[str, JsonValue],
        description=(
            "Directives for this update alone: `close`, the close input the template declares (`{}` when it declares "
            "none), closes the open records the new declarations orphan."
        ),
    )


class StateSearchRequest(BaseModel):
    """A record search: the ``filters`` a record's document must contain, and the page to read."""

    filters: dict[str, JsonValue] = Field(
        default_factory=dict[str, JsonValue],
        description="The JSON object a matching document contains; an empty one is refused.",
    )
    cursor: str | None = Field(default=None, description="The `next_cursor` of the page before; absent for the first.")
    page_size: int | None = Field(
        default=None, ge=1, description="Matches per page. A value over the server's cap is capped, never refused."
    )


class StateRecordDocument(RootModel[dict[str, JsonValue]]):
    """The whole body is the subject's new document; no field wraps it."""


class StateRecordPatch(RootModel[dict[str, JsonValue]]):
    """The whole body is the patch: each of its top-level members replaces the document's; no field wraps it."""


class StateValidateRequest(RootModel[dict[str, JsonValue]]):
    """The whole body is the candidate document; no field wraps it."""


class StateApplyRequest(BaseModel):
    """An ordered batch of path ops for one subject's document."""

    ops: list[dict[str, JsonValue]] = Field(
        description="The ops, applied in order: each `{op, path, ...}`, its `path` the list of keys to its place."
    )
    op_id: str | None = Field(
        default=None, description="The idempotency key: a repeat of it on the same state and subject applies nothing."
    )


class StateTemplateJqApplyRequest(BaseModel):
    """An ``update`` program's ``input``, and the write's idempotency key."""

    input: JsonValue = Field(default=None, description="The program's `$input`, any JSON.")
    op_id: str | None = Field(
        default=None, description="The idempotency key: a repeat of it on the same state and subject applies nothing."
    )


class StateFoldRequest(BaseModel):
    """The subject a fold moves this one ``into``, and the ``mode`` the two documents combine by."""

    into: StateSubject = Field(description="The subject that survives.")
    mode: FoldMode = Field(
        description="`switch` keeps the survivor's document alone; `merge` fills it with the folded one's members."
    )


class StateMigrationList(RootModel[list[StateMigrationEntry]]):
    """The bare-list body of ``list_state_migrations`` — every migration applied to the state, newest first."""


class StateAttachmentRow(StateAttachmentView):
    """One attachment as the ``list_state_attachments`` listing carries it.

    The served :class:`StateAttachmentView` fields plus the ``state`` the attachment sits on.
    """

    state: str


class StateAttachmentList(RootModel[list[StateAttachmentRow]]):
    """The bare-list body of ``list_state_attachments`` — every template attached on the state."""


class AttachAck(BaseModel):
    """A template-attach confirmation — the ``state`` and ``template`` attached.

    ``version`` is the state's new catalog version and ``migrated`` how many records its migration rewrote (``null``
    when it carried none). ``held`` names the saves held by a failed save or by a reply's outcome whose subjects were
    read over their committed records.
    """

    attached: bool
    state: str
    template: str
    version: int
    migrated: int | None = None
    held: HeldPendingSaveList = Field(default_factory=lambda: HeldPendingSaveList([]))


class AttachUpdateAck(BaseModel):
    """An attachment-declarations update confirmation — the ``state`` and ``template`` updated.

    ``held`` names the saves held by a failed save or by a reply's outcome whose subjects were read over their
    committed records.
    """

    updated: bool
    state: str
    template: str


class DetachAck(BaseModel):
    """A template-detach confirmation — the ``state`` and ``template`` detached.

    ``version`` is the state's new catalog version and ``migrated`` how many records its migration rewrote (``null``
    when it carried none).
    """

    detached: bool
    state: str
    template: str
    version: int
    migrated: int | None = None


class StateSubjectEntry(BaseModel):
    """One subject holding a record for the state.

    Its ``subject`` identity and the ``updated_at`` epoch seconds of its last write.
    """

    subject: StateSubject
    updated_at: float


class StateSubjectsPage(BaseModel):
    """One keyset page of a state's subjects (``list_state_subjects``).

    ``next_cursor`` is the cursor the next page reads from, ``null`` on the last page.
    """

    subjects: list[StateSubjectEntry]
    next_cursor: str | None
    held: HeldPendingSaveList = Field(
        default_factory=lambda: HeldPendingSaveList([]),
        description="Saves held by a failed save or by a reply's outcome: their subjects show their last applied data.",
    )


class StateSearchPage(BaseModel):
    """One keyset page of a state's containment-matched records (``search_state_records``) — the matching subjects.

    ``next_cursor`` is ``null`` on the last page.
    """

    matches: list[StateSubjectEntry]
    next_cursor: str | None
    held: HeldPendingSaveList = Field(
        default_factory=lambda: HeldPendingSaveList([]),
        description=(
            "Saves held by a failed save or by a reply's outcome: "
            "their subjects are matched on their last applied data."
        ),
    )


class StateRecordOrNull(RootModel[StateRecord | None]):
    """The ``read_state_record`` body: one subject's record as a ``StateRecord``, or ``null`` when it holds none."""


class EraseAck(BaseModel):
    """A subject-record erase confirmation."""

    erased: bool


class FoldSubjectRef(BaseModel):
    """One end of a fold — the ``kind`` and ``key`` of a subject."""

    kind: str
    key: str


class FoldReport(BaseModel):
    """The ``fold_state_record`` report.

    The fold ``mode``, the ``from`` and ``into`` subjects, whether the fold was ``already`` in place (a quiet
    no-op), and the number of aliases ``flattened`` onto the survivor. ``merged_members`` — the survivor's
    newly-filled top-level members — rides ONLY a ``merge`` fold; a ``switch`` omits it.
    The Python attribute for the wire ``from`` key is suffixed (``from`` is a keyword);
    the wire key stays ``from`` via the alias.
    """

    model_config = ConfigDict(populate_by_name=True)

    mode: FoldMode
    from_: FoldSubjectRef = Field(alias="from")
    into: FoldSubjectRef
    already: bool
    flattened: int
    merged_members: list[str] | None = None


class StateConsumerList(RootModel[list[ConsumerRow]]):
    """The bare-list body of ``state_consumers`` — everything that binds the state.

    Each is a ``ConsumerRow`` (hooks, schedules, presets and a plugin's own); the consumers of a kind
    whose records the caller may not open are one ``withheld`` row, and an unlistable consumer family
    is a labelled ``unavailable`` row.
    """


class StateTemplateInstall(BaseModel):
    """A state template with the jq file its programs call: the shape a template is uploaded in and read back as.

    ``jq`` is the stored text of the template's jq file, ``None`` when it has none.
    """

    document: StateTemplateDocument
    jq: str | None


class StateTemplatePutRequest(BaseModel):
    """A template upload: the ``document``, its ``jq`` file, and the ``migration`` of the stored documents."""

    document: dict[str, JsonValue] = Field(description="The template document. The template's name is the path's.")
    jq: str | None = Field(default=None, description="The text of the jq file the document's programs call.")
    migration: StateMigration | None = Field(
        default=None,
        description=(
            "On a replace, rewrites the part at the attach path of every stored document of every state the template "
            "is attached to."
        ),
    )


class StateTemplatePutResponse(StateTemplateDocument):
    """The stored template document an upload answers.

    With the catalog ``version`` it was stored at, and how many records its migration rewrote over every state it is
    attached to (``migrated``, ``null`` when it carried none).
    """

    version: int
    migrated: int | None = None


class StateTemplateCatalogEntry(StateTemplateDocument):
    """One state-template document in the catalog listing.

    The stored :class:`StateTemplateDocument` plus ``attached_to`` (the number of states it is attached
    on) and ``shipped_default`` (true when it is an unedited shipped default).
    """

    attached_to: int
    shipped_default: bool


class StateTemplateCatalog(RootModel[list[StateTemplateCatalogEntry]]):
    """The bare-list body of ``list_state_templates`` — every platform state-template document with catalog columns."""


class PruneResult(BaseModel):
    """The ``prune_state_retention`` report.

    ``pruned`` maps each state whose records were swept to the number deleted (empty when nothing was past its
    horizon); ``held`` names the saves found held by a failed save or by a reply's outcome before the delete,
    except one the asking turn itself holds.
    """

    pruned: dict[str, int]
    held: HeldPendingSaveList = Field(default_factory=lambda: HeldPendingSaveList([]))
