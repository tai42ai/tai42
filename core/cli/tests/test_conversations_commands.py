"""The operator-send and mode CLI commands, exercised against a fake ``/api/*`` server: each
shapes its request to the door it @covers and renders the result.
"""

from __future__ import annotations

import json

import httpx
import pytest

from .remote_harness import data_response, error_response, printed_examples, run_cli, visible


def test_create_carries_the_initial_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/conversations/chat"
        body = json.loads(request.content)
        assert body["initial_mode"] == "manual"
        return data_response({"created": True, "route_name": "chat", "route": {}, "callback_secret": None})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "api:conversations-messages",
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--callback-url",
            "https://cb.example/x",
            "--initial-mode",
            "manual",
        ],
    )
    assert result.exit_code == 0, result.output


def test_send_posts_thread_message(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/conversations/chat/thread/messages"
        body = json.loads(request.content)
        assert body == {"thread_id": "bridge:chat:+1", "text": "on it"}
        return data_response({"message_id": "m1", "thread_id": "bridge:chat:+1"})

    result = run_cli(monkeypatch, handler, ["conversations", "send", "chat", "bridge:chat:+1", "--text", "on it"])
    assert result.exit_code == 0, result.output
    assert "m1" in result.output


def test_send_passes_the_optional_address(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body == {"thread_id": "bridge:@person:p1", "text": "hi", "address": "+2000"}
        return data_response({"message_id": "m2", "thread_id": "bridge:@person:p1"})

    result = run_cli(
        monkeypatch,
        handler,
        ["conversations", "send", "chat", "bridge:@person:p1", "--text", "hi", "--address", "+2000"],
    )
    assert result.exit_code == 0, result.output


def test_send_surfaces_a_server_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response("thread_id 'x' is not a thread of route 'chat'", 400)

    result = run_cli(monkeypatch, handler, ["conversations", "send", "chat", "x", "--text", "hi"])
    assert result.exit_code != 0
    assert "not a thread of route" in visible(result.output)


def test_mode_get_reads_the_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/conversations/chat/thread/mode"
        assert request.url.params["thread_id"] == "bridge:chat:+1"
        return data_response({"thread_id": "bridge:chat:+1", "mode": "manual", "source": "thread"})

    result = run_cli(monkeypatch, handler, ["conversations", "mode-get", "chat", "bridge:chat:+1"])
    assert result.exit_code == 0, result.output
    assert "manual" in result.output


def test_mode_set_puts_the_override(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/api/conversations/chat/thread/mode"
        body = json.loads(request.content)
        assert body == {"thread_id": "bridge:chat:+1", "mode": "manual"}
        return data_response(
            {"route_name": "chat", "thread_id": "bridge:chat:+1", "mode": "manual", "source": "thread"}
        )

    result = run_cli(monkeypatch, handler, ["conversations", "mode-set", "chat", "bridge:chat:+1", "manual"])
    assert result.exit_code == 0, result.output
    assert "manual" in result.output


def test_conversations_list(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/conversations"
        return data_response({"items": [{"route_name": "chat"}]})

    result = run_cli(monkeypatch, handler, ["conversations", "list"])
    assert result.exit_code == 0, result.output
    assert "chat" in result.output


def test_conversations_get(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/conversations/chat"
        return data_response({"route_name": "chat"})

    result = run_cli(monkeypatch, handler, ["conversations", "get", "chat"])
    assert result.exit_code == 0, result.output


def test_conversations_create_builds_full_body(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/api/conversations/chat"
        body = json.loads(request.content)
        assert body["door"] == "channel:twilio"
        assert body["target_name"] == "relay"
        assert body["our_identity"] == "+15550001111"
        return data_response({"created": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "channel:twilio",
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--identity",
            "+15550001111",
        ],
    )
    assert result.exit_code == 0, result.output


def test_conversations_create_sends_the_connection_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["connection_id"] == "conn-1"
        assert "our_identity" not in body
        return data_response({"created": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "channel:chat-line",
            "--target-name",
            "relay",
            "--connection",
            "conn-1",
        ],
    )
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    ("options", "sent"),
    [
        (["--target-kind", "tool", "--retry", "not_known"], {"retry": "not_known"}),
        (["--target-kind", "agent", "--retry", "never"], {"retry": "never"}),
        (["--target-kind", "tool"], {}),
    ],
    ids=["given", "left-to-the-server-to-refuse", "not-given"],
)
def test_conversations_create_sends_the_retry_choice_where_it_is_given(
    monkeypatch: pytest.MonkeyPatch, options: list[str], sent: dict[str, str]
) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return data_response({"created": True})

    route = ["conversations", "create", "chat", "--door", "api:conversations-messages", "--target-name", "relay"]
    result = run_cli(monkeypatch, handler, [*route, *options])
    assert result.exit_code == 0, result.output
    assert {name: value for name, value in bodies[0].items() if name == "retry"} == sent


def test_conversations_list_shows_the_connection_beside_the_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        item = {"route_name": "chat", "connection_id": "conn-1", "our_identity": "+15550001111"}
        return data_response({"items": [item], "total": 1, "unreadable": 0})

    result = run_cli(monkeypatch, handler, ["conversations", "list"])
    assert result.exit_code == 0, result.output
    header = result.output.splitlines()[0].split()
    assert header[header.index("connection_id") + 1] == "our_identity"
    assert "conn-1" in result.output


def test_conversations_create_with_tool_target_maps_exprs(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["start_expr"] == {"content": ".text"}
        assert body["cancel_expr"] == {"content": "$parked | map(.id)"}
        assert body["resume_expr"] == {"content": "null"}
        assert body["extras_expr"] == {"content": "{warm_start: .text}"}
        assert body["reply_expr"] == {"content": ".result"}
        assert body["callback_url"] == "https://cb.example"
        return data_response({"created": False})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "api:conversations-messages",
            "--target-name",
            "echo",
            "--runs-as",
            "svc",
            "--target-kind",
            "tool",
            "--start-expr",
            ".text",
            "--cancel-expr",
            "$parked | map(.id)",
            "--resume-expr",
            "null",
            "--extras-expr",
            "{warm_start: .text}",
            "--reply-expr",
            ".result",
            "--callback-url",
            "https://cb.example",
        ],
    )
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("kind", ["agent", "session"])
def test_conversations_create_sends_the_start_and_reply_programs_of_an_agent_and_a_session_target(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return data_response({"created": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "api:conversations-messages",
            "--target-kind",
            kind,
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--callback-url",
            "https://cb.example",
            "--start-expr",
            "{text: .text}",
            "--reply-expr",
            ".text",
        ],
    )
    assert result.exit_code == 0, result.output
    (body,) = bodies
    assert (body["target_kind"], body["target_name"]) == (kind, "relay")
    assert body["start_expr"] == {"content": "{text: .text}"}
    assert body["reply_expr"] == {"content": ".text"}


def test_conversations_create_sets_turns_per_hour_override(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["turns_per_hour_override"] == 6000
        return data_response({"created": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "channel:twilio",
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--identity",
            "+15550001111",
            "--turns-per-hour-override",
            "6000",
        ],
    )
    assert result.exit_code == 0, result.output


def test_conversations_create_omits_turns_per_hour_override_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "turns_per_hour_override" not in body
        return data_response({"created": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "channel:twilio",
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--identity",
            "+15550001111",
        ],
    )
    assert result.exit_code == 0, result.output


_CHANNEL_ROUTE_ARGS = [
    "conversations",
    "create",
    "chat",
    "--door",
    "channel:twilio",
    "--target-name",
    "relay",
    "--runs-as",
    "svc",
    "--identity",
    "+15550001111",
]


_OWN_SETTINGS = [
    ("--answer-retention-ttl-seconds", "answer_retention_ttl_seconds", 86400),
    ("--sync-wait-max-seconds", "sync_wait_max_seconds", 20),
    ("--working-signal-max-seconds", "working_signal_max_seconds", 0),
    ("--max-outbound-chunks", "max_outbound_chunks", 3),
    ("--pair-code-ttl-seconds", "pair_code_ttl_seconds", 120),
    ("--owed-greeting-ttl-seconds", "owed_greeting_ttl_seconds", 600),
]


@pytest.mark.parametrize("given", [[], *([own] for own in _OWN_SETTINGS), _OWN_SETTINGS])
def test_conversations_create_sends_only_the_route_s_own_settings_given(
    monkeypatch: pytest.MonkeyPatch, given: list[tuple[str, str, int]]
) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return data_response({"created": True})

    options = [word for flag, _, value in given for word in (flag, str(value))]
    result = run_cli(monkeypatch, handler, [*_CHANNEL_ROUTE_ARGS, *options])
    assert result.exit_code == 0, result.output
    (body,) = bodies
    names = {name for _, name, _ in _OWN_SETTINGS}
    assert {name: value for name, value in body.items() if name in names} == {name: value for _, name, value in given}


@pytest.mark.parametrize(
    ("options", "sent"),
    [
        (
            ["--convert", "application/pdf:text/plain", "--convert", "text/csv:image/png"],
            {
                "conversions": [
                    {"from_format": "application/pdf", "to_format": "text/plain"},
                    {"from_format": "text/csv", "to_format": "image/png"},
                ]
            },
        ),
        ([], {}),
    ],
    ids=["given", "not-given"],
)
def test_conversations_create_sends_the_conversion_lines_where_they_are_given(
    monkeypatch: pytest.MonkeyPatch, options: list[str], sent: dict[str, list[dict[str, str]]]
) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return data_response({"created": True})

    result = run_cli(monkeypatch, handler, [*_CHANNEL_ROUTE_ARGS, *options])
    assert result.exit_code == 0, result.output
    (body,) = bodies
    assert {name: value for name, value in body.items() if name == "conversions"} == sent


def test_conversations_create_refuses_a_convert_of_another_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - the usage error exits before any call
        raise AssertionError("a usage error must not reach the server")

    result = run_cli(monkeypatch, handler, [*_CHANNEL_ROUTE_ARGS, "--convert", "application/pdf"])
    assert result.exit_code == 2
    assert "expected FROM:TO, got 'application/pdf'" in visible(result.output)


def test_conversations_create_packs_the_reply_texts_by_code_language_and_plural_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return data_response({"created": True})

    given = [
        "error.es=Lo sentimos.",
        "error.pt-BR=a = b",
        "question_unavailable.de=Diese Frage ist geschlossen.",
        "field_min_length.en.one=Enter {min} letter",
        "field_min_length.en.other=Enter {min} letters",
        "field_min_length.de=Mindestens {min} Zeichen",
    ]
    args = [part for text in given for part in ("--reply", text)]
    result = run_cli(monkeypatch, handler, [*_CHANNEL_ROUTE_ARGS, *args])
    assert result.exit_code == 0, result.output
    (body,) = bodies
    assert body["reply_texts"] == {
        "error": {"es": "Lo sentimos.", "pt-BR": "a = b"},
        "question_unavailable": {"de": "Diese Frage ist geschlossen."},
        "field_min_length": {
            "en": {"one": "Enter {min} letter", "other": "Enter {min} letters"},
            "de": "Mindestens {min} Zeichen",
        },
    }


_REPLY_FORM = "expected CODE.LOCALE=TEXT or, for a reply that counts, CODE.LOCALE.FORM=TEXT, got"


@pytest.mark.parametrize(
    ("given", "refusal"),
    [
        (["Lo sentimos."], f"{_REPLY_FORM} 'Lo sentimos.'"),
        (["error=Lo sentimos."], f"{_REPLY_FORM} 'error'"),
        (["error.=Lo sentimos."], f"{_REPLY_FORM} 'error.'"),
        (["error.es.one.more=Lo sentimos."], f"{_REPLY_FORM} 'error.es.one.more'"),
        (["error.es=Lo sentimos.", "error.es=Perdón."], "key 'error.es' was given more than once (via --reply)"),
        (["a.en=x", "a.en.other=y"], "a.en was given both one text and its plural forms"),
        (["a.en.other=y", "a.en=x"], "a.en was given both one text and its plural forms"),
    ],
)
def test_conversations_create_refuses_a_reply_it_cannot_place(
    monkeypatch: pytest.MonkeyPatch, given: list[str], refusal: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - refused before any call
        raise AssertionError("a refused option must not reach the server")

    args = [part for text in given for part in ("--reply", text)]
    result = run_cli(monkeypatch, handler, [*_CHANNEL_ROUTE_ARGS, *args])
    assert result.exit_code == 2
    assert refusal in visible(result.output)


_REPLY_CODES = {
    "platform": [
        {
            "code": "pairing_code",
            "description": "The person is given a pairing code.",
            "default": "Your code is {pairing_code}.",
            "tokens": ["pairing_code", "expires_at"],
            "required_tokens": ["pairing_code"],
            "plural_token": None,
        },
    ],
    "channel": [
        {
            "code": "attachments_limit",
            "description": "Too many files are attached.",
            "default": {"one": "Attach up to {max} file", "other": "Attach up to {max} files"},
            "tokens": ["max"],
            "required_tokens": [],
            "plural_token": "max",
        },
    ],
}


def test_conversations_reply_codes_lists_what_a_door_admits(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/api/conversation-reply-codes")
        assert dict(request.url.params) == {"door": "channel:web"}
        return data_response(_REPLY_CODES)

    result = run_cli(monkeypatch, handler, ["conversations", "reply-codes", "--door", "channel:web"])
    assert result.exit_code == 0, result.output
    header, *rows = result.output.splitlines()
    assert header.split() == ["code", "description", "default", "tokens", "required_tokens", "plural_token"]
    listed = visible(result.output)
    assert "Your code is {pairing_code}." in listed
    assert "Attach up to {max} files" in listed
    assert [row.split()[0] for row in rows if row.startswith(("pairing_code", "attachments_limit"))] == [
        "pairing_code",
        "attachments_limit",
    ]


def test_conversations_reply_codes_prints_the_whole_answer_as_json(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert dict(request.url.params) == {}
        return data_response(_REPLY_CODES)

    result = run_cli(monkeypatch, handler, ["conversations", "reply-codes"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _REPLY_CODES


def test_conversations_create_omits_reply_texts_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "reply_texts" not in body
        return data_response({"created": True})

    result = run_cli(monkeypatch, handler, _CHANNEL_ROUTE_ARGS)
    assert result.exit_code == 0, result.output


def test_conversations_create_surfaces_a_refused_reply_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["reply_texts"] == {"error": {"en": " "}}
        return error_response("reply_texts.error.en: must not be blank", 422)

    result = run_cli(monkeypatch, handler, [*_CHANNEL_ROUTE_ARGS, "--reply", "error.en= "])
    assert result.exit_code != 0
    assert "reply_texts.error.en: must not be blank" in visible(result.output)


def test_conversations_create_sets_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["locale"] == "fr"
        return data_response({"created": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "channel:twilio",
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--identity",
            "+15550001111",
            "--locale",
            "fr",
        ],
    )
    assert result.exit_code == 0, result.output


def test_conversations_create_omits_locale_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "locale" not in body
        return data_response({"created": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "channel:twilio",
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--identity",
            "+15550001111",
        ],
    )
    assert result.exit_code == 0, result.output


def test_conversations_create_packs_full_overlap_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["overlap"] == {"running": "cancel", "deliver": "all", "settle_seconds": 5}
        return data_response({"created": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "channel:twilio",
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--identity",
            "+15550001111",
            "--overlap-running",
            "cancel",
            "--overlap-deliver",
            "all",
            "--overlap-settle-seconds",
            "5",
        ],
    )
    assert result.exit_code == 0, result.output


def test_conversations_create_packs_only_given_overlap_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["overlap"] == {"deliver": "all"}
        return data_response({"created": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "channel:twilio",
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--identity",
            "+15550001111",
            "--overlap-deliver",
            "all",
        ],
    )
    assert result.exit_code == 0, result.output


def test_conversations_create_omits_overlap_when_no_knob_given(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "overlap" not in body
        return data_response({"created": True})

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "channel:twilio",
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--identity",
            "+15550001111",
        ],
    )
    assert result.exit_code == 0, result.output


def test_conversations_create_forwards_a_server_overlap_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    # The cross-field rule and the bounds are the server's; a 400 surfaces loudly like any create error.
    def handler(request: httpx.Request) -> httpx.Response:
        return error_response('settle_seconds > 0 requires deliver="all" or running="cancel"', 400)

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "channel:twilio",
            "--target-name",
            "relay",
            "--runs-as",
            "svc",
            "--identity",
            "+15550001111",
            "--overlap-settle-seconds",
            "5",
        ],
    )
    assert result.exit_code != 0
    assert "settle_seconds" in visible(result.output)


def test_conversations_create_prints_the_account_refusal_and_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = (
        "runs_as key 'alice' is an account, not an api key; a route, hook, trigger link or schedule runs as an "
        "api key, so set runs_as to an api key instead"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["runs_as"] == "alice"
        return error_response(refusal, 400)

    result = run_cli(
        monkeypatch,
        handler,
        [
            "conversations",
            "create",
            "chat",
            "--door",
            "api:conversations-messages",
            "--target-name",
            "relay",
            "--runs-as",
            "alice",
        ],
    )
    assert result.exit_code == 1
    assert result.output == f"Error (HTTP 400): {refusal}\n"


def test_conversations_create_s_printed_example_runs_as_pasted(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("POST", "/api/conversations/chat-line")
        bodies.append(json.loads(request.content))
        return data_response({"created": True})

    [example] = printed_examples(monkeypatch, "conversations", "create")
    result = run_cli(monkeypatch, handler, example)

    assert result.exit_code == 0, result.output
    assert bodies == [
        {
            "door": "channel:twilio",
            "target_kind": "agent",
            "target_name": "relay",
            "runs_as": "svc",
            "initial_mode": "agent",
            "connection_id": "4f1c2a7e-0b5d-4c3a-9e61-2d8f7b6a5c10",
        }
    ]


def test_conversations_create_help_lists_the_overlap_options(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - --help exits before any call
        raise AssertionError("--help must not reach the server")

    result = run_cli(monkeypatch, handler, ["conversations", "create", "--help"])
    assert result.exit_code == 0, result.output
    text = visible(result.output)
    assert "--overlap-running" in text
    assert "--overlap-deliver" in text
    assert "--overlap-settle-seconds" in text


def test_conversations_create_help_says_where_the_reply_codes_are_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - --help exits before any call
        raise AssertionError("--help must not reach the server")

    result = run_cli(monkeypatch, handler, ["conversations", "create", "--help"])
    assert result.exit_code == 0, result.output
    text = visible(result.output)
    assert "`tai conversations reply-codes` lists the codes" in text
    assert "none in the conversation's languages sends the built-in English text" in text


def test_conversations_create_help_says_the_start_and_reply_programs_shape_a_session_target_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - --help exits before any call
        raise AssertionError("--help must not reach the server")

    result = run_cli(monkeypatch, handler, ["conversations", "create", "--help"])
    assert result.exit_code == 0, result.output
    text = visible(result.output)
    assert "or to the session's input {text, attachments, unseen} on an agent or a session target" in text
    assert "or each final message {text, structured?} on an agent or a session target, to the reply" in text


def test_conversations_list_renders_the_overlap_column(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/conversations"
        return data_response(
            {"items": [{"route_name": "chat", "overlap": {"running": "cancel", "deliver": "all", "settle_seconds": 5}}]}
        )

    result = run_cli(monkeypatch, handler, ["conversations", "list"])
    assert result.exit_code == 0, result.output
    assert "overlap" in result.output.splitlines()[0]
    assert '"running": "cancel"' in result.output


def test_conversations_failed_renders_the_successor_id_column(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/conversations/messages/failed"
        return data_response({"items": [{"message_id": "m1", "answer_status": "superseded", "successor_id": "m2"}]})

    result = run_cli(monkeypatch, handler, ["conversations", "failed"])
    assert result.exit_code == 0, result.output
    assert "successor_id" in result.output.splitlines()[0]
    assert "m2" in result.output


def test_conversations_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/conversations/chat"
        return data_response({"deleted": True})

    result = run_cli(monkeypatch, handler, ["conversations", "delete", "chat"])
    assert result.exit_code == 0, result.output


def test_conversations_delete_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        # The thread id rides the query, so an api-door id carrying a ``/`` reaches the door
        # spelled exactly as it was given.
        assert request.url.path == "/api/conversations/chat/thread"
        assert dict(request.url.params) == {"thread_id": "bridge:chat:+15550001111/user-7"}
        return data_response({"removed": 1, "route_name": "chat", "thread_id": "bridge:chat:+15550001111/user-7"})

    result = run_cli(
        monkeypatch,
        handler,
        ["conversations", "delete-thread", "chat", "bridge:chat:+15550001111/user-7"],
    )
    assert result.exit_code == 0, result.output


def test_conversations_delete_thread_force_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert dict(request.url.params) == {"thread_id": "bridge:chat:t-1", "force": "true"}
        return data_response({"removed": 1, "route_name": "chat", "thread_id": "bridge:chat:t-1"})

    result = run_cli(monkeypatch, handler, ["conversations", "delete-thread", "chat", "bridge:chat:t-1", "--force"])
    assert result.exit_code == 0, result.output


def test_conversations_delete_thread_prints_the_close_s_refusal_and_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = "a turn is running; close with force to stop it"

    def handler(request: httpx.Request) -> httpx.Response:
        return error_response(refusal, 409)

    result = run_cli(monkeypatch, handler, ["conversations", "delete-thread", "chat", "bridge:chat:t-1"])
    assert result.exit_code == 1, result.output
    assert refusal in result.stderr
    assert result.stdout == ""


def test_conversations_delete_thread_help_says_what_goes_and_what_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - --help exits before any call
        raise AssertionError("--help must not reach the server")

    result = run_cli(monkeypatch, handler, ["conversations", "delete-thread", "--help"])
    assert result.exit_code == 0, result.output
    assert (
        "Delete one thread of a route. The conversation's messages are deleted for good. "
        "An agent's thread is closed with its session: the session's workspace is removed, its own history stays, "
        "and a running turn or open background work refuses the close unless --force. "
        "Where the route names an existing session, the thread is forgotten and the session stays open. "
        "A tool's thread is forgotten; any other memory of the conversation may stay."
    ) in visible(result.output)


def test_conversations_delete_person_of_an_absorbed_id_surfaces_the_409_and_exits_non_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = (
        "conversation person 'p-old' was absorbed into person 'p-new' by a link and is not erased on its own: "
        "erase 'p-new', which clears 'p-new' and every person it absorbed, 'p-old' included"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/conversations/persons/p-old"
        return httpx.Response(409, json={"error": message, "absorbed_into_person_id": "p-new"})

    result = run_cli(monkeypatch, handler, ["conversations", "delete-person", "p-old"])

    assert result.exit_code != 0
    shown = visible(result.output)
    assert message in shown
    assert "409" in shown


def test_conversations_transcript_renders_send_records(monkeypatch: pytest.MonkeyPatch) -> None:
    sends = [{"part": 0, "chars": 5, "provider_message_ids": ["wamid.1"]}]

    def handler(request: httpx.Request) -> httpx.Response:
        return data_response(
            {
                "items": [
                    {"message_id": "s1", "origin": "send", "delivery_status": "outcome_unknown", "sends": []},
                    {"message_id": "s2", "origin": "send", "delivery_status": "sending", "sends": sends},
                ]
            }
        )

    result = run_cli(monkeypatch, handler, ["conversations", "transcript", "chat", "bridge:chat:+1"])

    assert result.exit_code == 0, result.output
    header, _rule, *rows = result.output.splitlines()
    assert {"origin", "delivery_status", "sends"} <= set(header.split())
    assert "outcome_unknown" in rows[0]
    assert "send" in rows[0].split()
    assert "sending" in rows[1]
    assert "wamid.1" in rows[1]


def test_conversations_get_message_renders_its_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return data_response(
            {
                "message_id": "s1",
                "origin": "send",
                "delivery_status": "provisional",
                "sends": [
                    {"part": 0, "chars": 5, "provider_message_ids": ["wamid.1"]},
                    {"part": 1, "chars": 7, "provider_message_ids": ["wamid.2", "wamid.3"]},
                ],
            }
        )

    result = run_cli(monkeypatch, handler, ["conversations", "get-message", "chat", "s1"])

    assert result.exit_code == 0, result.output
    rows = {line.split()[0]: line for line in result.output.splitlines()[2:]}
    assert rows["origin"].split() == ["origin", "send"]
    assert rows["delivery_status"].split() == ["delivery_status", "provisional"]
    assert all(wamid in rows["sends"] for wamid in ("wamid.1", "wamid.2", "wamid.3"))


def test_conversations_get_message(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/conversations/chat/messages/abc"
        return data_response({"message_id": "abc"})

    result = run_cli(monkeypatch, handler, ["conversations", "get-message", "chat", "abc"])
    assert result.exit_code == 0, result.output


def _react_accepted(request: httpx.Request) -> httpx.Response:
    assert request.method == "POST"
    assert request.url.path == "/api/conversations/chat/messages/abc/reaction"
    assert json.loads(request.content) == {"emoji": "👍"}
    return data_response({"reacted": True})


def test_conversations_react_posts_the_emoji_and_prints_reacted(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _react_accepted, ["conversations", "react", "chat", "abc", "👍"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "reacted\n"


def test_conversations_react_prints_the_raw_answer_under_json(monkeypatch: pytest.MonkeyPatch) -> None:
    result = run_cli(monkeypatch, _react_accepted, ["conversations", "react", "chat", "abc", "👍"], json_output=True)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"reacted": True}


@pytest.mark.parametrize("status", [400, 404, 501])
def test_conversations_react_prints_the_server_s_refusal_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    refusal = "the reaction was refused"

    def handler(request: httpx.Request) -> httpx.Response:
        return error_response(refusal, status)

    result = run_cli(monkeypatch, handler, ["conversations", "react", "chat", "abc", "👍"])
    assert result.exit_code == 1, result.output
    assert refusal in result.stderr
    assert result.stdout == ""


def test_conversations_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/conversations/chat/threads"
        assert request.url.params["cursor"] == "Y3Vyc29y"
        assert request.url.params["page_size"] == "10"
        return data_response({"items": [{"thread_id": "t1"}], "next_cursor": "bmV4dA"})

    result = run_cli(
        monkeypatch, handler, ["conversations", "threads", "chat", "--cursor", "Y3Vyc29y", "--page-size", "10"]
    )
    assert result.exit_code == 0, result.output
    assert "t1" in result.output
    assert result.output.rstrip().endswith("Next page: --cursor bmV4dA")


def test_a_filtered_thread_search_that_stopped_early_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["address"] == "+1555"
        return data_response({"items": [], "next_cursor": "bmV4dA", "truncated": True})

    result = run_cli(monkeypatch, handler, ["conversations", "threads", "chat", "--address", "+1555"])
    assert result.exit_code == 0, result.output
    assert "The search stopped early: more matches may exist." in result.output
    assert result.output.rstrip().endswith("Next page: --cursor bmV4dA")


def test_conversations_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/conversations/chat/transcript"
        assert request.url.params["thread_id"] == "bridge:chat:+1"
        assert request.url.params["order"] == "desc"
        assert request.url.params["cursor"] == "Y3Vyc29y"
        return data_response({"items": [{"message_id": "m1"}], "next_cursor": "bmV4dA"})

    result = run_cli(
        monkeypatch,
        handler,
        ["conversations", "transcript", "chat", "bridge:chat:+1", "--order", "desc", "--cursor", "Y3Vyc29y"],
    )
    assert result.exit_code == 0, result.output
    assert result.output.rstrip().endswith("Next page: --cursor bmV4dA")


def test_conversations_search_reads_on_from_a_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/conversations/chat/messages/search"
        assert dict(request.url.params) == {"q": "widget", "page_size": "50", "cursor": "Y3Vyc29y"}
        return data_response({"items": [{"message_id": "m1"}], "next_cursor": None})

    result = run_cli(monkeypatch, handler, ["conversations", "search", "chat", "--q", "widget", "--cursor", "Y3Vyc29y"])
    assert result.exit_code == 0, result.output
    assert "Next page" not in result.output


def test_conversations_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/conversations/messages/failed"
        return data_response({"items": [{"message_id": "m1"}]})

    result = run_cli(monkeypatch, handler, ["conversations", "failed"])
    assert result.exit_code == 0, result.output


def test_conversations_config_list_get_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    def list_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/conversation-configs"
        return data_response({"items": [{"target_name": "assistant"}]})

    assert run_cli(monkeypatch, list_handler, ["conversations", "config-list"]).exit_code == 0

    def get_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/conversation-configs/agent/assistant"
        return data_response({"multichannel": True})

    assert run_cli(monkeypatch, get_handler, ["conversations", "config-get", "agent", "assistant"]).exit_code == 0

    def delete_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.path == "/api/conversation-configs/agent/assistant"
        return data_response({"deleted": True})

    assert run_cli(monkeypatch, delete_handler, ["conversations", "config-delete", "agent", "assistant"]).exit_code == 0


_CONFIG_PATH = "/api/conversation-configs/tool/relay"
_BINDING = {"states": [{"state": "status", "input_injections": [{"jq": {"content": ".note"}, "into": "context"}]}]}
_STORED_CONFIG = {
    "target_kind": "tool",
    "target_name": "relay",
    "multichannel": True,
    "greeting_template": "Hi {pairing_code}",
    "state_binding": _BINDING,
}


def _config_server(stored: dict | None, puts: list[dict]):
    """A fake config door: GET serves ``stored`` (a 404 when ``None``), PUT records its body."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _CONFIG_PATH
        if request.method == "GET":
            if stored is None:
                return error_response("conversation config not found: tool/relay", 404)
            return data_response(stored)
        assert request.method == "PUT"
        body = json.loads(request.content)
        puts.append(body)
        return data_response({"created": stored is None, "target_kind": "tool", "target_name": "relay", "config": body})

    return handler


def _config_set(
    monkeypatch: pytest.MonkeyPatch, stored: dict | None, extra: list[str], *, stdin: str | None = None
) -> dict:
    puts: list[dict] = []
    result = run_cli(
        monkeypatch, _config_server(stored, puts), ["conversations", "config-set", "tool", "relay", *extra], stdin=stdin
    )
    assert result.exit_code == 0, result.output
    assert len(puts) == 1
    return puts[0]


def _config_set_refused(monkeypatch: pytest.MonkeyPatch, extra: list[str]) -> str:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never reached
        raise AssertionError("a refused command sent a request")

    result = run_cli(monkeypatch, handler, ["conversations", "config-set", "tool", "relay", *extra])
    assert result.exit_code != 0
    return visible(result.output)


@pytest.mark.parametrize(
    ("extra", "changed"),
    [
        (["--greeting-template", "Hello {pairing_code}"], {"greeting_template": "Hello {pairing_code}"}),
        (["--no-multichannel"], {"multichannel": False}),
        (
            ["--state-binding", '{"states": [{"state": "other"}]}'],
            {"state_binding": {"states": [{"state": "other"}]}},
        ),
        ([], {}),
    ],
    ids=["greeting", "multichannel", "binding", "nothing"],
)
def test_config_set_keeps_every_stored_field_it_is_not_given(
    monkeypatch: pytest.MonkeyPatch, extra: list[str], changed: dict
) -> None:
    body = _config_set(monkeypatch, _STORED_CONFIG, extra)
    assert body == {
        "multichannel": True,
        "greeting_template": "Hi {pairing_code}",
        "state_binding": _BINDING,
        **changed,
    }


def test_config_set_reads_the_state_binding_inline_from_a_file_and_from_stdin(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    assert _config_set(monkeypatch, None, ["--state-binding", json.dumps(_BINDING)])["state_binding"] == _BINDING
    source = tmp_path / "binding.json"
    source.write_text(json.dumps(_BINDING))
    assert _config_set(monkeypatch, None, ["--state-binding-file", str(source)])["state_binding"] == _BINDING
    assert (
        _config_set(monkeypatch, None, ["--state-binding-file", "-"], stdin=json.dumps(_BINDING))["state_binding"]
        == _BINDING
    )


@pytest.mark.parametrize("field", ["state_binding", "greeting_template"])
def test_config_set_clear_sends_the_field_as_null_and_keeps_the_rest(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    body = _config_set(monkeypatch, _STORED_CONFIG, ["--clear-" + field.replace("_", "-")])
    expected = {key: value for key, value in _STORED_CONFIG.items() if key not in ("target_kind", "target_name")}
    assert body == {**expected, field: None}


@pytest.mark.parametrize(
    "extra",
    [
        ["--state-binding", "{}", "--clear-state-binding"],
        ["--state-binding-file", "-", "--clear-state-binding"],
        ["--greeting-template", "Hi", "--clear-greeting-template"],
    ],
)
def test_config_set_a_value_with_its_clear_is_a_usage_error(monkeypatch: pytest.MonkeyPatch, extra: list[str]) -> None:
    named = extra[0].removesuffix("-file")
    assert f"pass either {named} or --clear-{named.removeprefix('--')}, not both" in _config_set_refused(
        monkeypatch, extra
    )


def test_config_set_inline_and_file_state_binding_is_a_usage_error(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    source = tmp_path / "binding.json"
    source.write_text("{}")
    output = _config_set_refused(monkeypatch, ["--state-binding", "{}", "--state-binding-file", str(source)])
    assert "give only one of --state-binding or --state-binding-file" in output


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ([], {}),
        (
            ["--multichannel", "--greeting-template", "Hi {pairing_code}", "--state-binding", json.dumps(_BINDING)],
            {"multichannel": True, "greeting_template": "Hi {pairing_code}", "state_binding": _BINDING},
        ),
    ],
    ids=["defaults", "given"],
)
def test_config_set_creates_a_missing_config_from_the_given_fields(
    monkeypatch: pytest.MonkeyPatch, extra: list[str], expected: dict
) -> None:
    assert _config_set(monkeypatch, None, extra) == expected


@pytest.mark.parametrize("status", [400, 403, 500])
def test_config_set_surfaces_a_read_failure_other_than_not_found(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", "a failed read must not be followed by a write"
        return error_response("the config read failed", status)

    result = run_cli(monkeypatch, handler, ["conversations", "config-set", "tool", "relay", "--multichannel"])
    assert result.exit_code != 0
    assert "the config read failed" in visible(result.output)


@pytest.mark.parametrize(("target_kind", "target_name"), [("agent", "assistant"), ("session", "s-1")])
def test_config_set_sends_a_state_binding_for_an_agent_or_a_session_target(
    monkeypatch: pytest.MonkeyPatch, target_kind: str, target_name: str
) -> None:
    path = f"/api/conversation-configs/{target_kind}/{target_name}"
    puts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == path
        if request.method == "GET":
            return error_response(f"conversation config not found: {target_kind}/{target_name}", 404)
        puts.append(json.loads(request.content))
        return data_response({"created": True, "target_kind": target_kind, "target_name": target_name})

    result = run_cli(
        monkeypatch,
        handler,
        ["conversations", "config-set", target_kind, target_name, "--state-binding", json.dumps(_BINDING)],
    )

    assert result.exit_code == 0, result.output
    assert [put["state_binding"] for put in puts] == [_BINDING]


def test_config_set_help_says_the_binding_applies_whatever_the_target_s_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - --help exits before any call
        raise AssertionError("--help must not reach the server")

    result = run_cli(monkeypatch, handler, ["conversations", "config-set", "--help"])

    assert result.exit_code == 0, result.output
    assert "around each turn of its target, whatever the target's kind" in " ".join(visible(result.output).split())


def test_config_set_help_says_when_the_greeting_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - --help exits before any call
        raise AssertionError("--help must not reach the server")

    result = run_cli(monkeypatch, handler, ["conversations", "config-set", "--help"])

    assert result.exit_code == 0, result.output
    assert (
        "First-contact greeting, sent with --multichannel on; may reference the {pairing_code} placeholder."
    ) in visible(result.output)


def test_config_set_s_printed_examples_run_as_pasted(monkeypatch: pytest.MonkeyPatch) -> None:
    puts: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return error_response("conversation config not found", 404)
        puts.append((request.url.path, json.loads(request.content)))
        return data_response({"created": True})

    examples = printed_examples(monkeypatch, "conversations", "config-set")
    for example in examples:
        result = run_cli(monkeypatch, handler, example)
        assert result.exit_code == 0, result.output

    (agent_path, agent), (tool_path, tool) = puts
    assert agent_path == "/api/conversation-configs/agent/assistant"
    assert agent["multichannel"] is True
    assert agent["greeting_template"] == "Hi! Pair another channel with {pairing_code}"
    assert tool_path == "/api/conversation-configs/tool/relay"
    assert tool["state_binding"] == {"states": [{"state": "status", "updates": [{"template_jq": "status.set"}]}]}
