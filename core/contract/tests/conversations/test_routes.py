"""Tests for the conversation routing row: the door-discriminated create union and the stored
row — door-exclusive fields, the published patterns, tool exprs, overrides, locale, slug."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.conversations import (
    HTTPS_CALLBACK_PATTERN,
    ApiConversationRoute,
    ApiConversationRouteCreate,
    ChannelConversationRoute,
    ChannelConversationRouteCreate,
    ConversationRouteBody,
    ConversationRouteCreateBody,
    LocalizedReplyText,
    ReplyTexts,
    channel_door,
    conversation_door_kind,
    door_channel,
)
from tai42_contract.conversations.routes import _require_https_url  # pyright: ignore[reportPrivateUsage]


def _route_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "route_name": "chat-sms",
        "door": "channel:twilio",
        "target_kind": "agent",
        "target_name": "assistant",
        "runs_as": "svc-bridge",
        "our_identity": "+15550001111",
    }
    base.update(overrides)
    return base


def _api_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "route_name": "api-assistant",
        "door": "api:conversations-messages",
        "target_kind": "agent",
        "target_name": "assistant",
        "runs_as": "svc-bridge",
    }
    base.update(overrides)
    return base


def _create(body: dict[str, Any]) -> ApiConversationRouteCreate | ChannelConversationRouteCreate:
    return ConversationRouteCreateBody.model_validate(body).root


def _errors(caught: pytest.ExceptionInfo[ValidationError]) -> list[tuple[str, tuple[Any, ...]]]:
    return [(error["type"], error["loc"]) for error in caught.value.errors()]


def test_channel_route_round_trips_and_is_frozen():
    route = _create(_route_kwargs())
    assert isinstance(route, ChannelConversationRouteCreate)
    assert route.door == "channel:twilio"
    assert route.callback_url is None
    with pytest.raises(ValidationError):
        route.target_name = "changed"


def test_api_route_callback_is_optional_https_when_set_and_forbids_channel_fields():
    # A callback is OPTIONAL: a caller reading its answer back from the poll door declares
    # none, and the route is valid.
    no_callback = _create(_api_kwargs())
    assert isinstance(no_callback, ApiConversationRouteCreate)
    assert no_callback.callback_url is None
    assert no_callback.our_identity is None
    ok = _create(_api_kwargs(callback_url="https://host.example/hook"))
    assert ok.callback_url == "https://host.example/hook"
    # a declared callback must be https, with no credential-form authority
    for bad in ("http://host.example/hook", "https://user@evil.example/hook"):
        with pytest.raises(ValidationError) as caught:
            _create(_api_kwargs(callback_url=bad))
        assert _errors(caught) == [("string_pattern_mismatch", ("api", "callback_url"))]
    # an authority the pattern admits but urlsplit refuses (an unterminated IPv6 literal, an
    # empty hostname) is refused by the server-side check
    for residual in ("https://[::1/hook", "https://:443"):
        with pytest.raises(ValidationError, match="callback_url must be an absolute https URL with no userinfo"):
            _create(_api_kwargs(callback_url=residual))
    # api rows carry no our_identity
    with pytest.raises(ValidationError) as caught:
        _create(_api_kwargs(our_identity="+15550001111"))
    assert _errors(caught) == [("none_required", ("api", "our_identity"))]


def test_a_channel_route_body_names_a_connection_or_an_identity():
    by_connection = _create(_route_kwargs(our_identity=None, connection_id="c-1"))
    assert (by_connection.our_identity, by_connection.model_dump()["connection_id"]) == (None, "c-1")
    by_identity = _create(_route_kwargs())
    assert (by_identity.our_identity, by_identity.model_dump()["connection_id"]) == ("+15550001111", None)
    # an api row names no connection
    with pytest.raises(ValidationError) as caught:
        _create(_api_kwargs(connection_id="c-1"))
    assert _errors(caught) == [("none_required", ("api", "connection_id"))]


def test_both_doors_hold_the_same_fields_in_one_order():
    assert list(ApiConversationRouteCreate.model_fields) == list(ChannelConversationRouteCreate.model_fields)


def test_a_stored_channel_row_always_holds_its_identity():
    owned = {**_route_kwargs(connection_id="c-1"), "owner": "alice", "runs_as_fingerprint": "fp"}
    stored = ConversationRouteBody.model_validate(owned).root
    assert isinstance(stored, ChannelConversationRoute)
    assert (stored.connection_id, stored.our_identity) == ("c-1", "+15550001111")
    with pytest.raises(ValidationError) as caught:
        ConversationRouteBody.model_validate({**owned, "our_identity": None})
    assert _errors(caught) == [("string_type", ("channel", "our_identity"))]


@pytest.mark.parametrize("field", ["our_identity", "connection_id"])
def test_a_channel_route_refuses_a_blank_name_of_its_account(field: str):
    with pytest.raises(ValidationError) as caught:
        _create(_route_kwargs(**{field: " \t"}))
    assert _errors(caught) == [("string_pattern_mismatch", ("channel", field))]


def test_a_channel_route_forbids_a_callback():
    with pytest.raises(ValidationError) as caught:
        _create(_route_kwargs(callback_url="https://host.example/hook"))
    assert _errors(caught) == [("none_required", ("channel", "callback_url"))]


@pytest.mark.parametrize("door", ["email", "api", "channel", "channel:", "channel: ", "api:sessions", "hook"])
def test_a_door_of_neither_kind_is_refused_by_the_discriminator(door: str):
    with pytest.raises(ValidationError) as caught:
        _create(_route_kwargs(door=door))
    assert _errors(caught) == [("conversation_door", ())]


def test_the_door_kind_predicate_and_the_channel_reader():
    assert conversation_door_kind("api:conversations-messages") == "api"
    assert conversation_door_kind("channel:twilio") == "channel"
    for other in ("api", "channel", "channel:", "channel:a:b", "api:conversations", "mcp"):
        assert conversation_door_kind(other) is None
    assert channel_door("twilio") == "channel:twilio"
    assert door_channel("channel:twilio") == "twilio"
    assert door_channel("api:conversations-messages") is None
    assert door_channel("channel:a:b") is None


_DOOR_EXPR_FIELDS = ("start_expr", "cancel_expr", "resume_expr", "extras_expr", "reply_expr")


def test_tool_target_carries_optional_exprs():
    from tai42_contract.template import TemplatedText

    route = _create(
        _route_kwargs(
            target_kind="tool",
            target_name="echo",
            start_expr={"content": "{message: .message}"},
            cancel_expr={"content": "$parked | map(.id)"},
            resume_expr={"content": "null"},
            extras_expr={"content": "{k: 1}"},
            reply_expr={"content": ".x"},
        )
    )
    assert route.target_kind == "tool"
    assert route.start_expr == TemplatedText(content="{message: .message}")
    assert route.cancel_expr == TemplatedText(content="$parked | map(.id)")
    assert route.extras_expr == TemplatedText(content="{k: 1}")
    assert route.reply_expr == TemplatedText(content=".x")


def test_tool_target_carries_exprs_by_id():
    from tai42_contract.template import TemplatedText

    route = _create(
        _route_kwargs(
            target_kind="tool",
            target_name="echo",
            start_expr={"id": "route-start", "kwargs": {"k": "v"}},
            reply_expr={"id": "route-reply"},
        )
    )
    assert route.start_expr == TemplatedText(id="route-start", kwargs={"k": "v"})
    assert route.reply_expr == TemplatedText(id="route-reply")


_SESSION_TARGETS = [("agent", "an agent"), ("session", "a session")]
_TOOL_TARGET_ONLY_FIELDS = ("cancel_expr", "resume_expr", "extras_expr")


@pytest.mark.parametrize("field", _TOOL_TARGET_ONLY_FIELDS)
@pytest.mark.parametrize(("target_kind", "noun"), _SESSION_TARGETS)
def test_a_target_that_is_no_tool_refuses_each_tool_target_only_program(target_kind: str, noun: str, field: str):
    for kwargs, name in ((_route_kwargs, "chat-sms"), (_api_kwargs, "api-assistant")):
        with pytest.raises(ValidationError) as caught:
            _create(kwargs(target_kind=target_kind, **{field: {"content": "."}}))
        assert [error["msg"] for error in caught.value.errors()] == [
            f"Value error, conversation route {name} targets {noun}; {field} can only shape a tool target's turn"
        ]


def test_the_program_refusal_names_every_refused_program_set_in_field_order():
    with pytest.raises(ValidationError) as caught:
        _create(
            _route_kwargs(
                extras_expr={"content": "{}"},
                start_expr={"id": "route-start"},
                cancel_expr={"content": "null"},
                reply_expr={"content": ".text"},
            )
        )
    assert [error["msg"] for error in caught.value.errors()] == [
        "Value error, conversation route chat-sms targets an agent; "
        "cancel_expr and extras_expr can only shape a tool target's turn"
    ]


@pytest.mark.parametrize(("target_kind", "noun"), _SESSION_TARGETS)
def test_a_stored_row_whose_target_is_no_tool_refuses_a_tool_target_only_program(target_kind: str, noun: str):
    row = _route_kwargs(target_kind=target_kind, owner="alice", runs_as_fingerprint="fp")
    assert ConversationRouteBody.model_validate(row).root.start_expr is None
    with pytest.raises(ValidationError, match=f"targets {noun}; resume_expr can only shape a tool target's turn"):
        ConversationRouteBody.model_validate({**row, "resume_expr": {"content": "null"}})


@pytest.mark.parametrize("target_kind", ["agent", "session"])
def test_a_target_that_is_no_tool_carries_no_program(target_kind: str):
    route = _create(_route_kwargs(target_kind=target_kind))
    assert [getattr(route, field) for field in _DOOR_EXPR_FIELDS] == [None] * len(_DOOR_EXPR_FIELDS)


@pytest.mark.parametrize("target_kind", ["agent", "session"])
def test_a_target_that_is_no_tool_takes_a_start_and_a_reply_program(target_kind: str):
    from tai42_contract.template import TemplatedText

    for kwargs in (_route_kwargs, _api_kwargs):
        route = _create(
            kwargs(
                target_kind=target_kind,
                start_expr={"content": "{text: .message, attachments: [], unseen: .turn.lines}"},
                reply_expr={"id": "route-reply"},
            )
        )
        assert route.start_expr == TemplatedText(content="{text: .message, attachments: [], unseen: .turn.lines}")
        assert route.reply_expr == TemplatedText(id="route-reply")


@pytest.mark.parametrize("target_kind", ["agent", "session"])
def test_a_stored_row_whose_target_is_no_tool_keeps_its_start_and_reply_programs(target_kind: str):
    row = _route_kwargs(target_kind=target_kind, owner="alice", runs_as_fingerprint="fp")
    stored = ConversationRouteBody.model_validate(
        {**row, "start_expr": {"content": ".message"}, "reply_expr": {"content": ".text"}}
    ).root
    assert stored.start_expr is not None
    assert stored.reply_expr is not None


@pytest.mark.parametrize("field", _DOOR_EXPR_FIELDS)
def test_route_exprs_carry_the_jq_expression_annotation(field: str):
    # Each door jq (and the reply_expr) is a jq-typed templated text, so each declares itself in the
    # generated JSON schema under the shared ``x-tai42-expression`` vendor key (language jq) for a
    # schema-driven UI to auto-render the jq editor.
    from tai42_contract.template import EXPRESSION_ANNOTATION_KEY

    prop = ChannelConversationRouteCreate.model_json_schema()["properties"][field]
    annotation = prop[EXPRESSION_ANNOTATION_KEY]
    assert annotation["language"] == "jq"
    assert annotation["label"]


def test_start_expr_catalogue_documents_the_route_key():
    # The start_expr input catalogue documents ``route`` — the name of the conversation route the
    # turn entered through — so a schema-driven UI offers it and a tool bound to several routes can
    # tell them apart. It sits right after ``channel`` in the key order.
    from tai42_contract.template import EXPRESSION_ANNOTATION_KEY

    prop = ChannelConversationRouteCreate.model_json_schema()["properties"]["start_expr"]
    keys = prop[EXPRESSION_ANNOTATION_KEY]["keys"]
    names = [entry["name"] for entry in keys]
    assert "route" in names
    assert names[names.index("channel") + 1] == "route"
    route_entry = next(entry for entry in keys if entry["name"] == "route")
    assert route_entry["gloss"] == "the name of the conversation route the turn entered through"


def test_start_expr_catalogue_documents_the_reply_to_key():
    from tai42_contract.template import EXPRESSION_ANNOTATION_KEY

    prop = ChannelConversationRouteCreate.model_json_schema()["properties"]["start_expr"]
    entries = {entry["name"]: entry["gloss"] for entry in prop[EXPRESSION_ANNOTATION_KEY]["keys"]}
    assert entries["reply_to"] == (
        "the earlier message this one replies to, {message_id, status, text}; present only when the inbound quoted one"
    )
    assert "reply_to" in entries["messages"]


def test_route_expr_annotation_keeps_the_none_default_additive():
    # CRITICAL api-gate trap: the annotation must ride ``Annotated`` so the attribute default
    # stays the ``None`` literal — a ``Field(default=None, ...)`` redeclaration is flagged as a
    # breaking change by the griffe api-gate. The field stays optional-defaulting-None and the
    # annotation adds ONLY the vendor key to a plain declaration.
    from tai42_contract.template import EXPRESSION_ANNOTATION_KEY

    route = _create(_route_kwargs(target_kind="tool", target_name="echo"))
    assert route.start_expr is None
    assert route.reply_expr is None

    schema = ChannelConversationRouteCreate.model_json_schema()
    for field in _DOOR_EXPR_FIELDS:
        prop = dict(schema["properties"][field])
        prop.pop(EXPRESSION_ANNOTATION_KEY)
        # Once the vendor key is removed, the schema is a plain nullable templated text
        # defaulting None: the annotation added ONLY its key and left nullability + the None
        # default intact.
        assert prop["default"] is None
        assert prop["anyOf"] == [{"$ref": "#/$defs/TemplatedText"}, {"type": "null"}]


def test_turns_per_hour_override_defaults_to_none_and_must_be_positive():

    # Absent by default: the route runs at the global per-address cap.
    assert _create(_route_kwargs()).turns_per_hour_override is None
    # A positive per-hour override is accepted and preserved.
    assert _create(_route_kwargs(turns_per_hour_override=250)).turns_per_hour_override == 250
    # Non-positive rates are refused.
    for bad in (0, -5):
        with pytest.raises(ValidationError):
            _create(_route_kwargs(turns_per_hour_override=bad))


_OWN_SETTINGS = (
    "answer_retention_ttl_seconds",
    "sync_wait_max_seconds",
    "working_signal_max_seconds",
    "max_outbound_chunks",
    "pair_code_ttl_seconds",
    "owed_greeting_ttl_seconds",
)


@pytest.mark.parametrize("door", [{}, {"door": "api:conversations-messages", "our_identity": None}])
@pytest.mark.parametrize("name", _OWN_SETTINGS)
def test_a_route_may_set_its_own_value_of_each_setting_on_either_door(name: str, door: dict[str, Any]):
    assert getattr(_create(_route_kwargs(**door)), name) is None
    assert getattr(_create(_route_kwargs(**door, **{name: 7})), name) == 7
    with pytest.raises(ValidationError):
        _create(_route_kwargs(**door, **{name: -1}))


def test_only_the_working_signal_takes_zero():
    assert _create(_route_kwargs(working_signal_max_seconds=0)).working_signal_max_seconds == 0
    for name in set(_OWN_SETTINGS) - {"working_signal_max_seconds"}:
        with pytest.raises(ValidationError):
            _create(_route_kwargs(**{name: 0}))


_REPLY_MEMBERS = (
    "error",
    "unavailable",
    "slow_down",
    "pairing_linked",
    "pairing_unlinked",
    "pairing_not_linked",
    "pairing_code_invalid",
    "pairing_code_own_conversation",
    "pairing_code",
    "pairing_link_unavailable",
    "pairing_unlink_unavailable",
    "rejected_unsupported_type",
    "rejected_too_large",
    "rejected_could_not_receive",
    "rejected_unreadable",
    "rejected_choice_unavailable",
)


def test_reply_texts_names_every_fixed_reply_member():
    assert tuple(ReplyTexts.model_fields) == _REPLY_MEMBERS


@pytest.mark.parametrize("member", _REPLY_MEMBERS)
def test_reply_texts_admits_each_member_alone(member: str):
    text = "Tu código es {pairing_code}" if member == "pairing_code" else "Lo sentimos, algo salió mal."
    texts = ReplyTexts.model_validate({member: {"es": text}})
    assert getattr(texts, member) == LocalizedReplyText({"es": text})
    assert all(getattr(texts, other) is None for other in _REPLY_MEMBERS if other != member)


@pytest.mark.parametrize("member", _REPLY_MEMBERS)
@pytest.mark.parametrize("bad", ["", "   ", "x" * 2001, 5])
def test_reply_texts_refuses_a_blank_over_long_or_non_string_member(member: str, bad: object):
    with pytest.raises(ValidationError):
        ReplyTexts.model_validate({member: {"en": "{pairing_code}", "es": bad}})


@pytest.mark.parametrize("member", _REPLY_MEMBERS)
def test_reply_texts_refuses_a_member_that_is_no_map_of_languages(member: str):
    with pytest.raises(ValidationError) as caught:
        ReplyTexts.model_validate({member: "{pairing_code}"})
    assert _errors(caught) == [("dict_type", (member,))]
    with pytest.raises(ValidationError) as caught:
        ReplyTexts.model_validate({member: {}})
    assert _errors(caught) == [("too_short", (member,))]


def test_reply_texts_admits_a_member_at_the_bound():
    assert ReplyTexts.model_validate({"error": {"en": "x" * 2000}}).text("error", ("en",)) == "x" * 2000


def test_reply_texts_stores_each_language_in_its_canonical_spelling():
    texts = ReplyTexts.model_validate({"error": {"pt-br": "Desculpe.", "DE": "Entschuldigung."}})
    assert texts.model_dump(exclude_none=True) == {"error": {"pt-BR": "Desculpe.", "de": "Entschuldigung."}}


def test_reply_texts_refuses_a_malformed_language_and_two_spellings_of_one():
    with pytest.raises(ValidationError, match="not a well-formed BCP 47 language tag"):
        ReplyTexts.model_validate({"error": {"not a locale": "Sorry."}})
    with pytest.raises(ValidationError, match="two texts are given for the language 'de'"):
        ReplyTexts.model_validate({"error": {"de": "Entschuldigung.", "DE": "Verzeihung."}})


def test_reply_texts_text_is_the_first_language_the_member_holds():
    texts = ReplyTexts.model_validate({"error": {"de": "Entschuldigung.", "fr": "Désolé."}})
    assert texts.text("error", ("de-CH", "de", "fr")) == "Entschuldigung."
    assert texts.text("error", ("fr", "de")) == "Désolé."
    assert texts.text("error", ("it",)) is None
    assert texts.text("error", ()) is None
    assert texts.text("slow_down", ("de",)) is None
    with pytest.raises(KeyError):
        texts.text("slowdown", ("de",))


def test_reply_texts_refuses_an_unknown_key_and_an_empty_catalogue():
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ReplyTexts.model_validate({"bogus": "hello"})
    with pytest.raises(ValidationError, match="reply_texts must set at least one member"):
        ReplyTexts.model_validate({})


def test_reply_texts_draws_a_brace_in_a_literal_member_as_written():
    assert (
        ReplyTexts.model_validate({"error": {"en": "Oops {not a token}"}}).text("error", ("en",))
        == "Oops {not a token}"
    )


@pytest.mark.parametrize(
    "template",
    ["Code: {pairing_code}", "Code {pairing_code}, valid until {expires_at}", "{{literal}} {pairing_code}"],
)
def test_reply_texts_pairing_code_admits_its_two_fields(template: str):
    assert ReplyTexts.model_validate({"pairing_code": {"en": template}}).text("pairing_code", ("en",)) == template


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ("Valid until {expires_at}", "reply_texts.pairing_code must contain the {pairing_code} field"),
        ("Code {pairing_code} {who}", "reply_texts.pairing_code may reference only"),
        ("Code {pairing_code!r}", "reply_texts.pairing_code may reference only"),
        ("Code {pairing_code:>10}", "reply_texts.pairing_code may reference only"),
        ("Code {} {pairing_code}", "reply_texts.pairing_code may reference only"),
        ("Code {pairing_code", "reply_texts.pairing_code is not a valid template"),
    ],
)
def test_reply_texts_pairing_code_refuses_a_bad_template(template: str, message: str):
    with pytest.raises(ValidationError, match=re.escape(message)):
        ReplyTexts.model_validate({"pairing_code": {"en": "Code: {pairing_code}", "es": template}})


def test_a_route_carries_no_reply_texts_by_default_and_round_trips_a_catalogue():
    assert _create(_route_kwargs()).reply_texts is None
    for kwargs in (_route_kwargs, _api_kwargs):
        catalogue = {"error": {"es": "Lo sentimos."}, "slow_down": {"es": "Más despacio."}}
        route = _create(kwargs(reply_texts=catalogue))
        assert route.reply_texts == ReplyTexts.model_validate(catalogue)
        assert _create(route.model_dump()).reply_texts == route.reply_texts
    with pytest.raises(ValidationError):
        _create(_route_kwargs(reply_texts={}))


def test_route_locale_defaults_to_none_round_trips_and_canonicalizes():

    # Absent by default: the route declares no default language.
    assert _create(_route_kwargs()).locale is None
    # A supplied tag is stored through the one locale seam, canonicalized like every carrier.
    assert _create(_route_kwargs(locale="he-il")).locale == "he-IL"
    # It round-trips onto the stored row and survives a JSON persist cycle unchanged.
    stored = ConversationRouteBody.model_validate(
        {**_route_kwargs(locale="fr"), "owner": "alice", "runs_as_fingerprint": "fp"}
    ).root
    assert stored.locale == "fr"
    assert ConversationRouteBody.model_validate_json(stored.model_dump_json()).root.locale == "fr"


def test_route_locale_rejects_a_malformed_tag_loudly():

    # A malformed tag is rejected at the boundary — never silently dropped or guessed.
    with pytest.raises(ValidationError):
        _create(_route_kwargs(locale="not a locale"))


def test_channel_route_rejects_a_colon_in_the_channel_name():

    # The channel name prefixes the dedupe/outbound-index keys; a ``:`` in it would let
    # one (channel, provider id) pair read another's entry.
    with pytest.raises(ValidationError) as caught:
        _create(_route_kwargs(door="channel:twi:lio"))
    assert _errors(caught) == [("conversation_door", ())]


@pytest.mark.parametrize("bad", ["Relay", "relay sms", "relay:sms", "relay/sms", "", "café"])
def test_route_name_rejects_non_slug(bad: str):

    with pytest.raises(ValidationError) as caught:
        _create(_route_kwargs(route_name=bad))
    assert _errors(caught) == [("string_pattern_mismatch", ("channel", "route_name"))]


def test_stored_route_adds_the_ownership_fields_and_the_two_server_derived_fields():
    stored = ConversationRouteBody.model_validate(
        {**_route_kwargs(), "owner": "alice", "runs_as_fingerprint": "fp-abc"}
    ).root
    assert isinstance(stored, ChannelConversationRoute)
    assert stored.runs_as_fingerprint == "fp-abc"
    assert stored.callback_secret is None
    assert stored.owner == "alice"
    assert stored.visibility == "private"
    assert stored.enabled is True
    # each stored variant is its create variant plus the ownership fields and the two derived fields
    for stored_cls, create_cls in (
        (ApiConversationRoute, ApiConversationRouteCreate),
        (ChannelConversationRoute, ChannelConversationRouteCreate),
    ):
        assert set(stored_cls.model_fields) - set(create_cls.model_fields) == {
            "owner",
            "visibility",
            "enabled",
            "shared_with",
            "transferred_by",
            "transferred_at",
            "callback_secret",
            "runs_as_fingerprint",
        }
    # a stored row names its owner
    with pytest.raises(ValidationError, match="has no owner"):
        ConversationRouteBody.model_validate({**_route_kwargs(), "runs_as_fingerprint": "fp"})
    # the fingerprint is present exactly where the key is
    owned = {**_route_kwargs(), "owner": "alice"}
    with pytest.raises(ValidationError, match="present exactly where runs_as is"):
        ConversationRouteBody.model_validate(owned)
    with pytest.raises(ValidationError, match="present exactly where runs_as is"):
        ConversationRouteBody.model_validate({**owned, "runs_as": None, "runs_as_fingerprint": "fp"})
    keyless = ConversationRouteBody.model_validate({**owned, "runs_as": None}).root
    assert keyless.runs_as is None
    assert keyless.runs_as_fingerprint is None
    # a channel row never carries a callback secret
    with pytest.raises(ValidationError):
        ConversationRouteBody.model_validate({**owned, "runs_as_fingerprint": "fp", "callback_secret": "s3cret"})


# The stored JSON of one row per door, as the manager persists and backup exports it.
_STORED_API_ROW = (
    '{"cancel_expr":null,"resume_expr":null,"start_expr":null,"extras_expr":null,"route_name":"relay-api",'
    '"door":"api:conversations-messages","target_kind":"tool","target_name":"echo","reply_expr":null,'
    '"retry":"never","initial_mode":"agent","runs_as":"svc","connection_id":null,"our_identity":null,"callback_url":"https://host.example/hook",'
    '"answer_retention_ttl_seconds":86400,"sync_wait_max_seconds":30,"working_signal_max_seconds":0.0,'
    '"max_outbound_chunks":3,"pair_code_ttl_seconds":600,"owed_greeting_ttl_seconds":3600,'
    '"turns_per_hour_override":5,"reply_texts":null,"locale":"fr","overlap":{"running":"continue",'
    '"deliver":"one","settle_seconds":0},"callback_secret":"s3cret",'
    '"owner":"alice","visibility":"private","enabled":true,"shared_with":null,'
    '"transferred_by":null,"transferred_at":null,'
    '"runs_as_fingerprint":"fp-1"}'
)
_STORED_CHANNEL_ROW = (
    '{"cancel_expr":null,"resume_expr":null,"start_expr":{"content":".message"},"extras_expr":null,'
    '"route_name":"relay-sms","door":"channel:twilio","target_kind":"tool","target_name":"echo",'
    '"reply_expr":null,"retry":"never","initial_mode":"agent","runs_as":"svc",'
    '"connection_id":null,"our_identity":"+15550001111","callback_url":null,"turns_per_hour_override":null,'
    '"answer_retention_ttl_seconds":null,"sync_wait_max_seconds":null,"working_signal_max_seconds":null,'
    '"max_outbound_chunks":null,"pair_code_ttl_seconds":null,"owed_greeting_ttl_seconds":null,'
    '"reply_texts":{"error":{"en":"sorry"},"unavailable":null,"slow_down":null,"pairing_linked":null,"pairing_unlinked":null,'
    '"pairing_not_linked":null,"pairing_code_invalid":null,'
    '"pairing_code_own_conversation":null,"pairing_code":null,'
    '"pairing_link_unavailable":null,"pairing_unlink_unavailable":null,'
    '"rejected_unsupported_type":null,"rejected_too_large":null,"rejected_could_not_receive":null,'
    '"rejected_unreadable":null,"rejected_choice_unavailable":null},'
    '"locale":null,"overlap":{"running":"continue","deliver":"one",'
    '"settle_seconds":0},"callback_secret":null,'
    '"owner":"alice","visibility":"private","enabled":true,"shared_with":null,'
    '"transferred_by":null,"transferred_at":null,'
    '"runs_as_fingerprint":"fp-2"}'
)


@pytest.mark.parametrize(
    ("stored", "variant"),
    [(_STORED_API_ROW, ApiConversationRoute), (_STORED_CHANNEL_ROW, ChannelConversationRoute)],
)
def test_a_stored_row_of_either_door_round_trips_unchanged(stored: str, variant: type) -> None:
    # The same fields with the same values: an existing row reads into its door's variant and
    # writes back as the same JSON object.
    row = ConversationRouteBody.model_validate_json(stored).root
    assert isinstance(row, variant)
    assert json.loads(row.model_dump_json()) == json.loads(stored)


# -- the exported schema -------------------------------------------------------


def _create_document() -> dict[str, Any]:
    return ConversationRouteCreateBody.model_json_schema(ref_template="#/$defs/{model}")


def test_the_create_document_is_a_union_of_the_two_door_kinds():
    document = _create_document()
    assert document["oneOf"] == [
        {"$ref": "#/$defs/ApiConversationRouteCreate"},
        {"$ref": "#/$defs/ChannelConversationRouteCreate"},
    ]


def test_each_variant_publishes_its_door_rules():
    defs = _create_document()["$defs"]
    api, channel = defs["ApiConversationRouteCreate"], defs["ChannelConversationRouteCreate"]
    for variant in (api, channel):
        assert variant["properties"]["route_name"]["pattern"] == "^[a-z0-9-]+$"
        assert variant["properties"]["reply_texts"]["anyOf"][0] == {"$ref": "#/$defs/ReplyTexts"}
    assert defs["ReplyTexts"]["properties"]["error"]["anyOf"][0] == {"$ref": "#/$defs/LocalizedReplyText"}
    localized = defs["LocalizedReplyText"]
    assert localized["minProperties"] == 1
    assert localized["additionalProperties"] == {
        "maxLength": 2000,
        "minLength": 1,
        "pattern": "\\S",
        "type": "string",
    }
    assert api["properties"]["door"]["const"] == "api:conversations-messages"
    assert channel["properties"]["door"]["pattern"] == "^channel:[^:]*[^:\\s][^:]*$"
    assert api["properties"]["our_identity"]["type"] == "null"
    assert api["properties"]["callback_url"]["anyOf"][0] == {"pattern": HTTPS_CALLBACK_PATTERN, "type": "string"}
    assert channel["properties"]["callback_url"]["type"] == "null"
    for account in ("connection_id", "our_identity"):
        assert channel["properties"][account]["anyOf"][0] == {"pattern": "\\S", "type": "string"}
    assert "door" in channel["required"]
    assert not {"connection_id", "our_identity"} & set(channel["required"])
    assert "door" in api["required"]
    assert api["properties"]["connection_id"]["type"] == "null"
    assert not {"connection_id", "our_identity", "callback_url"} & set(api["required"])


def test_the_stored_document_is_a_union_of_the_two_door_kinds():
    document = ConversationRouteBody.model_json_schema(ref_template="#/$defs/{model}")
    assert document["oneOf"] == [
        {"$ref": "#/$defs/ApiConversationRoute"},
        {"$ref": "#/$defs/ChannelConversationRoute"},
    ]


def _server_accepts(value: str) -> bool:
    try:
        _require_https_url(value)
    except ValueError:
        return False
    return True


@pytest.mark.parametrize(
    "value",
    [
        "https://h",
        "https://user@h",
        "https://h/p@x",
        "https://",
        "https://:443",
        "https://h:99999",
        "https://[::1",
        "HTTPS://h",
        "https://h?x",
        "https://u:p@h/x",
        "https://h#f",
        "https://h x",
        "https://h:8443/cb?x=1",
        "http://h",
        "ftp://h",
        "/relative",
        " https://h",
        "\x01https://h",
        "ht\ttps://h",
        "https:/\t/h",
        "https://h/\npath",
    ],
)
def test_the_published_callback_pattern_never_refuses_what_the_server_accepts(value: str):
    if _server_accepts(value):
        assert re.search(HTTPS_CALLBACK_PATTERN, value), value


@pytest.mark.parametrize("value", [" https://h", "\x01https://h", "ht\ttps://h", "https:/\t/h", "https://h/\npath"])
def test_the_server_refuses_a_callback_url_that_urlsplit_would_silently_clean(value: str):
    with pytest.raises(ValueError, match="callback_url must be an absolute https URL with no userinfo"):
        _require_https_url(value)
