"""The redaction: the record of the placed values, where a value is found, the store's rewrite."""

from __future__ import annotations

import json
import os
import re
import stat
import time
from collections.abc import Callable, Collection
from pathlib import Path
from typing import NoReturn

import pytest

from tai42_agents.claude_code.engine.conversation_files import CLAUDE_CODE_DIRECTORY
from tai42_agents.claude_code.engine.redaction import (
    RedactionFailed,
    private_key_lines,
    read_placed_values,
    record_placed_values,
    redact_content,
    redact_owed,
    redact_store,
)

from ._claude_transcript_fake import ScriptedTranscript
from ._engine_conversation import SECRET
from ._session_home import enter_session_home

KEY = '{\n  "private_key": "-----BEGIN-----\\nab\\\\cd\\n-----END-----",\n  "owner": "é"\n}'


@pytest.fixture
def engine_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return enter_session_home(tmp_path / "home", monkeypatch)


@pytest.fixture
def home(engine_home: Path) -> Path:
    return engine_home.parent


@pytest.fixture
def record(engine_home: Path) -> Path:
    return engine_home / "placed-values"


def stored(home: Path, name: str, content: str | bytes) -> Path:
    path = home / CLAUDE_CODE_DIRECTORY / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


def redact_in_place(path: Path, values: Collection[str]) -> None:
    path.write_bytes(redact_content(path.read_bytes(), values))


# --- The record -----------------------------------------------------------------------------


def test_the_record_holds_each_value_once_and_no_name(engine_home: Path, record: Path) -> None:
    record_placed_values(engine_home, {"A_TOKEN": SECRET})
    record_placed_values(engine_home, {"A_TOKEN": SECRET, "ANOTHER": SECRET})
    assert record.read_text() == f'"{SECRET}"\n'
    assert read_placed_values(engine_home) == {SECRET}


def test_the_record_keeps_a_value_a_later_one_replaced(engine_home: Path) -> None:
    record_placed_values(engine_home, {"A_TOKEN": "first"})
    record_placed_values(engine_home, {"A_TOKEN": "second"})
    assert read_placed_values(engine_home) == {"first", "second"}


def test_a_value_of_several_lines_is_one_line_of_the_record(engine_home: Path, record: Path) -> None:
    record_placed_values(engine_home, {"A_KEY": KEY})
    assert record.read_text() == f"{json.dumps(KEY)}\n"
    assert read_placed_values(engine_home) == {KEY}


def test_the_record_is_its_owners_alone(engine_home: Path, record: Path) -> None:
    record_placed_values(engine_home, {"A_TOKEN": SECRET})
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert [path.name for path in record.parent.iterdir()] == ["placed-values"]


@pytest.mark.parametrize("values", [{}, {"A_TOKEN": ""}])
def test_no_value_writes_no_record(engine_home: Path, record: Path, values: dict[str, str]) -> None:
    record_placed_values(engine_home, values)
    assert not record.exists()
    assert read_placed_values(engine_home) == frozenset()


@pytest.mark.parametrize(
    ("line", "cause"),
    [
        ("not json", "JSONDecodeError: Expecting value: line 1 column 1 (char 0)"),
        ("1", "ValueError: a line is no JSON string"),
    ],
)
def test_a_record_that_does_not_parse_fails_naming_it(
    engine_home: Path, home: Path, record: Path, line: str, cause: str
) -> None:
    record.write_text(f'"{SECRET}"\n{line}\n')
    acts = (
        lambda: read_placed_values(engine_home),
        lambda: redact_owed(engine_home, home),
        lambda: record_placed_values(engine_home, {"A_TOKEN": "new"}),
    )
    for act in acts:
        with pytest.raises(RedactionFailed) as failure:
            act()
        assert failure.value.code == "transcript_redaction_failed"
        assert failure.value.message == str(failure.value) == f"{cause} at {record}"
    assert record.read_text() == f'"{SECRET}"\n{line}\n'


def test_a_record_that_cannot_be_read_fails_naming_it(engine_home: Path, record: Path) -> None:
    record.mkdir()
    with pytest.raises(RedactionFailed) as failure:
        read_placed_values(engine_home)
    assert str(failure.value) == f"IsADirectoryError: [Errno 21] Is a directory: '{record}' at {record}"


def test_a_record_that_cannot_be_written_fails_naming_it(tmp_path: Path) -> None:
    record = tmp_path / "no-home" / "placed-values"
    with pytest.raises(RedactionFailed) as failure:
        record_placed_values(tmp_path / "no-home", {"A_TOKEN": SECRET})
    assert str(failure.value) == (f"FileNotFoundError: [Errno 2] No such file or directory: '{record}.new' at {record}")


# --- One file -------------------------------------------------------------------------------


VALUE = 'é"\\\n/\t\U0001f600-end'


def quoted(content: str, quotings: int, *, ensure_ascii: bool) -> str:
    for _ in range(quotings):
        content = json.dumps(content, ensure_ascii=ensure_ascii)
    return content


def unquoted(content: str, quotings: int) -> str:
    for _ in range(quotings):
        content = json.loads(content)
    return content


@pytest.mark.parametrize("ensure_ascii", [False, True])
@pytest.mark.parametrize("quotings", [0, 1, 2, 3])
def test_a_value_is_found_at_any_depth_of_quoting_and_the_line_still_reads(
    tmp_path: Path, quotings: int, ensure_ascii: bool
) -> None:
    path = tmp_path / "copy.jsonl"
    content = quoted(f"before {VALUE} after", quotings, ensure_ascii=ensure_ascii)
    path.write_text(f"{json.dumps({'content': content}, ensure_ascii=ensure_ascii)}\n", encoding="utf-8")

    redact_in_place(path, {VALUE})

    assert unquoted(json.loads(path.read_text(encoding="utf-8"))["content"], quotings) == "before [REDACTED] after"


@pytest.mark.parametrize(
    "escape",
    [
        lambda body: body.replace("/", "\\/"),
        lambda body: re.sub(r"[-=e]", lambda character: f"\\u{ord(character[0]):04X}", body),
    ],
    ids=["a slash escaped", "any character under its code"],
)
@pytest.mark.parametrize("quotings", [1, 2])
def test_a_value_is_found_under_any_escape_a_json_writer_gives_it(
    tmp_path: Path, quotings: int, escape: Callable[[str], str]
) -> None:
    value = "a/b=c-e"
    path = tmp_path / "copy.jsonl"
    content = quoted(escape(json.dumps(f"before {value} after")), quotings - 1, ensure_ascii=True)
    path.write_text(f'{{"content": {content}}}\n')

    redact_in_place(path, {value})

    assert unquoted(json.loads(path.read_text())["content"], quotings - 1) == "before [REDACTED] after"


@pytest.mark.parametrize("quotings", [0, 1, 2])
def test_a_value_after_an_escaped_backslash_is_found_and_one_ending_in_backslashes_leaves_them(
    tmp_path: Path, quotings: int
) -> None:
    path = tmp_path / "copy.jsonl"
    path.write_text(json.dumps({"content": quoted('C:\\s3cr3t\\\\"', quotings, ensure_ascii=True)}))

    redact_in_place(path, {"s3cr3t\\\\"})

    assert unquoted(json.loads(path.read_text())["content"], quotings) == 'C:\\[REDACTED]\\\\"'


@pytest.mark.parametrize("content", ["\nab", "\u00e9ab", "\u00ebab"])
def test_a_value_is_not_found_in_an_escape(tmp_path: Path, content: str) -> None:
    path = tmp_path / "copy.jsonl"
    path.write_text(json.dumps({"content": content}))
    before = path.read_bytes()

    redact_in_place(path, {"nab", "9ab", "bab"})

    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("value", "line", "redacted"),
    [
        ('tok"', '{"content": "say tok"}\n', '{"content": "say [REDACTED]"}\n'),
        ('x"', '{"content": "a\\\\x"}\n', '{"content": "a\\\\[REDACTED]"}\n'),
    ],
)
def test_a_value_ending_in_a_quote_leaves_the_strings_own_quote_and_the_line_still_reads(
    tmp_path: Path, value: str, line: str, redacted: str
) -> None:
    path = tmp_path / "copy.jsonl"
    path.write_text(line)

    redact_in_place(path, {value})

    assert path.read_text() == redacted
    json.loads(path.read_text())


def test_a_quote_after_an_even_run_of_backslashes_is_the_strings_own(tmp_path: Path) -> None:
    path = tmp_path / "copy.jsonl"
    path.write_text('{"content": "a\\\\"}\n')
    before = path.read_bytes()

    redact_in_place(path, {'a"'})

    assert path.read_bytes() == before


@pytest.mark.parametrize("quotings", [1, 2])
def test_a_quote_under_its_odd_run_of_backslashes_is_found(tmp_path: Path, quotings: int) -> None:
    path = tmp_path / "copy.jsonl"
    content = quoted('say tok" end', quotings - 1, ensure_ascii=True)
    path.write_text(f"{json.dumps({'content': content})}\n")

    redact_in_place(path, {'tok"'})

    assert unquoted(json.loads(path.read_text())["content"], quotings - 1) == "say [REDACTED] end"


def test_a_value_holding_a_quote_is_found_as_written_in_a_file_that_is_no_json(tmp_path: Path) -> None:
    path = tmp_path / "snapshot.sh"
    path.write_text("export A='\"tok\"'\n")

    redact_in_place(path, {'"tok"'})

    assert path.read_text() == "export A='[REDACTED]'\n"


@pytest.mark.parametrize(
    ("value", "text", "quotings"),
    [
        ("tok_SECRET", "C:\\tok_SECRET end", 1),
        ("npm_A1b2C3", "dir\\npm_A1b2C3", 1),
        ("npm_A1b2C3", "dir\\npm_A1b2C3", 2),
        ("e9abc", "\\u00e9abc", 1),
    ],
)
def test_a_value_after_an_escaped_backslash_is_found_whatever_its_first_character_and_the_line_still_reads(
    tmp_path: Path, value: str, text: str, quotings: int
) -> None:
    path = tmp_path / "copy.jsonl"
    path.write_text(f"{json.dumps({'content': quoted(text, quotings - 1, ensure_ascii=True)})}\n")

    redact_in_place(path, {value})

    assert unquoted(json.loads(path.read_text())["content"], quotings - 1) == text.replace(value, "[REDACTED]")


def test_a_value_after_a_backslash_is_found_in_a_file_that_is_no_json(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("x\\rABC123\n")

    redact_in_place(path, {"rABC123"})

    assert path.read_text() == "x\\[REDACTED]\n"


def test_a_value_of_several_lines_is_found_whole_in_a_file_that_is_no_json(tmp_path: Path) -> None:
    path = tmp_path / "snapshot.sh"
    path.write_text("export A='line one\nline two'\n")

    redact_in_place(path, {"line one\nline two"})

    assert path.read_text() == "export A='[REDACTED]'\n"


def test_a_line_nested_past_the_parsers_depth_is_redacted(tmp_path: Path) -> None:
    depth = 100_000
    path = tmp_path / "copy.jsonl"
    path.write_text(f"{'[' * depth}{json.dumps(SECRET)}{']' * depth}\n")

    redact_in_place(path, {SECRET})

    assert path.read_text() == f'{"[" * depth}"[REDACTED]"{"]" * depth}\n'


def test_a_line_that_reads_as_json_only_in_another_encoding_is_searched_as_it_is(tmp_path: Path) -> None:
    path = tmp_path / "copy.jsonl"
    path.write_bytes(b'"\x00x""\x00')

    redact_in_place(path, {'x"'})

    assert path.read_bytes() == b'"\x00[REDACTED]"\x00'


KEY_LINES = ("M/IEvAbc+/0123456789", "/k9EWQ9876543210abcd", "dGFpbA")
PEM = "-----BEGIN PRIVATE KEY-----\n{}\n{}\n{}==\n-----END PRIVATE KEY-----\n".format(*KEY_LINES)
KEY_DOCUMENT = json.dumps({"type": "service_account", "private_key": PEM, "client_email": "a@example.com"}, indent=2)


@pytest.mark.parametrize(
    "value",
    [
        PEM,
        PEM.replace("\n", "\r\n"),
        KEY_DOCUMENT,
        KEY_DOCUMENT.replace("=", "\\u003d"),
        KEY_DOCUMENT.replace("/", "\\/"),
        KEY_DOCUMENT.replace("+", "\\u002B"),
        KEY_DOCUMENT.replace("\\n", "\\\\n"),
        json.dumps(KEY_DOCUMENT.replace("/", "\\/")),
    ],
)
def test_a_private_keys_lines_are_read_whole_however_its_document_escapes_them(value: str) -> None:
    assert private_key_lines(value) == set(KEY_LINES)


def test_a_value_with_no_private_key_has_no_line_of_one() -> None:
    assert private_key_lines(SECRET) == frozenset()


@pytest.mark.parametrize("placed", [("/", "/"), ("/", "\\/"), ("+", "\\u002B")])
@pytest.mark.parametrize("shown", [("/", "/"), ("/", "\\/"), ("+", "\\u002b")])
@pytest.mark.parametrize("quotings", [0, 1, 2])
def test_a_private_key_is_redacted_however_it_is_escaped(
    engine_home: Path, home: Path, placed: tuple[str, str], shown: tuple[str, str], quotings: int
) -> None:
    content = "".join(f"{number}\t{line}\n" for number, line in enumerate(KEY_DOCUMENT.replace(*shown).splitlines(), 1))
    expected = re.sub("|".join(re.escape(line.replace(*shown)) for line in KEY_LINES), "[REDACTED]", content)
    for _ in range(quotings):
        content, expected = json.dumps(content), json.dumps(expected)
    path = stored(home, "projects/1.jsonl", f"{json.dumps({'message': content})}\n")
    record_placed_values(engine_home, {"A_KEY": KEY_DOCUMENT.replace(*placed)})

    redact_owed(engine_home, home)

    assert json.loads(path.read_text()) == {"message": expected}


@pytest.mark.parametrize(
    "shown",
    [
        "".join(f"{number}\t{line}\n" for number, line in enumerate(KEY_DOCUMENT.splitlines(), 1)),
        KEY_DOCUMENT,
        json.dumps(PEM),
        PEM,
        "\n".join(PEM.splitlines()[:3]),
        json.dumps(KEY_DOCUMENT),
    ],
    ids=["numbered", "without its last line end", "the field", "the key", "its first lines", "quoted again"],
)
def test_a_private_key_is_redacted_however_its_file_was_shown(engine_home: Path, home: Path, shown: str) -> None:
    path = stored(home, "projects/1.jsonl", f"{json.dumps({'content': shown})}\n")
    record_placed_values(engine_home, {"A_KEY": f"{KEY_DOCUMENT}\n"})

    redact_owed(engine_home, home)

    expected = shown
    for line in KEY_LINES:
        expected = expected.replace(line, "[REDACTED]")
    assert "[REDACTED]" in expected
    assert json.loads(path.read_text()) == {"content": expected}


def test_a_private_key_whose_line_ends_are_escaped_twice_is_redacted(tmp_path: Path) -> None:
    document = KEY_DOCUMENT.replace("\\n", "\\\\n")
    path = tmp_path / "copy.jsonl"
    path.write_text(json.dumps({"content": f"2\t{document.splitlines()[2]}"}))

    redact_in_place(path, {document})

    expected = re.sub("|".join(map(re.escape, KEY_LINES)), "[REDACTED]", document.splitlines()[2])
    assert json.loads(path.read_text()) == {"content": f"2\t{expected}"}


def test_a_long_run_of_backslashes_is_searched_in_time_that_grows_with_its_length(tmp_path: Path) -> None:
    path = tmp_path / "copy.jsonl"
    content = "\\" * 80_000
    path.write_text(content)
    started = time.process_time()

    redact_in_place(path, {PEM})

    assert time.process_time() - started < 2
    assert path.read_text() == content


def test_a_long_line_that_does_not_read_as_json_is_searched_in_time_that_grows_with_its_length(
    tmp_path: Path,
) -> None:
    path = tmp_path / "copy.jsonl"
    torn = json.dumps({"content": [f"{'x' * 2_500} {SECRET} " for _ in range(4_000)]})[:-3]
    path.write_text(torn)
    started = time.process_time()

    redact_in_place(path, {SECRET})

    assert time.process_time() - started < 2
    assert path.read_text() == torn.replace(SECRET, "[REDACTED]")


@pytest.mark.parametrize("ensure_ascii", [False, True])
def test_a_json_line_is_redacted_and_still_parses(tmp_path: Path, ensure_ascii: bool) -> None:
    path = tmp_path / "copy.jsonl"
    lines = [{"type": "user", "content": f"before {KEY} after"}, {"type": "assistant", "content": "kept é"}]
    path.write_text("".join(f"{json.dumps(line, ensure_ascii=ensure_ascii)}\n" for line in lines))

    redact_in_place(path, {KEY})

    redacted = [json.loads(line) for line in path.read_text().splitlines()]
    assert redacted == [{"type": "user", "content": "before [REDACTED] after"}, lines[1]]


@pytest.mark.parametrize("ensure_ascii", [False, True])
def test_a_value_holding_the_line_ends_json_leaves_raw_is_found(
    engine_home: Path, home: Path, ensure_ascii: bool
) -> None:
    value = "é\x85b\N{LINE SEPARATOR}c\N{PARAGRAPH SEPARATOR}d"
    path = stored(home, "projects/1.jsonl", f"{json.dumps({'content': value}, ensure_ascii=ensure_ascii)}\n")
    record_placed_values(engine_home, {"A_KEY": value})

    redact_owed(engine_home, home)

    assert path.read_text(encoding="utf-8") == '{"content": "[REDACTED]"}\n'


def test_a_file_that_is_no_json_is_redacted_of_the_value_as_it_is(tmp_path: Path) -> None:
    path = tmp_path / "snapshot.sh"
    path.write_bytes(f"export A_KEY='{KEY}'\r\n".encode())
    redact_in_place(path, {KEY})
    assert path.read_bytes() == b"export A_KEY='[REDACTED]'\r\n"


def test_a_value_that_holds_another_is_replaced_whole(tmp_path: Path) -> None:
    path = tmp_path / "file"
    path.write_text("token-long token")
    redact_in_place(path, ["token", "token-long"])
    assert path.read_text() == "[REDACTED] [REDACTED]"


def test_the_file_beside_claude_codes_directory_is_redacted_with_what_a_killed_rewrite_left_of_it(
    engine_home: Path, home: Path
) -> None:
    record_placed_values(engine_home, {"A_TOKEN": SECRET})
    beside, left = home / ".claude.json", home / ".claude.json.redacting"
    for path in (beside, left):
        path.write_text(json.dumps({"env": {"A_TOKEN": SECRET}}))

    redact_owed(engine_home, home)

    assert json.loads(beside.read_text()) == {"env": {"A_TOKEN": "[REDACTED]"}}
    assert not [path for path in home.rglob("*") if path.is_file() and SECRET in path.read_text()]


def test_a_rewrite_keeps_the_files_mode(home: Path) -> None:
    path = stored(home, "projects/1.jsonl", SECRET)
    path.chmod(0o440)
    redact_store(home, {SECRET})
    assert stat.S_IMODE(path.stat().st_mode) == 0o440


def test_a_file_that_does_not_read_as_utf8_is_redacted(tmp_path: Path) -> None:
    path = tmp_path / "copy.jsonl"
    torn = json.dumps({"content": "kept é"}, ensure_ascii=False).encode()[:-3]
    path.write_bytes(torn + b"\n" + json.dumps({"content": f"\xff {VALUE}"}).encode() + b"\n")

    redact_in_place(path, {VALUE})

    assert path.read_bytes() == torn + b'\n{"content": "\\u00ff [REDACTED]"}\n'


def test_a_file_without_a_value_is_not_written(home: Path) -> None:
    content = b"nothing of it \xff"
    path = stored(home, "projects/1.jsonl", content)
    before = path.stat()
    redact_store(home, {SECRET})
    assert path.read_bytes() == content
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_a_file_that_cannot_be_read_fails_naming_it(home: Path) -> None:
    path = stored(home, "projects/1.jsonl", SECRET)
    path.chmod(0)
    with pytest.raises(RedactionFailed) as failure:
        redact_store(home, {SECRET})
    assert str(failure.value) == f"PermissionError: [Errno 13] Permission denied: '{path}' at {path}"


# --- The store ------------------------------------------------------------------------------


def test_the_walk_redacts_every_file_of_the_store_and_no_other(home: Path) -> None:
    files = [
        stored(home, name, b"\xff\x00" + SECRET.encode())
        for name in ("settings.json", "projects/-a/1.jsonl", "file-history/1/a@v1", "shell-snapshots/1.sh", "image")
    ]
    outside = home / "notes"
    outside.write_text(SECRET)

    redact_store(home, {SECRET})

    assert [path.read_bytes() for path in files] == [b"\xff\x00[REDACTED]"] * 5
    assert outside.read_text() == SECRET


def test_a_transcript_keeps_its_links_and_what_is_no_secret(home: Path, tmp_path: Path) -> None:
    script = ScriptedTranscript(tmp_path)
    script.user(f"1 us us-east-1 {KEY}")
    before = [json.loads(line) for line in script.path.read_text().splitlines()]

    redact_store(home, {KEY})

    before[0]["message"]["content"] = "1 us us-east-1 [REDACTED]"
    assert [json.loads(line) for line in script.path.read_text().splitlines()] == before


def test_the_walk_passes_what_is_no_regular_file(home: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text(SECRET)
    store = stored(home, "projects/1.jsonl", SECRET).parent
    (store / "link").symlink_to(outside / "file")
    (store / "directory").symlink_to(outside)
    (store / "dangling").symlink_to(outside / "gone")
    os.mkfifo(store / "pipe")

    redact_store(home, {SECRET})

    assert (store / "1.jsonl").read_text() == "[REDACTED]"
    assert (store / "link").is_symlink()
    assert (outside / "file").read_text() == SECRET


def test_the_walk_takes_up_a_rewrite_killed_before_its_rename(home: Path) -> None:
    path = stored(home, "projects/1.jsonl", SECRET)
    leftover = stored(home, "projects/1.jsonl.redacting", "[REDA")
    leftover.chmod(0o400)
    redact_store(home, {SECRET})
    assert path.read_text() == "[REDACTED]"
    assert list(path.parent.iterdir()) == [path]


def test_no_store_is_nothing_to_redact(home: Path) -> None:
    redact_store(home, {SECRET})
    assert not (home / CLAUDE_CODE_DIRECTORY).exists()


def test_a_directory_that_cannot_be_listed_fails_naming_it(home: Path) -> None:
    store = home / CLAUDE_CODE_DIRECTORY
    store.write_text("a file in the directory's place")
    with pytest.raises(RedactionFailed) as failure:
        redact_store(home, {SECRET})
    assert str(failure.value) == f"NotADirectoryError: [Errno 20] Not a directory: '{store}' at {store}"


def test_a_file_whose_sibling_cannot_be_written_fails_naming_it(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = stored(home, "projects/1.jsonl", SECRET)
    open_file = os.open

    def refuse_to_create(target: Path, flags: int, mode: int = 0o777) -> int:
        if flags & os.O_CREAT:
            raise PermissionError(13, "Permission denied", str(target))
        return open_file(target, flags, mode)

    monkeypatch.setattr(os, "open", refuse_to_create)
    with pytest.raises(RedactionFailed) as failure:
        redact_store(home, {SECRET})
    assert failure.value.code == "transcript_redaction_failed"
    assert failure.value.message == (f"PermissionError: [Errno 13] Permission denied: '{path}.redacting' at {path}")
    assert path.read_text() == SECRET


# --- The rewrite owed -----------------------------------------------------------------------


def test_an_owed_rewrite_is_paid_once(engine_home: Path, home: Path, record: Path) -> None:
    path = stored(home, "projects/1.jsonl", SECRET)
    record_placed_values(engine_home, {"A_TOKEN": SECRET})

    redact_owed(engine_home, home)

    assert path.read_text() == "[REDACTED]"
    assert not record.exists()


def test_nothing_is_rewritten_where_nothing_is_owed(engine_home: Path, home: Path) -> None:
    path = stored(home, "projects/1.jsonl", SECRET)
    redact_owed(engine_home, home)
    assert path.read_text() == SECRET


def test_a_rewrite_that_failed_stays_owed(engine_home: Path, home: Path, record: Path) -> None:
    blocked = stored(home, "projects/1.jsonl", SECRET)
    sibling = blocked.with_name("1.jsonl.redacting")
    sibling.mkdir()
    record_placed_values(engine_home, {"A_TOKEN": SECRET})

    with pytest.raises(RedactionFailed, match=rf" at {blocked}$"):
        redact_owed(engine_home, home)
    assert read_placed_values(engine_home) == {SECRET}

    sibling.rmdir()
    redact_owed(engine_home, home)
    assert blocked.read_text() == "[REDACTED]"
    assert not record.exists()


@pytest.mark.parametrize("recorded", [{}, {"A_TOKEN": "an-earlier-value"}])
def test_a_record_write_that_failed_leaves_no_value_once_the_rewrite_is_paid(
    engine_home: Path, home: Path, monkeypatch: pytest.MonkeyPatch, recorded: dict[str, str]
) -> None:
    record_placed_values(engine_home, recorded)

    def fail_to_sync(_: int) -> NoReturn:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as failing:
        failing.setattr(os, "fsync", fail_to_sync)
        with pytest.raises(RedactionFailed):
            record_placed_values(engine_home, {"A_TOKEN": SECRET})

    redact_owed(engine_home, home)

    assert [path.name for path in engine_home.iterdir()] == []


def test_a_record_that_cannot_be_removed_fails_naming_it(
    engine_home: Path, home: Path, record: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_placed_values(engine_home, {"A_TOKEN": SECRET})

    def refuse(self: Path, missing_ok: bool = False) -> NoReturn:
        raise OSError("the removal was refused")

    monkeypatch.setattr(Path, "unlink", refuse)
    with pytest.raises(RedactionFailed) as failure:
        redact_owed(engine_home, home)
    assert str(failure.value) == f"OSError: the removal was refused at {record}"
    assert record.exists()


def test_a_record_sibling_that_cannot_be_removed_fails_naming_it(engine_home: Path, home: Path, record: Path) -> None:
    record_placed_values(engine_home, {"A_TOKEN": SECRET})
    sibling = record.with_name("placed-values.new")
    sibling.mkdir()

    with pytest.raises(RedactionFailed, match=rf"^IsADirectoryError: .* at {sibling}$"):
        redact_owed(engine_home, home)
    assert not record.exists()
    assert sibling.is_dir()
