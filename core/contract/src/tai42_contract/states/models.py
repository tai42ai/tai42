"""The subject-keyed state store's wire models.

The shapes every door and tool read and write a subject's document through. The
runtime seams beside them live in :mod:`tai42_contract.states.unit` (the unit of
work) and :mod:`tai42_contract.states.consumer_seams` (the callables a consumer
registers on the states facet).

A *state* is a declared JSON document, one per *subject*. A subject is
``{target_kind, target_name, kind, key}``: the ``(target_kind, target_name)``
pair is the conversation-target scope (the only tenancy this platform has — the
pair a person never crosses), ``kind`` names the subject family the state
declares, and ``key`` addresses one subject within it. Kind ``person`` keys on a
person id from the identity store; every other kind is declared by the state.

These are the persisted/wire shapes only. The op/path engine, the effective-schema
composer, and the person/target validation are the skeleton's — this module pins
the models the door-agnostic facet passes across the seam, ``extra="forbid"`` so a
typo'd or stale key fails loudly at the boundary.

A JSON-Schema fragment travels under the wire key ``schema``; the Python attribute
is ``schema_`` (aliased) because a ``schema`` field would shadow
``BaseModel.schema`` — the read/write value is unchanged, only the attribute name.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.locale import canonical_locale
from tai42_contract.states.migration import StateMigration
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, TemplatedText, expression_annotation

#: A subject ``kind`` (and every entry of a declaration's ``subject_kinds``): a
#: lowercase identifier of at most 63 characters.
SUBJECT_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")

#: The state ``name`` charset. No ``:`` — the fill op-id namespace-qualifies on
#: ``:``, so a name carrying one would let two ledger keys collide.
STATE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

#: A lowercase slug of at most 63 characters: a template name is a URL path segment
#: (``/api/state-templates/{name}``).
TEMPLATE_NAME_RE = re.compile(r"^[a-z](?:[a-z0-9]|-(?=[a-z0-9])){0,62}$")

#: The one platform-validated kind: its key is a person id resolved against the
#: identity store, and the person's target must equal the subject's target.
PERSON_KIND = "person"

#: The subject kind of a state kept per conversation thread: its key is the thread a door's
#: context carries in :attr:`StateContext.thread`.
THREAD_KIND = "thread"

#: The upper bound on a record ``key`` length (the store column bound).
KEY_MAX_CHARS = 512

#: The ``retention_days`` upper bound — the store column is ``INTEGER`` (INT4), so a
#: larger value would raise a DB range error deep in a write instead of a clean,
#: early refusal.
MAX_RETENTION_DAYS = 2_147_483_647

#: The upper bound on a :class:`WriteOrigin` ``meta`` bag: the byte length of its compact
#: JSON serialization. A larger bag is refused loudly at the model boundary.
MAX_ORIGIN_META_BYTES = 4096

#: A write regime: ``single`` (one writer), ``composing`` (keyed ops or appends only) or ``free``.
RegimeName = Literal["single", "composing", "free"]

#: A template's read regime: ``programs`` (its record subtree is read only by its own programs) or ``free``.
ReadsRegime = Literal["programs", "free"]

#: One record-path segment of a template-relative path: an object key or the ``"*"`` wildcard.
PathSegment = Annotated[str, StringConstraints(min_length=1)]


class StateSubject(BaseModel):
    """One addressed subject: a scope ``(target_kind, target_name)`` plus ``(kind, key)`` within it.

    Equality (and identity across every store method) is all four fields. ``key`` is
    stripped and must be 1..512 characters; ``kind`` matches :data:`SUBJECT_KIND_RE`.
    Frozen so a validated subject cannot be mutated after it is read back.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    target_kind: ConversationTargetKind
    target_name: str = Field(min_length=1)
    kind: str
    key: str

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, value: str) -> str:
        if not SUBJECT_KIND_RE.fullmatch(value):
            raise ValueError(f"subject kind {value!r} must match {SUBJECT_KIND_RE.pattern}")
        return value

    @field_validator("key")
    @classmethod
    def _check_key(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("subject key must be non-blank")
        if len(trimmed) > KEY_MAX_CHARS:
            raise ValueError(f"subject key must be at most {KEY_MAX_CHARS} characters after trimming")
        return trimmed


class SubjectCandidates(BaseModel):
    """A target scope and the subject keys by kind within it.

    On a :class:`StateContext` it is what the door resolved besides its thread (``{"person":
    <id>}``); :meth:`StateContext.addressed_subjects` adds the thread's key, and a state's ambient
    subject is the entry for its ``default_subject_kind`` there. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    target_kind: ConversationTargetKind
    target_name: str = Field(min_length=1)
    by_kind: dict[str, str] = Field(default_factory=dict)
    # The BCP 47 languages to try for the conversation, canonical, most specific first, as the
    # platform decided them; the first is its language. ``()`` is the explicit "none known"
    # marker: the renderer never silently defaults to a language.
    locales: tuple[str, ...] = ()

    @field_validator("locales")
    @classmethod
    def _canonical_locales(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(canonical_locale(tag) for tag in value)


class StateContext(BaseModel):
    """The ambient execution-context snapshot one door deposits for every downstream write.

    It resolves each write's subject and provenance without a per-door argument.

    ONE generic object: the park carrier stores it whole, so a resumed run joins the
    same attribution later without a second field. ``door`` is the entering door's
    registry name, ``candidates`` the resolvable subjects (``None``: the door resolved
    no subject), ``thread`` the conversation thread the run belongs to (``None``: the
    door holds no thread), ``actor`` the accountable principal (a user id / execution
    key / ``None`` for system fires), ``turn_id`` the conversation turn,
    ``inbound_id`` the inbound message the turn answers, and ``run`` the runs-index row of
    the outermost dispatch the context's work runs in (``None``: in no dispatch's scope).
    Frozen.

    The thread is the context's one home of the thread-kind subject key: a context whose
    ``candidates.by_kind`` also holds :data:`THREAD_KIND` while ``thread`` is set is refused.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    door: str = Field(min_length=1)
    candidates: SubjectCandidates | None
    thread: str | None
    actor: str | None = None
    turn_id: str | None = None
    inbound_id: str | None = None
    run: str | None = None

    @model_validator(mode="after")
    def _one_thread_home(self) -> StateContext:
        if self.thread is not None and self.candidates is not None and THREAD_KIND in self.candidates.by_kind:
            raise ValueError(
                f"state context of door {self.door!r} carries the {THREAD_KIND!r} subject key both in "
                "thread and in candidates.by_kind; the thread is its one home"
            )
        return self

    def addressed_subjects(self) -> SubjectCandidates | None:
        """Every subject key this context addresses, by kind, under ``candidates``' target scope.

        ``candidates.by_kind`` plus the thread under :data:`THREAD_KIND` where one is set; ``None``
        where the door resolved no target scope, since a key addresses a subject only within one.
        """
        if self.candidates is None or self.thread is None:
            return self.candidates
        return self.candidates.model_copy(update={"by_kind": {**self.candidates.by_kind, THREAD_KIND: self.thread}})


class WriteOrigin(BaseModel):
    """What a CONSUMER knows about a write — and nothing else.

    A consumer supplies its own ``consumer`` name, ``run_id`` (its run), and an opaque ``meta``
    bag: a JSON object the platform stores and echoes verbatim — never reading a key from it —
    in which a consumer keeps its own provenance (its own identifiers, say). An ``op_id`` here
    protects nothing and is not stored: the idempotency key is the ``op_id`` argument of an apply
    or of a template's program, or the ``op_id`` of a write in a batch, and the audit trail shows
    that one. A merge and a replace take no key. ``door``, ``actor`` and ``turn_id`` are NOT here:
    they are stamped by the platform chokepoint from the ambient context, so the audit
    ledger cannot be forged by a consumer. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    consumer: str | None = None
    meta: dict[str, Any] | None = None
    run_id: str | None = None
    op_id: str | None = None

    @field_validator("meta")
    @classmethod
    def _check_meta(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return value
        try:
            encoded = json.dumps(value, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"origin meta must be a JSON object: {exc}") from exc
        if len(encoded) > MAX_ORIGIN_META_BYTES:
            raise ValueError(f"origin meta is {len(encoded)} bytes serialized; the limit is {MAX_ORIGIN_META_BYTES}")
        return value


class CompletedOrigin(WriteOrigin):
    """A :class:`WriteOrigin` completed by the platform write chokepoint.

    The consumer's fields plus the ``door``, ``actor``, ``turn_id`` and ``inbound_id``
    stamped from :class:`StateContext`. This is the shape the ``state_writes`` ledger
    row and the ``_trace`` stamp carry. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    door: str = Field(min_length=1)
    actor: str | None = None
    turn_id: str | None = None
    inbound_id: str | None = None


def _drop_schema_default(schema: dict[str, Any]) -> None:
    schema.pop("default", None)


class StateTemplateParameter(BaseModel):
    """One fillable template parameter: its value ``schema`` and an OPTIONAL ``default``.

    ``has_default`` tells an absent default from an explicit ``null`` one; the wire shape omits
    ``default`` when none was given.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, serialize_by_alias=True)

    schema_: dict[str, Any] = Field(alias="schema")
    # The published schema carries no ``default`` for ``default``: the key is absent on the wire
    # when the parameter has none, and a reader tells that apart from an explicit ``null``.
    default: Any = Field(default=None, json_schema_extra=_drop_schema_default)

    @property
    def has_default(self) -> bool:
        """Whether the parameter carries a default (an explicit ``null`` counts)."""
        return "default" in self.model_fields_set

    @model_serializer(mode="wrap")
    def _omit_unset_default(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if not self.has_default:
            data.pop("default", None)
        return data


class StateRegimeRule(BaseModel):
    """One write-regime rule: a ``path`` (object keys and the ``"*"`` wildcard; ``[]`` is the root) and its ``regime``.

    An undeclared path is ``free``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: list[PathSegment]
    regime: RegimeName


class StateTemplateTrace(BaseModel):
    """The trace switch: when ``enabled``, an operation under an attachment of the template stamps ``_trace``.

    The stamp lands in the object the operation writes, or in each object of the list it writes.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: StrictBool = False


class StateDeclaration(BaseModel):
    """A declared state: its identity, base schema, subject kinds, and optional retention.

    Carries its ``name``, human ``description``, base JSON ``schema`` (wire key ``schema``,
    attribute ``schema_``), the ``subject_kinds`` it serves (≥1, unique, each matching
    :data:`SUBJECT_KIND_RE`), the ``default_subject_kind`` a door's ambient subject resolves
    to (one of ``subject_kinds``), and an optional ``retention_days`` (a positive INT4, or
    unset to keep records forever).

    ``effective_schema`` is the base ``schema`` composed with every attached template's
    fragment, and ``regimes`` are the absolute write-regime rules composed over the
    attachments (each ``{path, regime}``, the attachment path prefixed onto the template's regime
    paths). ``updated_at`` is the row's last-write timestamp. The platform computes all
    three and serves them on every read; a client that supplies a non-``None`` value for
    any of them on a write is refused (``… is set/computed by the platform``), so none can
    be forged across the wire.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)

    name: str
    description: str = ""
    schema_: TemplatedText | dict[str, Any] = Field(default_factory=dict, alias="schema")
    subject_kinds: list[str] = Field(min_length=1)
    default_subject_kind: str
    retention_days: int | None = Field(default=None, gt=0, le=MAX_RETENTION_DAYS)
    effective_schema: dict[str, Any] | None = None
    regimes: list[StateRegimeRule] | None = None
    updated_at: datetime | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not STATE_NAME_RE.fullmatch(value):
            raise ValueError(f"state name {value!r} must match {STATE_NAME_RE.pattern}")
        return value

    @field_validator("subject_kinds")
    @classmethod
    def _check_subject_kinds(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("subject_kinds must be unique")
        for kind in value:
            if not SUBJECT_KIND_RE.fullmatch(kind):
                raise ValueError(f"subject kind {kind!r} must match {SUBJECT_KIND_RE.pattern}")
        return value

    @model_validator(mode="after")
    def _check_default_in_kinds(self) -> StateDeclaration:
        if self.default_subject_kind not in self.subject_kinds:
            raise ValueError(
                f"default_subject_kind {self.default_subject_kind!r} must be one of subject_kinds {self.subject_kinds}"
            )
        return self


_PARAMETERS_VARIABLE = ("parameters", "the attachment's effective parameters", {"limit": 3})
_DECLARATIONS_SAMPLE: dict[str, Any] = {"items": [{"id": "a", "label": "First item"}]}

_DECLARATIONS_CHECK_ANNOTATION = expression_annotation(
    label="declarations check",
    blurb="the declarations (static values) an attachment stores",
    variables=[_PARAMETERS_VARIABLE],
    returns="exactly boolean true accepts the declarations; a string result is the rejection message",
    caveats=["any other result rejects the declarations"],
    sample=_DECLARATIONS_SAMPLE,
)

_TEMPLATE_JQ_ANNOTATION = expression_annotation(
    label="template jq program",
    blurb="the record's attached subtree",
    variables=[
        _PARAMETERS_VARIABLE,
        ("declarations", "the attachment's declarations", _DECLARATIONS_SAMPLE),
        ("params", "an input program's declared params object (bound only for purpose input)", {"id": "a"}),
        ("input", "an update program's input (bound only for purpose update)", {"id": "a", "done": True}),
    ],
    returns=("for purpose input, the served value; for purpose update, a batch (list) of template-relative ops"),
    caveats=["the template's input programs are callable as prelude functions named tjq_<name>"],
    sample={"items": {"a": {"done": False}}},
)

_RECONCILE_CONTEXT_VARIABLES: list[tuple[str, str, Any]] = [
    _PARAMETERS_VARIABLE,
    ("declarations", "the declarations the update writes", {"items": []}),
    ("previous", "the declarations before the update", _DECLARATIONS_SAMPLE),
]

_RECONCILE_ORPHANS_ANNOTATION = expression_annotation(
    label="reconcile orphans",
    blurb="an open record's attached subtree",
    variables=_RECONCILE_CONTEXT_VARIABLES,
    returns=(
        "a list of {id, label} objects naming the items the subtree holds that the new declarations no longer cover; "
        "id and label are strings, any other key travels to close on $orphan"
    ),
    sample={"items": {"a": {"open": True}}},
)

_RECONCILE_INPUT_CHECK_ANNOTATION = expression_annotation(
    label="reconcile input check",
    blurb="the close input the caller supplied",
    variables=_RECONCILE_CONTEXT_VARIABLES,
    returns="true to admit the input; a string is the refusal's message",
    caveats=["any other result refuses the input"],
    sample={},
)

_RECONCILE_CLOSE_ANNOTATION = expression_annotation(
    label="reconcile close",
    blurb="the orphaned record's attached subtree",
    variables=[
        *_RECONCILE_CONTEXT_VARIABLES,
        ("orphan", "one item the orphans program returned, whole", {"id": "a", "label": "a"}),
        ("input", "the close input the caller supplied, admitted against reconcile.input", {}),
    ],
    returns="a list of template-relative ops that closes the orphan",
    sample={"items": {"a": {"open": True}}},
)


class StateTemplateDeclarations(BaseModel):
    """The ``declarations`` section of a state-template document.

    The JSON ``schema`` (wire key ``schema``, attribute ``schema_``) of the static values an
    attachment stores, and an OPTIONAL ``check`` — a :class:`~tai42_contract.template.TemplatedText`
    carrying a jq predicate over those values. Structural validation (the check's jq, the schema's
    shape) lives at the store; this model pins the served wire shape.

    The wire key ``schema`` is the attribute ``schema_`` (alias) because a ``schema`` field
    would shadow ``BaseModel.schema``.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)

    schema_: dict[str, Any] = Field(alias="schema")
    check: Annotated[
        TemplatedText | None, Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: _DECLARATIONS_CHECK_ANNOTATION})
    ] = None


class StateTemplateJq(BaseModel):
    """One named jq program on a state template.

    ``purpose`` is ``input`` — a read over the record returning a value — or ``update`` — a program
    over the record subtree (its ``.``) with ``$input`` bound, returning a template-relative op
    batch. ``jq`` is the program body as a
    :class:`~tai42_contract.template.TemplatedText` (inline ``content`` or a stored ``id``).
    ``params`` names the keys the program takes; ``reads``/``writes`` are the
    template-relative record paths an ``update`` program declares and are absent on an
    ``input`` program. Structural checks (jq compilation, path resolution) live at the store;
    this model pins the served wire shape.
    """

    model_config = ConfigDict(extra="forbid")

    purpose: Literal["input", "update"]
    jq: Annotated[TemplatedText, Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: _TEMPLATE_JQ_ANNOTATION})]
    description: str = ""
    params: list[str] = Field(default_factory=list)
    reads: list[list[str]] = Field(default_factory=list[list[str]])
    writes: list[list[str]] = Field(default_factory=list[list[str]])

    @model_validator(mode="after")
    def _reads_writes_only_on_update(self) -> StateTemplateJq:
        if self.purpose == "input" and (self.reads or self.writes):
            raise ValueError("an 'input' template_jq program declares no reads or writes")
        return self

    @model_serializer(mode="wrap")
    def _serialize_by_purpose(self, handler: Any) -> dict[str, Any]:
        """Serialize the program purpose-exact: an ``input`` carries no ``reads``/``writes`` on the wire.

        An ``update`` program carries both (each defaulting to an empty list). Dropping them for an
        input program keeps the served shape purpose-exact rather than padding it with empty
        record-path lists that only an update program means.
        """
        data = handler(self)
        if self.purpose == "input":
            data.pop("reads", None)
            data.pop("writes", None)
        return data


class StateTemplateReconcileInput(BaseModel):
    """What a reconcile close takes from the caller: the JSON Schema of the input object, and an optional jq check.

    The wire key ``schema`` is the attribute ``schema_`` (alias) because a ``schema`` field
    would shadow ``BaseModel.schema``.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)

    schema_: dict[str, Any] = Field(alias="schema")
    check: Annotated[
        TemplatedText | None, Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: _RECONCILE_INPUT_CHECK_ANNOTATION})
    ] = None


class StateTemplateReconcile(BaseModel):
    """The ``reconcile`` section of a state-template document.

    The programs the platform runs at a declarations update to settle the state's open records:
    ``orphans`` names the items of a record's attached subtree the new declarations no longer cover,
    ``close`` returns the template-relative op batch that closes one of them, and ``input`` declares
    what a close takes from the caller. Each program is a
    :class:`~tai42_contract.template.TemplatedText` (inline ``content`` or a stored ``id``).
    """

    model_config = ConfigDict(extra="forbid")

    orphans: Annotated[
        TemplatedText, Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: _RECONCILE_ORPHANS_ANNOTATION})
    ]
    close: Annotated[TemplatedText, Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: _RECONCILE_CLOSE_ANNOTATION})]
    input: StateTemplateReconcileInput | None = None


class StateTemplateDocument(BaseModel):
    """A state-template document: a reusable schema fragment and the programs that give records meaning.

    It carries the reusable schema fragment plus the parameters, write regimes, read regime
    (``reads``), attach-time ``declarations`` and ``trace`` switch the platform owns, plus
    ``template_jq`` (named jq programs — ``input``-purpose reads and ``update``-purpose record
    operations) and ``reconcile`` (how a declarations edit settles open records) that give the
    record its meaning. A template is data end to end: the states API serves an input-purpose
    result for a subject and applies an update-purpose program to a subject generically, so a
    template is usable through the API with no other engine. ``extra="forbid"`` refuses any key
    outside these.

    ``reads`` is the read side of the write regimes. ``programs`` declares that the record subtree
    under each attachment of the template is read only by the template's own ``input`` programs
    (the platform's door evaluates them, or a consumer's jq calls them) and changed only by its ``update`` programs
    (applied through the platform's apply chokepoint): a consumer's own jq never holds that
    subtree, whether or not its text reads it. ``free`` (the default) puts no limit on who reads
    the subtree. The model carries the value; the doors that admit consumer jq enforce it.

    The wire key ``schema`` is the attribute ``schema_`` (alias). The ``declarations``,
    ``template_jq`` and ``reconcile`` sections carry their served sub-shapes
    (:class:`StateTemplateDeclarations`, :class:`StateTemplateJq`,
    :class:`StateTemplateReconcile`); the skeleton store does the semantic validation (jq
    compilation, regime/record path resolution against the fragment) these models do not.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)

    kind: Literal["state-template"] = "state-template"
    name: str
    description: str = ""
    parameters: dict[str, StateTemplateParameter] = Field(default_factory=dict[str, StateTemplateParameter])
    schema_: TemplatedText | dict[str, Any] = Field(default_factory=dict, alias="schema")
    regimes: list[StateRegimeRule] = Field(default_factory=list[StateRegimeRule])
    reads: ReadsRegime = "free"
    declarations: StateTemplateDeclarations | None = None
    trace: StateTemplateTrace = Field(default_factory=StateTemplateTrace)
    #: ``name -> program`` — each a named jq program keyed by its handle.
    template_jq: dict[str, StateTemplateJq] | None = None
    reconcile: StateTemplateReconcile | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not TEMPLATE_NAME_RE.fullmatch(value):
            raise ValueError(f"template name {value!r} must match {TEMPLATE_NAME_RE.pattern}")
        return value


class AttachBody(BaseModel):
    """An attach request placing a template's fragment at a path in a state's document.

    ``path`` is where the fragment lands; the request also carries the attachment's parameter
    values, its static ``declarations``, and ``options`` — the per-operation bag of directives the
    attach reconcilers read, never stored or served back. ``migration`` rewrites the state's
    stored documents into the recomposed schema, and is recorded in the state's migration history.
    Every other key is refused.
    """

    model_config = ConfigDict(extra="forbid")

    path: list[str] = Field(default_factory=list)
    parameters: dict[str, Any] = Field(default_factory=dict)
    declarations: dict[str, Any] = Field(default_factory=dict)
    options: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "A per-operation bag of directives for the attach reconcilers, never stored or served back. The "
            "platform's reconciler reads one key, `close`: an object, the close input the template's "
            "`reconcile.input` declares (`{}` when it declares none); its presence tells a declarations update to "
            "close the records the new declarations orphan instead of refusing."
        ),
    )
    migration: StateMigration | None = None


class StateRecord(BaseModel):
    """A read record: a subject's ``data`` document with its sequence and fold provenance.

    Carries the ``state``, its ``subject``, the ``data`` document and its monotonic ``seq``, plus
    the ``canonical_subject`` a fold resolved the subject to and every subject ``folded_from`` into
    it. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: str
    subject: StateSubject
    data: dict[str, Any] = Field(default_factory=dict)
    seq: float
    canonical_subject: StateSubject
    folded_from: list[StateSubject] = Field(default_factory=list[StateSubject])


class ApplyResult(BaseModel):
    """The outcome of an ``apply``.

    ``applied`` reports whether it took (a replayed op-id or an empty batch is ``False``; a batch
    whose every op guard-skips still reports ``applied=True`` with the ops in ``skipped``); the
    resulting ``data`` and ``seq`` are set when it did, and ``skipped`` lists the ops (each a reason
    record) a guard held back.
    """

    model_config = ConfigDict(extra="forbid")

    applied: bool
    data: dict[str, Any] | None = None
    seq: float | None = None
    skipped: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])


class StateBatchWrite(BaseModel):
    """One item of an :meth:`~tai42_contract.app.facets.AppStates.apply_batch` write set.

    A single subject write, named exactly as ``apply`` / ``apply_template_jq`` name theirs:
    the ``state`` and ``subject`` it targets, its ``op_id`` idempotency key (applied once per
    state and surviving subject), and its consumer ``origin``. Exactly ONE authoring source is
    set — a raw ``ops`` batch (applied as ``apply`` would) OR a ``template_jq`` program name with its
    ``input`` (applied as ``apply_template_jq`` would); setting both, or neither, is refused
    loudly, and ``input`` is meaningful only with ``template_jq``. Frozen
    so a queued item cannot be mutated between build and the one transaction that applies the
    batch.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: str
    subject: StateSubject
    ops: list[dict[str, Any]] | None = None
    template_jq: str | None = None
    input: Any = None
    op_id: str | None = None
    origin: WriteOrigin

    @model_validator(mode="after")
    def _exactly_one_source(self) -> StateBatchWrite:
        if (self.ops is None) == (self.template_jq is None):
            raise ValueError("a batch write sets exactly one of 'ops' or 'template_jq'")
        if self.input is not None and self.template_jq is None:
            raise ValueError("a batch write sets 'input' only with 'template_jq'")
        return self


class TemplateJqResult(BaseModel):
    """The result of evaluating an ``input``-purpose ``template_jq`` program for a subject.

    The resolved ``name``, its ``purpose`` (always ``"input"`` here), and the ``value`` (any
    JSON — the program's jq output over the subject's record). A read; no write is
    recorded.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    purpose: Literal["input"] = "input"
    value: Any = None


class TemplateJqCall(BaseModel):
    """One call of an ``input``-purpose ``template_jq`` program in a batch evaluation.

    ``name`` is the program reference (``name`` or ``<template>.<name>``) and ``args`` the
    program's single ``$params`` object (every declared key present — a value may be null — and
    no other key). Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    args: dict[str, Any] = Field(default_factory=dict[str, Any])


class TemplateJqApplyResult(BaseModel):
    """The outcome of applying an ``update``-purpose ``template_jq`` program to a subject.

    Its ``name`` and the :class:`ApplyResult` outcome of the op batch its jq returned, run
    through the same ``apply`` chokepoint as a delta — ``applied`` (a replayed ``op_id`` or
    an empty batch is ``False``), the resulting ``data`` and ``seq`` when it applied, and the
    guard-``skipped`` ops.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    applied: bool
    data: dict[str, Any] | None = None
    seq: float | None = None
    skipped: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])


class UnitCommitResult(BaseModel):
    """The outcome of committing a unit of work.

    ``results`` is the provisional per-staged-write :class:`ApplyResult` in staged order, the
    answers the scope was served; ``outbox_id`` names the pending save the commit wrote (``None``
    when nothing was staged and no call was deferred), ``deferred_calls`` counts the calls it
    carries, and ``outcome_writes`` and ``outcome_calls`` the writes and calls it holds for the
    reply's outcome. The save is applied after the caller returns, in per-subject order, and every
    later reader of its subjects waits for it.
    """

    model_config = ConfigDict(extra="forbid")

    results: list[ApplyResult] = Field(default_factory=list[ApplyResult])
    outbox_id: str | None = None
    deferred_calls: int = 0
    outcome_writes: int = 0
    outcome_calls: int = 0


class WriteEntry(BaseModel):
    """One row of a subject's audit trail.

    The ``seq`` and timestamp ``at`` of the write, the :class:`CompletedOrigin` that produced it,
    and the absolute ``paths`` it touched (each a list of string keys / integer list indices).
    """

    model_config = ConfigDict(extra="forbid")

    seq: float
    at: datetime
    origin: CompletedOrigin
    paths: list[list[str | int]] = Field(default_factory=list[list[str | int]])


class WritesPage(BaseModel):
    """One keyset page of a subject's write ledger.

    The ``items`` (newest first) and the ``next_cursor`` a caller feeds the next call.
    ``next_cursor`` is an opaque cursor when the page is full, else ``None`` — the page-model idiom
    the subject and search pages share, so a caller pages the audit trail the same way it pages them.
    """

    model_config = ConfigDict(extra="forbid")

    items: list[WriteEntry] = Field(default_factory=list[WriteEntry])
    next_cursor: str | None = None


class ConsumerLink(BaseModel):
    """Where the Studio opens a consumer.

    A feature ``token`` + ``search`` (a states page → hooks/scheduling/presets cross-link) OR a
    ``plugin_path`` + ``search`` (a plugin's own screen). All optional — a consumer that renders no
    link supplies none.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    token: str | None = None
    plugin_path: str | None = None
    search: dict[str, Any] | None = None


class ConsumerRow(BaseModel):
    """One thing that binds a state, as the Consumers tab reads it.

    Its ``kind`` (hook / schedule / preset / a consumer plugin's own kind), ``name``,
    human ``detail`` and optional ``link``. ``unavailable`` (mutually exclusive with the rest) marks a
    consumer family that cannot be listed on this deployment (e.g. no scheduling backend), surfaced
    as a muted line — never swallowed.

    ``owned_kind`` is the key of the owned kind whose record ``name`` is (``None``: no owned record). The
    consumers of a kind whose records the caller may not open are a single count row: ``kind``,
    ``withheld``, how many consumers it stands for (a record that binds the state twice is two), and
    ``detail``, the count and why, with no name, link or ``owned_kind``. A lister names every consumer
    and never sets ``withheld``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    name: str | None = None
    detail: str | None = None
    link: ConsumerLink | None = None
    unavailable: str | None = None
    owned_kind: str | None = Field(default=None, min_length=1)
    withheld: int | None = Field(default=None, ge=1)
