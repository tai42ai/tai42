"""The conversation routing row: the create body, the stored row, and the door/mode vocabulary."""

from __future__ import annotations

import re
import string
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Annotated, ClassVar, Final, Literal, Self, cast
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    RootModel,
    Tag,
    field_validator,
    model_validator,
)

from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.conversations.overlap import OverlapPolicy
from tai42_contract.interactions.door_contract import PARKED_VARIABLE_ANNOTATION, ParkableDoorMixin
from tai42_contract.interactions.reply_text import NON_BLANK_PATTERN, ReplyText
from tai42_contract.locale import canonical_locale, normalize_optional_locale
from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel
from tai42_contract.record_target import refuse_another_targets_members
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, TemplatedText, expression_annotation
from tai42_contract.tools.retry import RetryLevel, ToolRetry

if TYPE_CHECKING:
    from tai42_contract.presets import PresetBody

#: The registry name of the door a message posted to an ``api`` route enters through.
#: The conversation route's owned kind: a team thing.
ROUTE_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM, key="routes", feature="conversations", noun=KindNoun(one="route", many="routes")
)

API_CONVERSATIONS_MESSAGES_DOOR_NAME: Final = "api:conversations-messages"

#: The prefix of a channel's door name, ``channel:<name>``; ``<name>`` is the name the
#: channel registers under.
CHANNEL_DOOR_PREFIX: Final = "channel:"

#: A route's door kind: ``api`` delivers by signed callback, ``channel`` delivers back
#: through the medium adapter's ``notify``.
ConversationDoorKind = Literal["api", "channel"]

#: A channel name: non-blank and ``:``-free. It prefixes the inbound-dedupe and outbound-index
#: keys, so a ``:`` in it would shift the separator and let one channel read another's entry.
CHANNEL_NAME_PATTERN: Final = r"^[^:]*[^:\s][^:]*$"

#: A channel door name: the prefix and a channel name.
CHANNEL_DOOR_PATTERN: Final = f"^{CHANNEL_DOOR_PREFIX}{CHANNEL_NAME_PATTERN.removeprefix('^')}"

_CHANNEL_DOOR_RE: Final = re.compile(CHANNEL_DOOR_PATTERN)


def channel_door(channel: str) -> str:
    """The door name of the channel registered as ``channel``."""
    return f"{CHANNEL_DOOR_PREFIX}{channel}"


def conversation_door_kind(door: str) -> ConversationDoorKind | None:
    """The door kind of a route's door name, or ``None`` for a door no route is reached through."""
    if door == API_CONVERSATIONS_MESSAGES_DOOR_NAME:
        return "api"
    if _CHANNEL_DOOR_RE.fullmatch(door):
        return "channel"
    return None


def door_channel(door: str) -> str | None:
    """The channel name a ``channel:<name>`` door carries, or ``None`` for any other door."""
    if conversation_door_kind(door) != "channel":
        return None
    return door.removeprefix(CHANNEL_DOOR_PREFIX)


#: The rule a route's door breaks when it is of neither kind; a channel name is non-blank and ``:``-free.
CONVERSATION_DOOR_RULE: Final = (
    f"door is neither {API_CONVERSATIONS_MESSAGES_DOOR_NAME!r} nor a {CHANNEL_DOOR_PREFIX}<name> door "
    "with a non-blank, ':'-free channel name"
)


def _require_conversation_door(door: str) -> str:
    if conversation_door_kind(door) is None:
        raise ValueError(f"{CONVERSATION_DOOR_RULE}: {door!r}")
    return door


#: A route's door: a registry name of either kind, ``api:conversations-messages`` or ``channel:<name>``.
ConversationDoor = Annotated[str, AfterValidator(_require_conversation_door)]

#: A bind validator a plugin registers for the one tool or agent it OWNS, consulted when a
#: conversation route's target RESOLVES to that owner (an agent is its own name; a tool walks
#: its parent-tool chain, so a preset inherits its base tool's owner). Given the route's FULL
#: create model and the target's CANDIDATE body — the owned tool's stored body for a preset
#: target, or ``None`` when the target carries no such body — it returns the BLOCKING message
#: lines that forbid binding the target to the route (empty = allow). Consulted after the
#: target exists but before the row is written, so a defect the target carries against the
#: route's own door fields is refused at bind, not discovered at run time. The candidate body
#: lets the owner judge a NOT-YET-ACTIVE version of the target (a version a write would make
#: active), not only the active one. Passing the whole create model (not just the name) lets
#: the owner judge the target against those door fields. Blocking only — a warning is not a
#: bind-path concept.
TargetBindValidator = Callable[
    ["ApiConversationRouteCreate | ChannelConversationRouteCreate", "PresetBody | None"], Awaitable[Sequence[str]]
]

#: A thread's conversation control mode: ``agent`` runs the target turn (a tool dispatch or a
#: session's input); ``manual`` suppresses the target turn so an operator answers by hand,
#: while platform control turns (pairing, first-contact greeting) still run.
ConversationMode = Literal["agent", "manual"]

#: The mode values, for the store and the doors that validate an override.
CONVERSATION_MODES: tuple[ConversationMode, ...] = ("agent", "manual")

# Route names key the ``bridge:{route_name}:{address}`` thread namespace, so the
# vocabulary must exclude ``:``.
ROUTE_NAME_RE = re.compile(r"^[a-z0-9-]+$")

#: An absolute https URL (scheme case-insensitive) whose authority is non-empty and carries no
#: ``@`` userinfo. It never refuses a value :func:`_require_https_url` accepts; that check stays the
#: authority for what the pattern cannot express (an empty hostname, a malformed bracket host, a
#: whitespace or control character anywhere).
HTTPS_CALLBACK_PATTERN: Final = r"^[hH][tT][tT][pP][sS]://[^/?#@]+(?:[/?#]|$)"


def _require_https_url(value: str) -> str:
    # Must parse (not ``startswith``): rejects hostless ``https://``, scheme-only or
    # relative strings, ``user@host`` authority spoofing, and malformed authorities.
    # ``urlsplit`` silently strips leading whitespace/control characters and drops tab/CR/LF,
    # so a value carrying any is refused before parsing: the stored URL is the one validated.
    clean = not any(ch.isspace() or not ch.isprintable() for ch in value)
    try:
        split = urlsplit(value) if clean else None
    except ValueError:
        split = None
    if split is None or split.scheme != "https" or not split.hostname or "@" in split.netloc:
        raise ValueError("callback_url must be an absolute https URL with no userinfo")
    return value


# The fields a route's ``pairing_code`` reply may reference: the fresh code and its expiry.
_PAIRING_CODE_FIELDS: Final = frozenset({"pairing_code", "expires_at"})


def _check_pairing_code_template(template: str) -> str:
    # Parsed exactly as :meth:`str.format` renders it, so a malformed template, an auto-numbered
    # ``{}``, a foreign field, or a field carrying a conversion or format spec is refused at the
    # write, never rendered wrong or raised when the reply is drawn. The code itself must appear:
    # a code reply without the code tells the end user nothing.
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise ValueError(f"reply_texts.pairing_code is not a valid template: {exc}") from exc
    names: set[str] = set()
    for _literal, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if field_name not in _PAIRING_CODE_FIELDS or conversion is not None or format_spec:
            raise ValueError(
                "reply_texts.pairing_code may reference only the {pairing_code} and {expires_at} fields, "
                f"got an unsupported field {field_name!r}"
            )
        names.add(field_name)
    if "pairing_code" not in names:
        raise ValueError("reply_texts.pairing_code must contain the {pairing_code} field")
    return template


class LocalizedReplyText(RootModel[Annotated[dict[str, ReplyText], Field(min_length=1)]]):
    """One fixed reply in each language it is written in: BCP 47 tag to text, at least one. Frozen.

    A tag is stored in its canonical spelling; two spellings of one tag are refused.
    """

    model_config = ConfigDict(frozen=True)

    @field_validator("root")
    @classmethod
    def _canonical_tags(cls, value: dict[str, str]) -> dict[str, str]:
        texts: dict[str, str] = {}
        for tag, text in value.items():
            canonical = canonical_locale(tag)
            if canonical in texts:
                raise ValueError(f"two texts are given for the language {canonical!r}")
            texts[canonical] = text
        return texts


class ReplyTexts(BaseModel):
    """The caller's words for the platform's fixed participant replies on one route. Frozen, strict keys.

    ``error`` is sent when a turn the participant sent fails and the target gave no reply;
    ``unavailable`` when a message is refused for the state of its session, of its route or of its
    route's key, or when a session took it and later dropped it;
    ``slow_down`` when an address is over the turn cap; ``pairing_linked`` when a pair code was
    redeemed and the two persons merged; ``pairing_unlinked`` when ``/unlink`` detached the
    address; ``pairing_not_linked`` when ``/unlink`` came from an address linked to nothing;
    ``pairing_code_invalid`` when a redeem was refused; ``pairing_code_own_conversation`` when a
    code was sent back in the conversation it was minted for; ``pairing_code`` is the ``/link`` reply
    carrying the fresh code, a template that MUST reference ``{pairing_code}`` and may reference
    ``{expires_at}`` (the code's ISO-8601 expiry), with no conversion or format spec;
    ``pairing_link_unavailable`` when a redeem met a person being erased (its code is consumed,
    so the reply asks for a new one); ``pairing_unlink_unavailable`` when ``/unlink`` met the
    sender's person being erased; ``rejected_unsupported_type`` / ``rejected_too_large`` /
    ``rejected_could_not_receive`` / ``rejected_unreadable`` / ``rejected_choice_unavailable``
    are the notices for an inbound message the channel cannot bridge, a file over the cap, a
    file the channel could not fetch, an inbound message whose body the channel could not read,
    and a tap on a choice the channel can no longer read. Every member but
    ``pairing_code`` is literal text: a ``{`` in it is drawn as written. Each is a
    :class:`LocalizedReplyText`, one text per language. A participant reads the text of the
    conversation's language, falling back as the platform orders its languages; where the member is
    absent or holds none of them, the built-in English reply is sent. An empty catalogue names
    nothing and is refused; an unknown key is refused.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    error: LocalizedReplyText | None = None
    unavailable: LocalizedReplyText | None = None
    slow_down: LocalizedReplyText | None = None
    pairing_linked: LocalizedReplyText | None = None
    pairing_unlinked: LocalizedReplyText | None = None
    pairing_not_linked: LocalizedReplyText | None = None
    pairing_code_invalid: LocalizedReplyText | None = None
    pairing_code_own_conversation: LocalizedReplyText | None = None
    pairing_code: LocalizedReplyText | None = None
    pairing_link_unavailable: LocalizedReplyText | None = None
    pairing_unlink_unavailable: LocalizedReplyText | None = None
    rejected_unsupported_type: LocalizedReplyText | None = None
    rejected_too_large: LocalizedReplyText | None = None
    rejected_could_not_receive: LocalizedReplyText | None = None
    rejected_unreadable: LocalizedReplyText | None = None
    rejected_choice_unavailable: LocalizedReplyText | None = None

    @field_validator("pairing_code")
    @classmethod
    def _pairing_code_template(cls, value: LocalizedReplyText | None) -> LocalizedReplyText | None:
        if value is not None:
            for template in value.root.values():
                _check_pairing_code_template(template)
        return value

    @model_validator(mode="after")
    def _at_least_one_set(self) -> ReplyTexts:
        if all(getattr(self, name) is None for name in type(self).model_fields):
            raise ValueError("reply_texts must set at least one member")
        return self

    def text(self, member: str, locales: tuple[str, ...]) -> str | None:
        """The text of ``member`` in the first of ``locales`` it holds, ``None`` when it holds none of them.

        A name that is no member raises :class:`KeyError`.
        """
        texts: LocalizedReplyText | None = dict(self)[member]
        if texts is None:
            return None
        return next((texts.root[locale] for locale in locales if locale in texts.root), None)


RouteStartExpr = Annotated[
    TemplatedText | None,
    Field(
        json_schema_extra={
            EXPRESSION_ANNOTATION_KEY: expression_annotation(
                label="start expression",
                blurb=(
                    "the inbound turn payload the route maps to the started run's kwargs on a tool target, "
                    "or to the session's input on an agent or a session target"
                ),
                variables=[PARKED_VARIABLE_ANNOTATION],
                keys=[
                    ("message", "the inbound message text"),
                    ("sender", "the sending address"),
                    ("our_identity", "a channel door: the medium address we are texted at"),
                    ("channel", "a channel door: the channel name the door carries"),
                    ("route", "the name of the conversation route the turn entered through"),
                    ("thread_id", "the turn's canonical thread id (the thread doors' id)"),
                    ("person_id", "multichannel only: the linked person's id"),
                    ("person_addresses", "multichannel only: the person's known addresses"),
                    ("params", "non-empty entry params, nested under this key"),
                    ("form", "a structured form submission, present only when the inbound carried one"),
                    (
                        "form_tag",
                        "the caller-set opaque per-send form tag, present only when the submission carried one",
                    ),
                    (
                        "attachments",
                        "inbound media the participant sent, present only when the inbound carried some",
                    ),
                    (
                        "location",
                        "a geographic point the participant shared, present only when the inbound carried one",
                    ),
                    (
                        "reply_to",
                        "the earlier message this one replies to, {message_id, status, text}; present only when "
                        "the inbound quoted one",
                    ),
                    (
                        "messages",
                        "overlap deliver=all: the batch carried into this turn, in acceptance order, "
                        "each {id, text, accepted_at} (+ params/form/form_tag/attachments/location/reply_to when "
                        "that message carried them)",
                    ),
                    (
                        "superseded",
                        "overlap deliver=all: messages dropped in favour of this turn, in the same shape; "
                        "present only when non-empty",
                    ),
                    (
                        "turn",
                        "the turn: {id, inbound: {id, kind, source}, address, subject: {target_kind, target_name, "
                        "person, thread, locale}, reply_window: {state, closes_at}, unseen: {truncated, entries}, "
                        "lines}; address is the participant's address the reply goes to, on a message and an event "
                        "turn alike; "
                        "reply_window.state is open (a free-form reply is allowed until closes_at), closed, or none "
                        "(no window on this channel or address); unseen.entries are the thread's exchanges the "
                        "target has not seen since its own last completed turn, with those that turn left pending "
                        "as they stand now, oldest first, each {id, origin, target_action, target_kind, "
                        "target_name, inbound, outcome: {status, answer, parts}}; lines are the lines of those "
                        "exchanges the target neither said nor was handed, oldest first, each {role, content, "
                        "attachments}, its files by media id",
                    ),
                    ("event", "an event turn's structured payload {id, kind, payload}; absent on a message turn"),
                ],
                returns=(
                    "a tool target: the JSON object dispatched as the started run's kwargs, null starting nothing; "
                    "an agent or a session target: the whole input {text, attachments, unseen}, null building none"
                ),
            )
        }
    ),
]
"""A conversation route's ``start_expr`` field type, carrying the route's expression annotation.

A templated text carrying (inline or by stored id) a jq program mapping the inbound turn payload to
the started run's kwargs on a tool target, or to the session's input on an agent or a session
target; rendered then compiled at create. It reads the run's currently parked interactions as
``$parked``. Every surface that creates or reads back a route declares its
``start_expr`` with this type, so each generated schema glosses the same input keys."""

RouteReplyExpr = Annotated[
    TemplatedText | None,
    Field(
        json_schema_extra={
            EXPRESSION_ANNOTATION_KEY: expression_annotation(
                label="reply expression",
                blurb=(
                    "a tool target: the started run's result (the SUCCESS shape) the route maps to the "
                    "participant reply, null when the run asked its caller instead of finishing; an agent or a "
                    "session target: each message.final sent to the address, {text, structured?}"
                ),
                variables=[
                    (
                        "turn",
                        "the turn this reply answers ({id, inbound, address, subject, reply_window, unseen, "
                        "lines}); address is the participant's address this reply goes to; "
                        "reply_window {state, closes_at} is read when the turn starts, or at delivery for a late "
                        "reply: open until closes_at, closed, or none; unseen {truncated, entries} is the thread's "
                        "exchanges the target has not seen since its own last completed turn, with those that turn "
                        "left pending as they stand now (a failed turn's line, a manual-mode message, an operator's "
                        "message, a send, another target's turn), oldest first, each entry "
                        "{id, origin, target_action, target_kind, target_name, inbound, outcome}; lines are the "
                        "lines of those exchanges the target neither said nor was handed, each {role, content, "
                        "attachments}; null when an out-of-band delivery's originating record has aged out",
                        {
                            "id": "m-1",
                            "inbound": {"id": "i-1", "kind": "message", "source": "chat-line"},
                            "address": "alice",
                            "subject": {
                                "target_kind": "tool",
                                "target_name": "echo",
                                "person": None,
                                "thread": "t-1",
                                "locale": None,
                            },
                            "reply_window": {"state": "open", "closes_at": "2026-01-02T09:30:00Z"},
                            "unseen": {
                                "truncated": False,
                                "entries": [
                                    {
                                        "id": "m-0",
                                        "origin": "client",
                                        "target_action": "none",
                                        "target_kind": "agent",
                                        "target_name": "assistant",
                                        "inbound": {
                                            "id": "i-0",
                                            "kind": "message",
                                            "source": "chat-line",
                                            "text": "show the status",
                                        },
                                        "outcome": {
                                            "status": "error",
                                            "answer": "This line is not available right now.",
                                            "parts": None,
                                        },
                                    }
                                ],
                            },
                            "lines": [
                                {"role": "user", "content": "show the status", "attachments": list[str]()},
                                {
                                    "role": "assistant",
                                    "content": "This line is not available right now.",
                                    "attachments": list[str](),
                                },
                            ],
                        },
                    ),
                    (
                        "asks",
                        "the run's caller-ask entries when it asked instead of finishing (each the full parked "
                        "entry); an empty list on a plain result",
                        [{"id": "i-42", "question": "proceed?", "answer_format": "confirm"}],
                    ),
                    PARKED_VARIABLE_ANNOTATION,
                ],
                returns="the reply: null (silent), a string, or a list of answer parts",
            )
        }
    ),
]
"""A conversation route's ``reply_expr`` field type, carrying the route's expression annotation.

A jq program mapping the started run's returned value (a tool target) or each final message sent to the
address (an agent or a session target) to the participant reply; a failed run raises and takes the
error outcome before mapping. Every surface that creates or reads back a route declares its
``reply_expr`` with this type, so each generated schema glosses the same input."""


class _ConversationRouteFields(ParkableDoorMixin):
    """The client-facing create/edit body for a conversation route: the fields a caller supplies.

    Binds a ``(target_kind, target_name)`` — an ``agent``, a ``tool`` or a ``session`` — to
    the ``runs_as`` key the turn runs AS (bound with pass-role at create). A ``tool`` target
    may carry the parkable-door jq (:class:`ParkableDoorMixin`: ``cancel_expr`` / ``resume_expr`` /
    ``start_expr`` / ``extras_expr``) plus a ``reply_expr``: ``start_expr`` builds the dispatch's
    kwargs, the cancel/resume jqs act on the run's parked interactions, ``extras_expr`` builds the
    run's extras, and ``reply_expr`` maps the result to the participant reply. An ``agent`` or
    ``session`` target carries ``start_expr``, building the session's input, and ``reply_expr``,
    shaping each final message sent to the address; a session's questions are answered and
    cancelled through its own doors and no kind reads extras, so ``cancel_expr``, ``resume_expr``
    and ``extras_expr`` set on such a route are refused at the write. The door
    variants refine the door-exclusive fields: :class:`ApiConversationRouteCreate` MAY carry an https ``callback_url``
    (the answer sink; when absent the caller reads its answer back from the poll door);
    :class:`ChannelConversationRouteCreate` carries its channel's ``channel:<name>`` door plus the
    account it answers through: the ``connection_id`` of one, or the ``our_identity`` the medium is
    texted at (N rows may share a channel, each its own identity).
    Each variant keeps every field, a field exclusive to the other door typed ``None``. The
    server-derived ``callback_secret`` and ``runs_as_fingerprint`` are deliberately absent;
    the stored variants are these shapes plus those. Frozen; a key it does not declare — an
    ownership field the platform writes among them — is refused.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # A ``:``-free slug: it keys the ``bridge:{route_name}:{client_address}`` thread
    # namespace, where a ``:`` would let one route's threads collide with another's.
    route_name: Annotated[str, Field(pattern=ROUTE_NAME_RE.pattern)]
    target_kind: ConversationTargetKind
    target_name: str = Field(min_length=1)
    # ``start_expr`` overrides the mixin's generic gloss with this route's own input keys and
    # ``reply_expr`` maps the run's returned value (see :data:`RouteStartExpr` / :data:`RouteReplyExpr`).
    # Each is declared through its ``Annotated`` alias so the attribute default stays the ``None``
    # literal — the api-gate flags a ``Field(default=...)`` redeclaration as breaking.
    start_expr: RouteStartExpr = None
    reply_expr: RouteReplyExpr = None
    retry: ToolRetry = RetryLevel.NEVER_REACHED
    # The thread's control mode when no per-thread override is set: ``agent`` runs the
    # target turn, ``manual`` suppresses it for an operator to answer.
    initial_mode: ConversationMode = "agent"
    runs_as: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The api key the turn runs AS; its live stored grants authorize the tool dispatch or "
            "the session's input and every tool call the turn makes. Required with access control on, "
            "refused with it off, where the turn runs as the deployment."
        ),
    )
    # A per-route override of the global ``per_address_turns_per_hour`` cap: the positive
    # per-hour turn rate this route's per-address buckets run at, or ``None`` to run at the
    # global rate.
    turns_per_hour_override: int | None = Field(default=None, gt=0)
    # This route's own values over the installation's settings of the same names; ``None`` runs the
    # route at the installation's value, and 0 seconds of working signal turns the signal off.
    answer_retention_ttl_seconds: int | None = Field(default=None, gt=0)
    sync_wait_max_seconds: int | None = Field(default=None, gt=0)
    working_signal_max_seconds: float | None = Field(default=None, ge=0)
    max_outbound_chunks: int | None = Field(default=None, gt=0)
    pair_code_ttl_seconds: int | None = Field(default=None, gt=0)
    owed_greeting_ttl_seconds: int | None = Field(default=None, gt=0)
    # The catalogue of the platform's fixed participant replies on this line, a text per
    # language; ``None`` or an unset member draws the built-in English. A member whose moment
    # never comes on this line (a pairing member on a route whose target does not pair) is never
    # drawn.
    reply_texts: ReplyTexts | None = None
    # The conversation's language of last resort, tried after the one its run stated, the person's
    # stored one and the message's own hint; canonicalized through the one locale seam (a malformed
    # tag is rejected loudly, never guessed). A route with none leaves a participant of unknown
    # language the built-in English replies, even where ``reply_texts`` holds an English text.
    locale: str | None = None
    # How this route treats a running turn and the newer participant messages that overlap it
    # (learn/cancel/carry). The default policy (continue/one/no window) runs one turn per
    # message and leaves the payload unchanged.
    overlap: OverlapPolicy = OverlapPolicy()

    @field_validator("locale")
    @classmethod
    def _canonical_locale(cls, value: str | None) -> str | None:
        return normalize_optional_locale(value)

    @model_validator(mode="after")
    def _tool_target_only_programs(self) -> Self:
        if self.target_kind != "tool":
            refuse_another_targets_members(
                f"conversation route {self.route_name}", self, self.target_kind, shaped="turn", retry=self.retry
            )
        return self


class ApiConversationRouteCreate(_ConversationRouteFields):
    """An ``api`` route: answers by signed callback to ``callback_url`` when set, else by the poll door."""

    door: Literal["api:conversations-messages"]
    connection_id: None = None
    our_identity: None = None
    callback_url: Annotated[str, Field(pattern=HTTPS_CALLBACK_PATTERN), AfterValidator(_require_https_url)] | None = (
        None
    )


class ChannelConversationRouteCreate(_ConversationRouteFields):
    """A ``channel`` route: answers through its ``channel:<name>`` door at one account's address.

    On a channel with a connector the body names the account's connection in ``connection_id`` and
    the write takes ``our_identity`` from it; on any other the body gives ``our_identity``. Which
    of the two the channel takes is the write's check.
    """

    # The channel's door name, the connection the route answers through, and the medium address we
    # are texted at.
    door: Annotated[str, Field(pattern=CHANNEL_DOOR_PATTERN)]
    connection_id: Annotated[str, Field(pattern=NON_BLANK_PATTERN)] | None = None
    our_identity: Annotated[str, Field(pattern=NON_BLANK_PATTERN)] | None = None
    callback_url: None = None


def route_door_tag(value: object) -> ConversationDoorKind | None:
    """The discriminator tag of a route body or row: its door's kind (a dict's ``door`` key or a model's field)."""
    door = cast("dict[str, object]", value).get("door") if isinstance(value, dict) else getattr(value, "door", None)
    return conversation_door_kind(door) if isinstance(door, str) else None


#: The create/edit body of a conversation route, discriminated on its door's kind.
ConversationRouteCreate = Annotated[
    Annotated[ApiConversationRouteCreate, Tag("api")] | Annotated[ChannelConversationRouteCreate, Tag("channel")],
    Discriminator(route_door_tag, custom_error_type="conversation_door", custom_error_message=CONVERSATION_DOOR_RULE),
]


class ConversationRouteCreateBody(RootModel[ConversationRouteCreate]):
    """The published, validating form of a route create: ``.root`` is the door's variant."""


class ApiConversationRoute(ApiConversationRouteCreate, OwnedRecord):
    """The stored ``api`` routing row: the create shape plus its ownership fields and the server-derived ones.

    ``callback_secret`` (present only when the row declares a ``callback_url``) signs the
    delivery callback; it is excluded from export and re-minted per row on import, so
    callbacks signed with the pre-import secret no longer verify.
    ``runs_as_fingerprint`` is the bound key's per-mint identity, present where ``runs_as`` is:
    a turn matches it against the live key, so a revoke+remint of the same key fails closed.
    """

    ownership_kind: ClassVar[OwnedKind] = ROUTE_KIND

    callback_secret: str | None = None
    runs_as_fingerprint: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The bound key's per-mint identity the turn resolves against, derived "
            "server-side at create and never client-supplied, present where ``runs_as`` is."
        ),
    )


class ChannelConversationRoute(ChannelConversationRouteCreate, OwnedRecord):
    """The stored ``channel`` routing row: the create shape plus its ownership fields and its key's fingerprint.

    ``our_identity``, the medium address we are texted at, is always present, and is the account
    identity of ``connection_id`` where the row names one.
    """

    ownership_kind: ClassVar[OwnedKind] = ROUTE_KIND

    # Narrowing the field is sound: the model is frozen, which the type checker does not read.
    our_identity: Annotated[str, Field(pattern=NON_BLANK_PATTERN)]  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues]
    callback_secret: None = None
    runs_as_fingerprint: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The bound key's per-mint identity the turn resolves against, derived "
            "server-side at create and never client-supplied, present where ``runs_as`` is."
        ),
    )


#: The stored routing row the manager persists and backup restore validates, discriminated on its door's kind.
ConversationRoute = Annotated[
    Annotated[ApiConversationRoute, Tag("api")] | Annotated[ChannelConversationRoute, Tag("channel")],
    Discriminator(route_door_tag, custom_error_type="conversation_door", custom_error_message=CONVERSATION_DOOR_RULE),
]


class ConversationRouteBody(RootModel[ConversationRoute]):
    """The validating form of a stored route row: ``.root`` is the door's variant."""
