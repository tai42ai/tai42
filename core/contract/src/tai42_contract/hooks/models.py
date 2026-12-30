"""Hook wire and persisted models: the register body, stored params, subject, and verifier binding."""

from __future__ import annotations

from typing import Annotated, Any, ClassVar, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.interactions.door_contract import ParkableDoorMixin
from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel
from tai42_contract.plugins.routes import PATH_SEGMENT_SLUG_RE
from tai42_contract.record_target import refuse_another_targets_members
from tai42_contract.sessions.inputs import SessionInput
from tai42_contract.states.binding import StateBinding
from tai42_contract.states.models import SUBJECT_KIND_RE
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, ConditionMixin, TemplatedText, expression_annotation
from tai42_contract.tools.retry import RetryLevel, ToolRetry

HOOK_DELIVERY_BLURB = (
    "the parsed webhook delivery (structured bodies merged top-level with query params; arbitrary text under raw_body)"
)
"""The input document every hook jq expression runs over, as its expression annotations gloss it."""

#: The hook's owned kind: a team thing.
HOOK_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM, key="hooks", feature="hooks", noun=KindNoun(one="hook", many="hooks")
)

# A hook's ``topic`` is dispatched as ONE path segment of the public webhook URL
# (``/universal_webhook/{topic}``), and its ``name`` addresses the hook on every
# management/delete door. A ``/`` (or a trailing newline) in either would mint a
# record no webhook delivery can ever route to and no door can address — so the
# charset is bounded to a single lowercase path segment (``PATH_SEGMENT_SLUG_RE``).


class TopicVerifierBinding(BaseModel):
    """A per-topic webhook-verifier binding: a registered verifier's name plus its per-topic ``config``.

    This is the persisted shape a hooks manager stores for a topic. ``verifier``
    names a registered :class:`~tai42_contract.webhooks.WebhookVerifier`; ``config``
    is that verifier's per-binding configuration and NEVER holds a secret value —
    only a ``secret_env`` naming the environment variable that does. The model is
    frozen so a validated binding cannot be mutated after it is read back.
    """

    model_config = ConfigDict(frozen=True)

    verifier: str = Field(min_length=1)
    config: dict[str, Any] = Field(default_factory=dict)


class HookSubject(BaseModel):
    """The optional state subject a hook fire targets.

    Carries the conversation-target scope ``(target_kind, target_name)``, the subject ``kind`` (matching
    :data:`~tai42_contract.states.SUBJECT_KIND_RE`), and a ``key_expr`` — a templated text
    carrying (inline or by stored id) a jq program evaluated over the event payload at
    fire — it must yield a non-empty string, else the fire fails loudly like any hook
    error. Frozen; deposited as the ambient state context so a state write during the fire
    is keyed and attributed to the hook.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    target_kind: ConversationTargetKind
    target_name: str = Field(min_length=1)
    kind: str
    key_expr: Annotated[
        TemplatedText,
        Field(
            json_schema_extra={
                EXPRESSION_ANNOTATION_KEY: expression_annotation(
                    label="subject key expression",
                    blurb=HOOK_DELIVERY_BLURB,
                    returns="a non-empty string: the subject key the fire's state reads and writes use",
                    caveats=["an empty, blank or non-string result fails the fire loudly"],
                )
            }
        ),
    ]

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, value: str) -> str:
        if not SUBJECT_KIND_RE.fullmatch(value):
            raise ValueError(f"subject kind {value!r} must match {SUBJECT_KIND_RE.pattern}")
        return value


class HookRegister(ConditionMixin, ParkableDoorMixin):
    """The client-facing register-a-hook request body: the fields a caller supplies.

    ``target_kind`` and ``target_name`` name what each fire reaches: a ``tool`` gets a run, a
    ``session`` (by its id) or an ``agent`` (by its template's name) gets an input.

    A ``tool`` target takes ``tool_kwargs``, ``retry`` and the four :class:`ParkableDoorMixin` jqs
    (``start_expr`` builds the fired tool's kwargs; ``cancel_expr`` / ``resume_expr`` act on the
    run's parked interactions; ``extras_expr`` builds the started run's extras), each evaluated
    over the event payload with the run's parked interactions bound as ``$parked``. A ``session``
    or ``agent`` target takes ``input``, the input each fire delivers where no program builds
    one, optional, and ``start_expr`` alone.

    ``runs_as_fingerprint`` is server-derived at bind and deliberately absent
    here; :class:`HookParams` is this shape plus that one stored field. A key it does not
    declare — an ownership field the platform writes among them — is refused.
    """

    model_config = ConfigDict(extra="forbid")

    # An empty name, topic or target would store a record no door can address, look up or route.
    name: str = Field(min_length=1)
    topic: str = Field(min_length=1)
    target_kind: ConversationTargetKind
    target_name: str = Field(min_length=1)

    @field_validator("name", "topic")
    @classmethod
    def _require_url_safe_segment(cls, value: str, info: ValidationInfo) -> str:
        if not PATH_SEGMENT_SLUG_RE.match(value):
            raise ValueError(
                f"{info.field_name} {value!r} must match {PATH_SEGMENT_SLUG_RE.pattern} "
                "(one lowercase URL path segment)"
            )
        return value

    runs_as: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The api key the hook fires as; its live stored grants authorize every tool call "
            "the fire makes. Required with access control on, refused with it off, where the "
            "hook fires as the deployment."
        ),
    )
    tool_kwargs: dict[str, Any] = Field(default_factory=dict)
    input: SessionInput | None = None
    retry: ToolRetry = RetryLevel.NEVER_REACHED

    run_max_attempts: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Attempts in all a run of this hook gets when it fails before the hook acts; unset, the deployment's "
            "own number applies."
        ),
    )

    # The optional state subject the fire targets; ``None`` leaves the fire with no
    # ambient state context, so a state tool it calls must carry an explicit subject.
    subject: HookSubject | None = None

    # The OPTIONAL door-layer state binding applied around the hook's tool fire; deposited
    # on the ambient dispatch context before ``run_recorded`` reaches ``run_tool``.
    state_binding: StateBinding | None = None

    @model_validator(mode="after")
    def _target_members(self) -> HookRegister:
        refuse_another_targets_members(
            f"hook {self.name}",
            self,
            self.target_kind,
            shaped="run",
            retry=self.retry,
            tool_kwargs=self.tool_kwargs,
            session_input=self.input,
        )
        return self


class HookParams(HookRegister, OwnedRecord):
    """The stored hook record: :class:`HookRegister` plus its ownership fields.

    ``owner`` and the sharing fields are the platform's, never a request body's;
    ``runs_as_fingerprint`` is server-derived at bind. Managers persist this shape, never
    the request body.
    """

    ownership_kind: ClassVar[OwnedKind] = HOOK_KIND

    runs_as_fingerprint: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The bound key's per-mint identity, derived server-side at bind and never "
            "client-supplied, present where ``runs_as`` is. The fire matches it against the "
            "live key, so a revoke+remint of the same key fails closed."
        ),
    )
