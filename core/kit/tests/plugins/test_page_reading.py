"""How the docs check reads a page: code apart from live text, every link found, in linear time."""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest

from tai42_kit.plugins import PluginDocsError, PluginSpecLoadError, parse_plugin_spec, validate_docs

_FRONT_MATTER = "---\ntitle: T\ndescription: D\n---\n\n"


def _check(body: str, *, first_party: bool = False) -> None:
    validate_docs({"docs/index.mdx": (_FRONT_MATTER + body).encode()}, first_party=first_party)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("```js` <script>x</script>", id="a fence line that holds a backtick opens none"),
        pytest.param("```\ncode\n````\n<script>x</script>", id="a longer fence closes"),
        pytest.param("~~~\n```\n~~~\n<script>x</script>", id="a fence of the other mark does not open inside"),
        pytest.param("- ```\n  code\n\n<script>x</script>", id="a fence ends with its list item"),
        pytest.param("> ```\n> code\n<script>x</script>", id="a fence ends with its quote"),
        pytest.param("[^1]: ```\n    code\n\n<script>x</script>", id="a fence ends with its footnote"),
        pytest.param("```\rcode\r```\r<script>x</script>", id="lines end in a carriage return"),
        pytest.param("one ` tick\n\n<script>x</script>\n\nanother ` tick", id="a span never leaves its paragraph"),
        pytest.param("# one ` tick\n<script>x</script> ` tick", id="a span never leaves its heading"),
        pytest.param("- one ` tick\n- <script>x</script> ` tick", id="a span never leaves its list item"),
        pytest.param("| a ` | <script>x</script> ` |\n|---|---|", id="a span never leaves its table cell"),
        pytest.param("one `` tick <script>x</script> ` tick", id="marks of two lengths make no span"),
        pytest.param("\\`<script>x</script>`", id="an escaped mark opens no span"),
        pytest.param("[a](https://x.example/b`c) <script>x</script> `", id="a mark inside an address"),
        pytest.param("[a]: https://x.example/`b\n<script>x</script> `", id="a mark inside a definition"),
        pytest.param("https://x.example/`b <script>x</script> `", id="a mark inside a bare address"),
        pytest.param("$a`b$ <script>x</script> `", id="a mark inside a formula"),
        pytest.param("    <script>x</script>", id="indented text is no code"),
    ],
)
def test_a_live_script_beside_false_code_marks_is_refused(body: str):
    with pytest.raises(PluginDocsError, match="HTML/JSX tag <script>"):
        _check(body)


@pytest.mark.parametrize(
    "body",
    [
        "```\n<script>x</script>\n```",
        "````\n```\n<script>x</script>\n```\n````",
        "~~~ js\n<script>x</script>\n~~~",
        "- item\n\n  ```\n  <script>x</script>\n  ```",
        "> ```\n> <script>x</script>\n> ```",
        "      ```\n<script>x</script>\n  ```",
        "```\n<script>x</script>",
        "a `<script>` b ``<script>`<script>`` c",
        "a `<script>\n[x](missing.mdx)` b",
        "| a |\n|---|\n| `<script>` |",
        "write \\[^ and `<script>` then ]",
    ],
)
def test_what_the_page_shows_as_code_is_left_out(body: str):
    _check(body)


_WAYS_TO_WRITE_A_LINK = [
    pytest.param("[x]({})", id="bare"),
    pytest.param("[x](<{}>)", id="in angle brackets"),
    pytest.param('[x]({} "title")', id="with a title"),
    pytest.param("[x]({} (title))", id="with a title in parentheses"),
    pytest.param("[x](\n  {}\n)", id="on a line of its own"),
    pytest.param("[a [b] c]({})", id="with brackets in its text"),
    pytest.param("[a\\] b]({})", id="with an escaped bracket in its text"),
    pytest.param("[`]`]({})", id="with code in its text"),
    pytest.param("[a\nb]({})", id="with its text on two lines"),
    pytest.param("[![i](https://x.example/i.png)]({})", id="around an image"),
    pytest.param("![x]({})", id="as an image"),
    pytest.param("[x][r]\n\n[r]: {}", id="by a definition"),
    pytest.param("[x][r]\n\n[r]:\n  {}", id="by a definition on two lines"),
    pytest.param("[x][r]\n\n[r]: <{}> 'title'", id="by a definition in angle brackets"),
    pytest.param("[x][r]\n\n> [r]: {}", id="by a definition in a quote"),
    pytest.param("[x][r]\n\n- [r]: {}", id="by a definition in a list"),
    pytest.param("[x][r]\n\n[a\\]b]: https://x.example\n[r]: {}", id="by the second of two definitions"),
    pytest.param("[x][a\\]b]\n\n[a\\]b]: {}", id="by a definition with an escaped bracket"),
    pytest.param('<Card title="x" href="{}">x</Card>', id="by a component"),
    pytest.param("<Card\n  title='x'\n  href='{}'\n>x</Card>", id="by a component on many lines"),
]


@pytest.mark.parametrize("written", _WAYS_TO_WRITE_A_LINK)
def test_a_script_link_is_refused_however_it_is_written(written: str):
    with pytest.raises(PluginDocsError, match="scheme"):
        _check(written.format("javascript:alert`1`"))


@pytest.mark.parametrize("written", _WAYS_TO_WRITE_A_LINK)
def test_a_dead_link_is_refused_however_it_is_written(written: str):
    for first_party in (True, False):
        with pytest.raises(PluginDocsError, match="not in the docs set"):
            _check(written.format("missing.mdx"), first_party=first_party)


@pytest.mark.parametrize("written", _WAYS_TO_WRITE_A_LINK)
def test_a_good_link_passes_however_it_is_written(written: str):
    _check(written.format("index.mdx"), first_party=True)


@pytest.mark.parametrize(
    "address", ["javascript&colon;x", "java&#115;cript:x", "java&#x73;cript:x", "javascript\\:x", "JavaScript:x"]
)
def test_a_script_address_is_read_through_its_escapes(address: str):
    with pytest.raises(PluginDocsError, match="scheme"):
        _check(f"[x]({address})")


def test_an_address_between_angle_brackets_keeps_the_scheme_rule():
    with pytest.raises(PluginDocsError, match="scheme"):
        _check("<javascript://x%0aalert(1)>")


def test_the_line_of_a_bad_link_is_named():
    with pytest.raises(PluginDocsError, match=r"docs/index\.mdx:8:"):
        _check("one\r\ntwo\rthree [x](missing.mdx)")


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("import a\n  from 'b'", id="its source on the next line"),
        pytest.param("import a,\n* as b\nfrom\n'c'", id="on many lines"),
        pytest.param("import a\n\nfrom 'b'", id="around a blank line"),
        pytest.param("import {\n  a,\n} from 'b'", id="its names on lines of their own"),
        pytest.param("import a /* c */ from 'b'", id="a comment inside"),
        pytest.param("import // c\na from 'b'", id="a comment before its names"),
        pytest.param("import a from /* c */ 'b'", id="a comment before its source"),
        pytest.param("import é from 'b'", id="a name outside A-Z"),
        pytest.param("import a\ufefffrom 'b'", id="a byte order mark for a space"),
        pytest.param("import from from 'b'", id="a name that reads from"),
        pytest.param("import * as a from'b'", id="no space before its source"),
        pytest.param("import 'b'", id="a source alone"),
        pytest.param("export async function a() \\{}", id="an async function"),
        pytest.param("export async /* c */ function a() \\{}", id="an async function, a comment inside"),
        pytest.param("export /* c */ const a = 1", id="an export, a comment inside"),
        pytest.param("export const a = 1", id="a constant"),
        pytest.param("export default a", id="a default"),
        pytest.param("export * from 'b'", id="all of a source"),
        pytest.param("export *\nas a from 'b'", id="all of a source under a name"),
    ],
)
def test_module_syntax_is_refused_however_it_is_written(body: str):
    with pytest.raises(PluginDocsError, match="`import`/`export`"):
        _check(body)


@pytest.mark.parametrize(
    "body",
    [
        "import the file\nfrom the menu",
        "import data from the table",
        'import the "big" file from the menu',
        "import https://x.example/a from the menu",
        "important: read this",
        "export async jobs and functions",
        "export constraints, letters and variables",
        "export **all** rows",
    ],
)
def test_prose_that_begins_with_a_module_word_passes(body: str):
    _check(body)


@pytest.mark.parametrize("name", ["$a", "_a", "éa", "Ωa", "名", "ⅷ", "℘a", "\U0001d49c"])
def test_a_tag_is_refused_whatever_letter_opens_its_name(name: str):
    for body in (f"a <{name}>b</{name}>", f"a <{name} b='c' />", f"a </{name}>"):
        with pytest.raises(PluginDocsError, match="HTML/JSX tag"):
            _check(body)


@pytest.mark.parametrize(
    "body",
    [
        "a <\fscript>b</\fscript>",
        "a <\vscript src='https://x.example' />",
        "a <\f \n\u00a0script>b</script>",
        "a <\ufeffscript>b</script>",
        "a <\f/script>",
        "a </ script>",
        "a </\nscript>",
        "> a <\f\n> script>b</script>",
        "- a <\f\n  script>b</script>",
        "a <>b</>",
        "a <\f>b",
        "a </\t>",
    ],
)
def test_a_tag_is_refused_whatever_space_stands_before_its_name(body: str):
    with pytest.raises(PluginDocsError, match="HTML/JSX tag"):
        _check(body)


@pytest.mark.parametrize(
    "body",
    [
        "a < b",
        "a <\tb",
        "a <\nb",
        "a < > b",
        "a <= b",
        "a <- b",
        "a \\<b> c",
        "a \\<> b",
        "a \\</b>",
        '\\<img src="missing.png">',
    ],
)
def test_an_angle_bracket_that_opens_no_tag_passes(body: str):
    _check(body)


@pytest.mark.parametrize("body", ["a \\\\<b>", "https://x.example/\\<b>", "`a\\`<b>`"])
def test_a_backslash_that_escapes_no_angle_bracket_hides_no_tag(body: str):
    with pytest.raises(PluginDocsError, match="HTML/JSX tag"):
        _check(body)


@pytest.mark.parametrize(
    "written",
    [
        "[x](<{}>)",
        "a [b\nc](\n<{}>\n'title') d",
        "![x](<{}>)",
        "[![i](<{}>)](<{}>)",
        "> - [x](<{}>)",
        "[x](index.mdx)[y](<{}>)",
        "[x][r]\n\n[r]: <{}>",
    ],
)
@pytest.mark.parametrize("address", ["index.mdx", "a page.mdx#b", "https://x.example/a b"])
def test_a_link_in_angle_brackets_is_no_tag(written: str, address: str):
    page = (_FRONT_MATTER + written.replace("{}", address)).encode()
    validate_docs({"docs/index.mdx": page, "docs/a page.mdx": page}, first_party=False)


@pytest.mark.parametrize(
    "opening",
    [
        pytest.param("](", id="no label"),
        pytest.param("[a] b](", id="a label closed before"),
        pytest.param("\\[a](", id="an escaped label"),
        pytest.param("`[`a](", id="a label opened in code"),
        pytest.param("$[$a](", id="a label opened in a formula"),
        pytest.param("[a [b](index.mdx) c](", id="a link around a link"),
        pytest.param("[a][b](", id="a label that is another's reference"),
        pytest.param("[^a](", id="a footnote's label"),
        pytest.param("https://x.example/[a](", id="a label inside an address"),
    ],
)
def test_a_tag_after_what_is_no_link_is_refused(opening: str):
    with pytest.raises(PluginDocsError, match="HTML/JSX tag <https>"):
        _check(f"{opening}<https:a onclick='b'>)\n\n[b]: index.mdx\n\n[^a]: c")


def _seconds(run: Callable[[], None]) -> float:
    best = float("inf")
    for _ in range(3):
        start = time.process_time()
        run()
        best = min(best, time.process_time() - start)
    return best


def _check_any(body: str) -> None:
    try:
        _check(body)
    except PluginDocsError:
        return


@pytest.mark.parametrize(
    "crafted",
    [
        pytest.param(lambda size: "[" * size, id="open brackets"),
        pytest.param(lambda size: "[a](https://x.example)\n" * (size // 22), id="links by line"),
        pytest.param(lambda size: "[a]: https://x.example\n" * (size // 23), id="definitions by line"),
        pytest.param(lambda size: "[](a (" * (size // 6) + ")", id="titles left open"),
        pytest.param(lambda size: "<a" * (size // 2), id="autolinks left open"),
        pytest.param(lambda size: "<" * size, id="mail autolinks left open"),
        pytest.param(lambda size: "</  " * (size // 4), id="closing tags left open"),
        pytest.param(lambda size: "<\f" + " " * size, id="a tag and spaces"),
        pytest.param(lambda size: "import" + " " * size, id="an import and spaces"),
        pytest.param(lambda size: "import a\n" * (size // 9), id="imports by line"),
        pytest.param(lambda size: "import a /*\n" * (size // 12), id="comments left open"),
        pytest.param(lambda size: "[a](<b c>" * (size // 9), id="links in angle brackets left open"),
        pytest.param(lambda size: "[a](<#b c>)" * (size // 11), id="links in angle brackets"),
        pytest.param(lambda size: "[^a]:" * (size // 10) + "\n    a" * (size // 12), id="footnotes in footnotes"),
        pytest.param(lambda size: "[^" + "\\" * size, id="a footnote label left open"),
        pytest.param(lambda size: "\\[^a" * (size // 4), id="escaped brackets before a caret"),
        pytest.param(lambda size: "> " * (size // 4) + "a" + "\na" * (size // 4), id="lines after nested quotes"),
    ],
)
def test_the_time_to_check_a_page_grows_with_its_size(crafted: Callable[[int], str]):
    small, large = crafted(12_000), crafted(96_000)
    # Eight times the page: a search that starts again at every mark would take sixty-four times as long.
    assert _seconds(lambda: _check_any(large)) < 24 * _seconds(lambda: _check_any(small)) + 0.05


def test_the_time_to_name_repeated_keys_grows_with_their_number():
    def parse(count: int) -> None:
        with pytest.raises(PluginSpecLoadError, match="duplicate mapping key"):
            parse_plugin_spec("{" + "".join(f"{number}, " for number in range(count)) + "0}")

    assert _seconds(lambda: parse(24_000)) < 16 * _seconds(lambda: parse(3_000))


def test_an_impossible_date_in_front_matter_names_the_page():
    page = b"---\ntitle: 2026-02-30\ndescription: D\n---\n\nbody\n"
    with pytest.raises(PluginDocsError, match=r"docs/index\.mdx: front matter is not valid YAML"):
        validate_docs({"docs/index.mdx": page}, first_party=False)


@pytest.mark.parametrize("key", ["1", "~", "2020-01-01"])
def test_front_matter_with_a_key_that_is_no_text_names_the_page(key: str):
    page = f"---\n{key}: x\ntitle: T\n---\n\nbody\n".encode()
    with pytest.raises(
        PluginDocsError, match=r"docs/index\.mdx: front matter must be exactly `title` and `description`"
    ):
        validate_docs({"docs/index.mdx": page}, first_party=False)


def test_front_matter_nested_too_deeply_names_the_page():
    page = f"---\ntitle: {'[' * 5000}\ndescription: D\n---\n\nbody\n".encode()
    with pytest.raises(PluginDocsError, match=r"docs/index\.mdx: front matter is nested too deeply"):
        validate_docs({"docs/index.mdx": page}, first_party=False)


@pytest.mark.parametrize("value", ["2026-02-30", '"\\UFFFFFFFF"', "!!int x", "!!timestamp x"])
def test_a_spec_value_that_cannot_be_built_names_the_file(value: str):
    with pytest.raises(PluginSpecLoadError, match=r"wheel\.yml"):
        parse_plugin_spec(f"spec_version: 1\nversion: {value}\n", source="wheel.yml")
