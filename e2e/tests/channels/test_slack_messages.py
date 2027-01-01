"""What Slack draws of a message, and how a person's words come back.

* every text is drawn whole by the message's blocks: escaped once, its web addresses links, split into
  sections within Slack's cap, and Slack told to read no address or mention into it;
* a caller's own lines are escaped too, and what Slack fills in stands in them;
* a text Slack draws as plain shows as written: a button, a label, a picture's words, a form's own words;
* options are buttons, each description a line above them, or a line of text where Slack has no room for the
  buttons; a tap answers once, and a tap after that is told so alone;
* a reply is read out of Slack's encoding as it was typed.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.channel_doors import SLACK_INBOUND_PATH, post_inbound
from tai42_e2e.channel_stubs import FakeSlack
from tai42_e2e.manifests import SLACK_DEFAULT_RECIPIENT
from tai42_e2e.pending_asks import is_pending
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.route_reply_texts import QUESTION_UNAVAILABLE_TEXT, answer_rejected_text
from tai42_e2e.stack import TaiStack

from ._slack_support import SLACK_NEEDS, SlackModal, asked, open_button, signing_secret, tap, wait_ephemeral

pytestmark = [pytest.mark.backendless, pytest.mark.leg("mock", "slack"), pytest.mark.needs(*SLACK_NEEDS)]

_INSTANT = r"<!date\^\d+\^\{date_short\} \{time\}\|[^<>|]+>"
_DEADLINE = f"Deadline: {_INSTANT}"


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": _mrkdwn(text)}


def _mrkdwn(text: str) -> dict[str, Any]:
    return {"type": "mrkdwn", "text": text, "verbatim": True}


def _plain(text: str) -> dict[str, Any]:
    return {"type": "plain_text", "text": text}


@asynccontextmanager
async def _posted(stack: TaiStack, slack: FakeSlack, mark: str, **ask: Any) -> AsyncIterator[dict[str, Any]]:
    """The post of a question that Slack draws otherwise than typed, found by the ``mark`` in it; asked while the
    block runs."""
    task = asyncio.create_task(ask_over(stack.mcp(port=stack.port_a), {"channel": "slack", **ask}))
    try:
        yield await wait_one_send(slack, mark)
    finally:
        await cancel_and_wait(task)


async def _notified(stack: TaiStack, slack: FakeSlack, needle: str, **arguments: Any) -> dict[str, Any]:
    """Send one notification on slack; the one post carrying ``needle``."""
    async with stack.mcp(port=stack.port_a) as mcp:
        await mcp.call_tool("notify_user", {"channel": "slack", **arguments})
    return await wait_one_send(slack, needle)


async def test_a_message_is_drawn_escaped_with_its_addresses_linked(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    mark = uniq("slack_text")
    post = await _notified(
        channel_stack,
        fake_slack,
        mark,
        message=(
            f"{mark} R&D List<String> <!channel> @here: https://example.com/a?b=1&c=2, "
            "or <https://example.com/d|the page>, not `https://example.com/code`"
        ),
    )
    drawn = (
        f"{mark} R&amp;D List&lt;String&gt; &lt;!channel&gt; @here: <https://example.com/a?b=1&amp;c=2>, "
        "or <https://example.com/d|the page>, not `https://example.com/code`"
    )
    assert post["blocks"] == [_section(drawn)]
    assert post["text"] == drawn
    (sent,) = [call for call in fake_slack.calls.named("chat.postMessage") if mark in call.payload["text"]]
    assert sent.payload["parse"] == "none"


# Each line of a text as typed, and as drawn.
_ADDRESSES = [
    # An address ends before the marks and the closing bracket after it.
    ("See https://x.y/form. Or https://x.y/form; then", "See <https://x.y/form>. Or <https://x.y/form>; then"),
    ("[the form](https://x.y/form).", "[the form](<https://x.y/form>)."),
    # It begins after any character.
    ('Open "https://x.y/form" now', 'Open "<https://x.y/form>" now'),
    ("ראו ב-https://x.y/form", "ראו ב-<https://x.y/form>"),
    ("Link:https://x.y/form", "Link:<https://x.y/form>"),
    ("[https://x.y/form]", "[<https://x.y/form>]"),
    # It holds the letters and marks of any script, and ends at that script's stop.
    (
        "「https://ja.wikipedia.org/wiki/レオナルド・ダ・ヴィンチ」を見て",
        "「<https://ja.wikipedia.org/wiki/レオナルド・ダ・ヴィンチ>」を見て",
    ),
    ("请打开 https://x.y/東京。谢谢", "请打开 <https://x.y/東京>。谢谢"),
    (
        "https://x.y/cafe\u0301 https://he.wikipedia.org/wiki/צה״ל",
        "<https://x.y/cafe\u0301> <https://he.wikipedia.org/wiki/צה״ל>",
    ),
    # A bracket opened inside it is its own.
    ("(https://en.w.org/wiki/A_(b))", "(<https://en.w.org/wiki/A_(b)>)"),
    # Its host may have no dot, or be a number with a port.
    ("http://wiki/page http://127.0.0.1:8080/a?b=c#d", "<http://wiki/page> <http://127.0.0.1:8080/a?b=c#d>"),
    # What reads two ways is read as part of it.
    ("https://x.y/form—it takes a minute", "<https://x.y/form—it> takes a minute"),
    ("the https://x.y/form's page", "the <https://x.y/form's> page"),
    ("https://x.y/a,https://x.y/b", "<https://x.y/a,https://x.y/b>"),
    ("请打开https://x.y/form谢谢", "请打开<https://x.y/form谢谢>"),
    # A scheme alone is none.
    ("use http:// or https://", "use http:// or https://"),
    # One already in angle brackets is the link as written, and one with a space in it is no such link.
    ("<https://x.y/q?a=1&b=2> <https://x.y/a b>", "<https://x.y/q?a=1&amp;b=2> &lt;<https://x.y/a> b&gt;"),
]


async def test_an_address_is_linked_from_where_it_begins_to_where_it_ends(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    mark = uniq("slack_addresses")
    typed = "\n".join([mark, *(line for line, _drawn in _ADDRESSES)])
    post = await _notified(channel_stack, fake_slack, mark, message=typed)
    (section,) = post["blocks"]
    assert section["text"]["text"].splitlines() == [mark, *(drawn for _line, drawn in _ADDRESSES)]


async def test_a_links_own_words_are_no_address_and_a_pictures_show_as_written(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    mark = uniq("slack_labels")
    # Slack's button holds 75 characters.
    label = f"R&D https://example.com/o {'x' * 75}"
    post = await _notified(
        channel_stack,
        fake_slack,
        mark,
        message=mark,
        media=[
            {"kind": "link", "url": "https://example.com/l?a=1&b=2", "caption": "R&D: https://example.com/docs"},
            {"kind": "document", "url": "https://example.com/f.pdf", "caption": "R&D: https://example.com/f"},
            {"kind": "image", "url": "https://example.com/p.png", "caption": "R&D <1>"},
        ],
        options=[{"kind": "link", "label": label, "url": "https://example.com/o?a=1&b=2"}],
    )
    assert post["blocks"] == [
        _section(mark),
        _section("<https://example.com/l?a=1&amp;b=2|R&amp;D: https://example.com/docs>"),
        _section("<https://example.com/f.pdf|R&amp;D: https://example.com/f>"),
        {"type": "image", "image_url": "https://example.com/p.png", "alt_text": "R&D <1>"},
        _section(f"• <https://example.com/o?a=1&amp;b=2|{label.replace('&', '&amp;')}>"),
    ]


async def test_a_long_message_is_split_into_sections_and_loses_no_word(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    mark = uniq("slack_long")
    # Slack's section holds 3000 characters: the first cut falls at the line break, the second at the space.
    pieces = [mark + "a" * 2000, "b" * 2990, "c" * 100]
    post = await _notified(
        channel_stack,
        fake_slack,
        mark,
        message=f"{pieces[0]}\n{pieces[1]} {pieces[2]}",
        options=[{"kind": "reply", "text": "Read"}],
        footer="A & B",
    )
    assert post["blocks"][:3] == [*map(_section, pieces)]
    assert [block["type"] for block in post["blocks"][3:]] == ["actions", "context"]
    assert post["blocks"][-1]["elements"] == [_mrkdwn("A &amp; B")]


async def test_a_text_with_no_break_is_split_outside_an_escape_and_a_link(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    mark = uniq("slack_run")
    address = f"https://example.com/{'c' * 50}"
    # Slack's cap of 3000 falls inside the escaped ``&``, then inside the address.
    post = await _notified(channel_stack, fake_slack, mark, message=f"{mark}\n{'a' * 2998}&{'b' * 2989}{address}")
    pieces = [mark, "a" * 2998, f"&amp;{'b' * 2989}", f"<{address}>"]
    assert post["blocks"] == [*map(_section, pieces)]


async def test_the_longest_message_is_drawn_whole_within_slacks_fifty_blocks(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    mark = uniq("slack_longest")
    # No two lines fit one section but every second fills one, so 40000 characters make as many as they can.
    lines = [mark, "b" * 3000, *["s", "b" * 3000] * 12, "c" * (962 - len(mark))]
    message = "\n".join(lines)
    assert len(message) == 40000
    options = [{"kind": "reply", "text": f"Option {index}", "description": f"about {index}"} for index in range(25)]
    post = await _notified(channel_stack, fake_slack, mark, message=message, options=options)
    assert post["blocks"][:27] == [*map(_section, lines)]
    assert [block["type"] for block in post["blocks"][27:]] == ["context", "context", "context", "actions"]


async def test_every_options_description_is_drawn_above_the_buttons(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    mark = uniq("slack_described")
    options = [
        {"kind": "reply", "text": f"Option {index}", "id": f"o{index}", "description": f"about {index} & more"}
        for index in range(25)
    ]
    post = await _notified(channel_stack, fake_slack, mark, message=mark, options=options)

    question, *contexts, buttons = post["blocks"]
    assert question == _section(mark)
    # Slack's context block holds ten elements.
    assert [(block["type"], len(block["elements"])) for block in contexts] == [
        ("context", 10),
        ("context", 10),
        ("context", 5),
    ]
    assert [element for block in contexts for element in block["elements"]] == [
        _mrkdwn(f"*Option {index}* — about {index} &amp; more") for index in range(25)
    ]
    assert buttons["type"] == "actions"
    assert [button["text"]["text"] for button in buttons["elements"]] == [option["text"] for option in options]


async def test_each_section_of_a_list_draws_its_own_descriptions_and_buttons(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    mark = uniq("slack_sectioned")
    sections = [
        {
            "title": f"R&D {title}",
            "rows": [
                {"kind": "reply", "text": f"{title} {index}", "description": f"about {title} {index}"}
                for index in range(rows)
            ],
        }
        for title, rows in (("first", 12), ("second", 11))
    ]
    post = await _notified(channel_stack, fake_slack, mark, message=mark, sections=sections)
    question, *drawn = post["blocks"]
    assert question == _section(mark)
    assert (drawn[0], drawn[4]) == (_section("*R&amp;D first*"), _section("*R&amp;D second*"))
    assert [(block["type"], len(block["elements"])) for block in (*drawn[1:4], *drawn[5:])] == [
        ("context", 10),
        ("context", 2),
        ("actions", 12),
        ("context", 10),
        ("context", 1),
        ("actions", 11),
    ]
    assert drawn[2]["elements"][1] == _mrkdwn("*first 11* — about first 11")
    assert drawn[6]["elements"] == [_mrkdwn("*second 10* — about second 10")]


async def test_a_question_whose_options_fit_no_buttons_lists_them(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    question = uniq("slack_listed_q")
    options = [f"Option {index}" for index in range(26)]
    async with asked(channel_stack, fake_slack, question, options=options) as (_task, post):
        assert re.fullmatch(
            f"{question}\nOptions: {', '.join(options)}\nReply in this thread. {_DEADLINE}", post["text"]
        ), post["text"]
        assert post["blocks"] == [_section(post["text"])]


async def test_a_question_and_its_callers_lines_are_escaped_around_what_slack_fills_in(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    mark = uniq("slack_lines_q")
    question = f"{mark} R&D <b>: https://example.com/a?b=1&c=2"
    drawn = re.escape(f"{mark} R&amp;D &lt;b&gt;: <https://example.com/a?b=1&amp;c=2>")
    lines = {"options": "R&D: {options}", "reply": "Reply <here>.", "deadline": "R&D ends {deadline}"}
    options = [f"A&B {index}" for index in range(26)]
    async with _posted(
        channel_stack, fake_slack, mark, question=question, options=options, wording={"lines": lines}
    ) as post:
        listed = ", ".join(f"A&amp;B {index}" for index in range(26))
        assert re.fullmatch(
            f"{drawn}\nR&amp;D: {listed}\nReply &lt;here&gt;\\. R&amp;D ends {_INSTANT}", post["text"]
        ), post["text"]
        assert post["blocks"] == [_section(post["text"])]

    mark = uniq("slack_link_q")
    async with _posted(
        channel_stack,
        fake_slack,
        mark,
        question=mark,
        answer_format="confirm",
        wording={"lines": {"answer_link": "R&D <link>: {url}"}},
    ) as post:
        assert re.fullmatch(
            f"{mark}\nR&amp;D &lt;link&gt;: <https?://[^<>|]+/api/interactions/callback/[^<>|]+>\n{_DEADLINE}",
            post["text"],
        ), post["text"]
        assert post["blocks"] == [_section(post["text"])]


async def test_a_forms_texts_are_escaped_where_slack_reads_markup_and_plain_where_it_does_not(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    mark = uniq("slack_form_q")
    # Slack's section holds 3000 characters: the question is cut at its line break, in the message and the form.
    question = f"{mark} R&D: https://example.com/form\n{'q' * 2990}"
    asked_blocks = [_section(f"{mark} R&amp;D: <https://example.com/form>"), _section("q" * 2990)]
    schema = {
        "type": "object",
        "properties": {
            "label": {"type": "string", "title": "R&D <label>", "description": "Say R&D"},
            "choice": {"type": "string", "control": "dropdown"},
            "at": {"type": "string", "format": "date-time"},
            "amount": {"type": "integer"},
            "note": {"type": "string", "control": "textarea"},
        },
    }
    picture = {"kind": "image", "src": "https://example.com/p.png", "alt": "R&D <1>"}
    pages = [
        {
            "title": "Fill R&D",
            "elements": [
                {"kind": "body", "text": "Body R&D: https://example.com/body"},
                picture,
                *({"kind": "field", "name": name} for name in schema["properties"]),
            ],
        },
        {
            "title": "Check R&D",
            "kind": "review",
            "elements": [{"kind": "body", "text": "Right & ready?"}],
            "button_label": "Send & go",
        },
    ]
    words = {
        "title": "R&D <form>",
        "open": "Open R&D",
        "cancel": "Drop & close",
        "back": "Back & edit",
        "fields": {"choice": {"choice_label": "Pick R&D"}},
    }
    async with _posted(
        channel_stack,
        fake_slack,
        mark,
        question=question,
        answer_format="form",
        schema=schema,
        pages=pages,
        data={"options": {"choice": [{"value": "one", "label": "R&D 1", "description": "about R&D"}]}},
        wording={"form": words},
    ) as post:
        assert post["blocks"][:2] == asked_blocks
        assert open_button(post)["text"] == _plain("Open R&D")

        modal = await SlackModal.open(channel_stack, fake_slack, post)
        assert [modal.view[part] for part in ("title", "close", "submit")] == [
            _plain("R&D <form>"),
            _plain("Drop & close"),
            _plain("Send & go"),
        ]
        assert modal.view["blocks"][:5] == [
            *asked_blocks,
            {"type": "header", "text": _plain("Fill R&D")},
            _section("Body R&amp;D: <https://example.com/body>"),
            {"type": "image", "image_url": picture["src"], "alt_text": picture["alt"]},
        ]
        label = modal.block("label")
        assert (label["label"], label["hint"]) == (_plain("R&D <label>"), _plain("Say R&D"))
        choice = modal.element("choice")
        assert choice["placeholder"] == _plain("Pick R&D")
        assert choice["options"] == [{"text": _plain("R&D 1"), "value": "one", "description": _plain("about R&D")}]

        modal.enter("label", "short")
        modal.enter("choice", "one")
        # Slack gives a picked moment as its Unix seconds: 2026-01-01T00:00Z.
        modal.enter("at", 1767225600)
        modal.enter("amount", "ten")
        modal.enter("note", f"{'n' * 1500} {'m' * 1499}")
        await modal.submit()
        moment = "<!date^1767225600^{date_short} {time}|2026-01-01 00:00 UTC>"
        assert modal.drawn == [
            "Check R&D",
            "Right &amp; ready?",
            f"*R&amp;D &lt;label&gt;*: short\n*choice*: R&amp;D 1\n*at*: {moment}\n*amount*: ten",
            f"*note*: {'n' * 1500}",
            "m" * 1499,
            "Back & edit",
        ]

        await modal.submit()
        assert modal.under("amount") == f":warning: {answer_rejected_text('Enter a whole number')}"


async def test_a_tapped_option_answers_and_a_later_tap_is_told_so_alone(
    channel_stack: TaiStack, fake_slack: FakeSlack, uniq: Callable[[str], str]
) -> None:
    stack = channel_stack
    question = uniq("slack_tap_q")
    async with asked(stack, fake_slack, question, options=["R&D", "Other"]) as (task, post):
        assert re.fullmatch(f"{question}\nReply in this thread. {_DEADLINE}", post["text"]), post["text"]
        first, other = post["blocks"][-1]["elements"]
        assert first["text"] == _plain("R&D")
        assert await tap(stack, fake_slack, post, first, user="U0ALICE") == {"status": "forwarded"}
        assert await asyncio.wait_for(task, timeout=15.0) == "R&D"

        assert await tap(stack, fake_slack, post, other, user="U0BOB") == {"status": "unavailable"}
        told = await wait_ephemeral(fake_slack, channel=SLACK_DEFAULT_RECIPIENT, user="U0BOB")
        assert told["blocks"] == [_section(QUESTION_UNAVAILABLE_TEXT)]


_THUMB = {"type": "emoji", "name": "+1", "unicode": "1f44d"}
_TONED = {"type": "emoji", "name": "+1", "unicode": "1f44d-1f3fd", "skin_tone": 4}


def _rich(*elements: dict[str, Any]) -> list[dict[str, Any]]:
    """The rich text Slack sends beside a message's text."""
    return [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": list(elements)}]}]


@pytest.mark.parametrize(
    ("sent", "blocks", "read"),
    [
        pytest.param("&lt;b&gt; R&amp;D &amp;lt;", None, "<b> R&D &lt;", id="escapes"),
        pytest.param(
            "in <#C0ROOM|general> with <@U0ALICE|alice> <!here>", None, "in #general with @alice @here", id="mentions"
        ),
        pytest.param(
            "<!subteam^S0CREW|@crew> <!channel> <!everyone> <@W0BOB|bob> <@U0ALICE>",
            None,
            "@crew @channel @everyone @bob @U0ALICE",
            id="group mentions",
        ),
        pytest.param(
            "<!date^1392734382^{date}|Feb 18, 2014> <https://example.com/a?b=1&amp;c=2> "
            "<https://example.com/a|https://example.com/a>",
            None,
            "Feb 18, 2014 https://example.com/a?b=1&c=2 https://example.com/a",
            id="date and bare addresses",
        ),
        pytest.param(
            "<https://example.com/a|the page> <http://example.com|example.com> <mailto:a@example.com|a@example.com>",
            None,
            "the page (https://example.com/a) example.com a@example.com",
            id="addresses",
        ),
        pytest.param(
            ":thumbsup: then :+1::skin-tone-4: and :own:",
            _rich(_THUMB, _TONED, {"type": "emoji", "name": "own"}),
            "\N{THUMBS UP SIGN} then \N{THUMBS UP SIGN}\N{EMOJI MODIFIER FITZPATRICK TYPE-4} and :own:",
            id="emoji",
        ),
    ],
)
async def test_a_reply_is_read_as_it_was_typed(
    channel_stack: TaiStack,
    fake_slack: FakeSlack,
    uniq: Callable[[str], str],
    sent: str,
    blocks: list[dict[str, Any]] | None,
    read: str,
) -> None:
    stack = channel_stack
    question = uniq("slack_typed_q")
    async with asked(stack, fake_slack, question) as (task, post):
        reply = fake_slack.build_inbound(
            signing_secret=signing_secret(stack),
            channel=SLACK_DEFAULT_RECIPIENT,
            thread_ts=post["ts"],
            text=sent,
            event_id=f"Ev{uuid.uuid4().hex}",
            blocks=blocks,
        )
        answered = await post_inbound(stack, SLACK_INBOUND_PATH, reply)
        assert answered.json() == {"status": "forwarded"}
        assert await asyncio.wait_for(task, timeout=15.0) == read
    assert not await is_pending(stack, stack.port_b, None, question)
