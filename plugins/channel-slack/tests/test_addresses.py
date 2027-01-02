"""Where a web address in a text begins and ends, and how it is wrapped as Slack's link."""

from __future__ import annotations

import pytest

from tai42_channel_slack.blocks import authored_mrkdwn


@pytest.mark.parametrize(
    ("text", "sent"),
    [
        ("Fill https://x.y/form, then reply", "Fill <https://x.y/form>, then reply"),
        ("Fill https://x.y/form.", "Fill <https://x.y/form>."),
        ("**[the form](https://x.y/form)**", "**[the form](<https://x.y/form>)**"),
        ("*https://x.y/form*", "*<https://x.y/form>*"),
        ("_https://x.y/form_ ~https://x.y/form~", "_<https://x.y/form>_ ~<https://x.y/form>~"),
        ('Open "https://x.y/form" now', 'Open "<https://x.y/form>" now'),
        ("See [https://x.y/form](https://x.y/form).", "See [<https://x.y/form>](<https://x.y/form>)."),
        ("Open “https://x.y/form” now", "Open “<https://x.y/form>” now"),
        ("See https://x.y/form; then reply", "See <https://x.y/form>; then reply"),
        ("ראו ב-https://x.y/form", "ראו ב-<https://x.y/form>"),
        ("Link:https://x.y/form", "Link:<https://x.y/form>"),
        ("[https://x.y/form]", "[<https://x.y/form>]"),
        ("«https://x.y/form»", "«<https://x.y/form>»"),
        ('{"link":"https://x.y/form"}', '{"link":"<https://x.y/form>"}'),
        ("{https://x.y/form}", "{<https://x.y/form>}"),
        ("请打开 https://x.y/form。谢谢", "请打开 <https://x.y/form>。谢谢"),
        ("打开 https://x.y/form\N{FULLWIDTH COMMA}然后回复", "打开 <https://x.y/form>\N{FULLWIDTH COMMA}然后回复"),
        ("https://x.y/form — it takes a minute", "<https://x.y/form> — it takes a minute"),
        ("(https://en.w.org/wiki/A_(b))", "(<https://en.w.org/wiki/A_(b)>)"),
        ("see http://wiki/page", "see <http://wiki/page>"),
        ("http://127.0.0.1:8080/a?b=c#d", "<http://127.0.0.1:8080/a?b=c#d>"),
        ("https://x.y/a and http://x.y/b", "<https://x.y/a> and <http://x.y/b>"),
        ("https://x.y/form\nthen reply", "<https://x.y/form>\nthen reply"),
        ("https://x.y/form\u3000then", "<https://x.y/form>\u3000then"),
    ],
)
def test_an_address_ends_where_its_text_does(text, sent):
    assert authored_mrkdwn(text) == sent


@pytest.mark.parametrize(
    "address",
    [
        "https://ja.wikipedia.org/wiki/レオナルド・ダ・ヴィンチ",
        "https://he.wikipedia.org/wiki/צה״ל",
        "https://he.wikipedia.org/wiki/תל־אביב",
        "https://fa.wikipedia.org/wiki/می‌خواهم",
        "https://en.wikipedia.org/wiki/Michelson\N{EN DASH}Morley_experiment",
        "https://fr.wikipedia.org/wiki/L\N{RIGHT SINGLE QUOTATION MARK}Équipe",
        "https://ca.wikipedia.org/wiki/Col·legi",
        "https://ja.wikipedia.org/wiki/東京\N{FULLWIDTH LEFT PARENTHESIS}曖昧さ回避\N{FULLWIDTH RIGHT PARENTHESIS}",
        "https://he.wikipedia.org/wiki/ירושלים",
        "https://münchen.example/straße",
        "https://例え.テスト/東京",
        "https://x.y/cafe\u0301",
    ],
)
@pytest.mark.parametrize(
    ("before", "after"), [("", ""), ("ראו ", "."), ("", "。"), ("「", "」を見て"), ("“", "”"), ("", " 🙂")]
)
def test_an_address_in_any_script_is_wrapped_whole(address, before, after):
    assert authored_mrkdwn(f"{before}{address}{after}") == f"{before}<{address}>{after}"


@pytest.mark.parametrize(
    ("text", "sent"),
    [
        ("https://x.y/form—it takes a minute", "<https://x.y/form—it> takes a minute"),
        ("https://ja.wikipedia.org/wiki/モーニング娘。", "<https://ja.wikipedia.org/wiki/モーニング娘>。"),
        ("https://en.wikipedia.org/wiki/Yahoo!", "<https://en.wikipedia.org/wiki/Yahoo>!"),
        ("the https://x.y/form's page", "the <https://x.y/form's> page"),
        ("https://x.y/a,https://x.y/b", "<https://x.y/a,https://x.y/b>"),
        ("请打开https://x.y/form谢谢", "请打开<https://x.y/form谢谢>"),
    ],
)
def test_a_text_that_reads_two_ways_is_read_one_way(text, sent):
    assert authored_mrkdwn(text) == sent


@pytest.mark.parametrize(
    ("trailing", "sent"),
    [
        ("?!.,:;*_~'", "?!.,:;*_~'"),
        ("&nbsp;", "&amp;nbsp;"),
        ("&copy;.", "&amp;copy;."),
        ("…", "…"),
        ("🙂", "🙂"),
        ("❤\ufe0f", "❤\ufe0f"),
        ("👩\u200d💻", "👩\u200d💻"),
        ("!\u0301", "!\u0301"),
        ("\u200f", "\u200f"),
        ("\N{FULLWIDTH LEFT PARENTHESIS}", "\N{FULLWIDTH LEFT PARENTHESIS}"),
    ],
)
def test_what_trails_an_address_is_not_part_of_it(trailing, sent):
    assert authored_mrkdwn(f"https://x.y/a{trailing}") == f"<https://x.y/a>{sent}"


def test_a_query_keeps_its_ampersands():
    assert authored_mrkdwn("https://x.y/q?a=1&b=2") == "<https://x.y/q?a=1&amp;b=2>"


def test_a_closing_bracket_closes_only_its_own_kind():
    assert authored_mrkdwn("「https://x.y/a(b」)") == "「<https://x.y/a(b>」)"


@pytest.mark.parametrize("text", ["use http:// or https://", "https://...", "(https://)"])
def test_a_scheme_alone_is_text(text):
    assert authored_mrkdwn(text) == text


@pytest.mark.parametrize(
    ("text", "sent"),
    [
        ("<https://x.y/form>", "<https://x.y/form>"),
        ("<https://x.y/form|the form>", "<https://x.y/form|the form>"),
        ("<https://x.y/form|R&D>", "<https://x.y/form|R&amp;D>"),
        ("<https://x.y/form|see https://x.y/docs>", "<https://x.y/form|see https://x.y/docs>"),
        ("<https://x.y/q?a=1&b=2>", "<https://x.y/q?a=1&amp;b=2>"),
        ("<https://x.y/a b>", "&lt;<https://x.y/a> b&gt;"),
        ("<https://ja.wikipedia.org/wiki/モーニング娘。>", "<https://ja.wikipedia.org/wiki/モーニング娘。>"),
    ],
)
def test_an_address_written_in_angle_brackets_is_the_link_as_written(text, sent):
    assert authored_mrkdwn(text) == sent


@pytest.mark.parametrize(
    ("text", "sent"),
    [
        ("Open `https://x.y/form` now", "Open `https://x.y/form` now"),
        ("```\ncurl https://x.y/form\n``` or https://x.y/b", "```\ncurl https://x.y/form\n``` or <https://x.y/b>"),
        ("`a & <b>`", "`a &amp; &lt;b&gt;`"),
        ("a lone ` before https://x.y/form", "a lone ` before <https://x.y/form>"),
    ],
)
def test_a_code_span_stays_as_typed(text, sent):
    assert authored_mrkdwn(text) == sent


@pytest.mark.parametrize(
    "text", ["Dana <dana@example.com>", "List<String>", "R&D", "<!channel>", "<@U1> @here #general"]
)
def test_a_text_without_an_address_is_only_escaped(text):
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    assert authored_mrkdwn(text) == escaped
