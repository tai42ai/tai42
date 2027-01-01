"""The texts a visitor reads at the chat page's door: its refusal pages, and the replies the served page draws.

Each is the text the web route sets for the conversation's language, else the built-in one.
"""

from __future__ import annotations

import json
import re
from html import unescape
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.conversations import PluralForms

import tai42_channel_web.routes  # noqa: F401  (route registration side-effect)
from tai42_channel_web import page
from tai42_channel_web.channel import WebChannel
from tai42_channel_web.reply_texts import PAGE_REPLY_CODES
from tai42_channel_web.store.entry_gate import set_gate

from .conftest import (
    _CHAT,
    _SUBRESOURCE,
    IDENTITY,
    OTHER_IDENTITY,
    SESSION_TOKEN,
    VISITOR_ID,
    FakeRedis,
    _chat_request,
    _handler,
    _refusal,
)

_BUILT_IN_PAGES = {
    "link_invalid": (
        "This chat link is not valid",
        "This chat link is not valid. Please check the link and try again.",
    ),
    "not_a_navigation": (
        "Open the chat in its own page",
        "This chat starts a session only when its page is opened directly. "
        "Open the chat link in your browser to start chatting.",
    ),
    "entry_refused": ("This chat is private", "This chat is private. Open it from the link you were given."),
    "unavailable": ("Chat is unavailable", "The chat page could not be loaded. Please try again later."),
}
_BUILT_IN_TEXTS = {
    "session_ended": "Your chat session ended — reload the page to start a new one.",
    "wrong_site": "This chat only works on the site it belongs to.",
    "not_listening": "This chat isn't available — there's no one listening on the other end.",
    "busy": "I'm getting a lot of messages right now — give me a minute and send that again.",
    "not_switched_on": "Chat is not switched on for this deployment.",
    "too_long": "{subject} is too long to send — try again with a shorter one.",
    "not_sent": "{subject} couldn't be sent.",
    "failed": "Something went wrong — that didn't get through. Try again.",
    "attachment_gone": "That attachment is no longer available — attach it again to send it.",
    "entry_refused": "This chat is private. Open it from the link you were given.",
    "subject_message": "That message",
    "subject_answer": "That answer",
    "subject_form": "That form",
    "subject_request": "That request",
    "upload_too_large": "That file is too large.",
    "upload_type_not_supported": "That file type is not supported.",
    "upload_store_unavailable": "Attachments aren't available right now.",
    "upload_failed": "Upload failed — tap to retry.",
    "upload_offline": "You're offline — the upload will retry when you reconnect.",
    "attachments_limit": {
        "one": "You can attach up to {max} file per message.",
        "other": "You can attach up to {max} files per message.",
    },
    "message_unavailable": "This message is unavailable.",
    "message_too_long": "You have reached the message length limit",
    "form_malformed": "This form is malformed: {detail}",
    "unreachable": "We can't reach the conversation right now — it will reconnect on its own.",
    "partly_unavailable": "Part of this conversation couldn't be shown.",
}
_ROUTE_PAGES = {
    "link_invalid": ("Broken link", "Ask for a fresh chat link."),
    "not_a_navigation": ("Open it directly", "Use the chat link in a new tab."),
    "entry_refused": ("Members only", "Use the link from your invitation."),
    "unavailable": ("Down for now", "Come back in a few minutes."),
}
_GERMAN_PAGES = {
    "link_invalid": ("Link ungültig", "Bitte einen neuen Link anfordern."),
    "not_a_navigation": ("Direkt öffnen", "Den Link in einem neuen Tab öffnen."),
    "entry_refused": ("Nur für Mitglieder", "Bitte den Link aus der Einladung verwenden."),
    "unavailable": ("Gerade nicht erreichbar", "Bitte in ein paar Minuten wiederkommen."),
}
_DOOR = {
    "link_invalid": (400, "link_params_invalid"),
    "not_a_navigation": (403, "not_a_navigation"),
    "entry_refused": (403, "entry_refused"),
    "unavailable": (500, None),
}
_FILES = PluralForms({"one": "One file.", "other": "{max} files."})
_GERMAN_FILES = PluralForms({"one": "Eine Datei.", "other": "{max} Dateien."})


def _route_texts() -> dict[str, dict[str, str | PluralForms]]:
    texts: dict[str, dict[str, str | PluralForms]] = {
        "busy": {"en": 'Hold on "a" <moment>.', "de": "Einen Moment."},
        "attachments_limit": {"en": _FILES, "de": _GERMAN_FILES},
    }
    for name, (heading, text) in _ROUTE_PAGES.items():
        german_heading, german_text = _GERMAN_PAGES[name]
        texts[f"page_{name}_heading"] = {"en": heading, "de": german_heading}
        texts[f"page_{name}_text"] = {"en": text, "de": german_text}
    return texts


async def _refused(stub_app, name: str, tmp_path: Path, monkeypatch, **headers: bytes) -> Any:
    accept = [(b"accept-language", headers["language"])] if "language" in headers else []
    if name == "link_invalid":
        request = _chat_request(query="a=1&a=2", extra_headers=accept)
    elif name == "not_a_navigation":
        request = _chat_request(extra_headers=[*_SUBRESOURCE, *accept])
    else:
        request = _chat_request(extra_headers=accept)
    if name == "entry_refused":
        await set_gate(IDENTITY, True)
    if name == "unavailable":
        monkeypatch.setattr(page, "_public_dir", lambda: tmp_path / "absent")
    return await _handler(stub_app, _CHAT)(request)


@pytest.mark.parametrize("name", list(_DOOR))
@pytest.mark.parametrize(
    ("setter", "language", "texts"),
    [(OTHER_IDENTITY, b"en", _BUILT_IN_PAGES), (IDENTITY, b"en", _ROUTE_PAGES), (IDENTITY, b"de", _GERMAN_PAGES)],
    ids=["built in", "route", "language"],
)
async def test_a_refusal_page_reads_the_routes_text_in_the_browsers_language(
    web_env,
    stub_app,
    fake_redis: FakeRedis,
    public_build: Path,
    tmp_path: Path,
    monkeypatch,
    name,
    setter,
    language,
    texts,
):
    stub_app.conversations.routes[setter] = _route_texts()
    resp = await _refused(stub_app, name, tmp_path, monkeypatch, language=language)
    status, code = _DOOR[name]
    assert resp.status_code == status
    html = _refusal(resp, code)
    heading, text = texts[name]
    assert f"<title>{heading}</title>" in html
    assert f'<h1 dir="auto">{heading}</h1>' in html
    assert f'<p dir="auto">{text}</p>'.replace("'", "&#x27;") in html
    assert len(stub_app.conversations.reply_texts_calls) == 1


async def test_the_entry_refusal_is_one_page_for_every_code(
    web_env, stub_app, fake_redis: FakeRedis, public_build: Path
):
    stub_app.conversations.routes[IDENTITY] = _route_texts()
    await set_gate(IDENTITY, True)
    missing = await _handler(stub_app, _CHAT)(_chat_request())
    wrong = await _handler(stub_app, _CHAT)(_chat_request(query="tai_entry=nope"))
    assert bytes(missing.body) == bytes(wrong.body)


async def _drawn(stub_app, **request: Any) -> dict[str, Any]:
    """The replies the served page carries."""
    html = bytes((await _handler(stub_app, _CHAT)(_chat_request(**request))).body).decode()
    assert "<moment>" not in html
    root = next(line for line in html.splitlines() if line.startswith('<div id="root"'))
    return json.loads(unescape(root.split('data-words="', 1)[1].split('"', 1)[0]))


def test_the_page_draws_the_replies_the_door_writes():
    source = (Path(__file__).resolve().parents[1] / "public-src" / "words.ts").read_text(encoding="utf-8")
    drawn = re.findall(r"'(\w+)'", source.split("export type ReplyCode =", 1)[1].split(";", 1)[0])
    assert sorted(drawn) == sorted(PAGE_REPLY_CODES)


async def test_the_served_page_carries_every_reply_it_draws(
    web_env, stub_app, fake_redis: FakeRedis, public_build: Path
):
    drawn = await _drawn(stub_app)
    own = {
        declaration.code: declaration
        for declaration in WebChannel.reply_texts
        if not declaration.code.startswith("page_")
    }
    assert set(own) < set(drawn)
    assert {code: drawn[code]["text"] for code in _BUILT_IN_TEXTS} == _BUILT_IN_TEXTS
    assert {"answer_rejected", "form_update_failed", "question_expired", "field_required"} < set(drawn)
    assert drawn["attachments_limit"]["plural_token"] == "max"


async def test_a_page_before_a_session_reads_the_browsers_language(
    web_env, stub_app, fake_redis: FakeRedis, public_build: Path
):
    stub_app.conversations.routes[IDENTITY] = _route_texts()
    english = await _drawn(stub_app)
    assert english["busy"]["text"] == 'Hold on "a" <moment>.'
    german = await _drawn(stub_app, extra_headers=[(b"accept-language", b"de,en;q=0.5")])
    assert german["busy"] == {"text": "Einen Moment.", "locale": "de", "plural_token": None}
    assert german["attachments_limit"] == {"text": _GERMAN_FILES.root, "locale": "de", "plural_token": "max"}
    assert german["failed"]["locale"] == "en"
    assert stub_app.conversations.reply_texts_calls == [(IDENTITY, None, None), (IDENTITY, None, "de")]


async def test_a_page_of_a_session_reads_its_conversations_language(
    web_env, stub_app, registered_session: FakeRedis, public_build: Path
):
    stub_app.conversations.routes[IDENTITY] = _route_texts()
    stub_app.conversations.languages[VISITOR_ID] = "de"
    drawn = await _drawn(stub_app, token=SESSION_TOKEN, extra_headers=[(b"accept-language", b"en")])
    assert drawn["busy"]["text"] == "Einen Moment."
    assert stub_app.conversations.reply_texts_calls == [(IDENTITY, VISITOR_ID, "en")]
