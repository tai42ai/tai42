"""The duplicate-code scan, over made-up trees."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest
from _tree_support import write_tree

from _whole_repo_checks.duplicate_code import find_duplicate_code
from _whole_repo_checks.node_tools import NodeToolError

_PYTHON = "\n".join(f"def double_{n}(first, second):\n    return first * {n} + second" for n in range(12)) + "\n"
_TYPESCRIPT = "\n".join(f"export const double{n} = (a: number, b: number) => a * {n} + b;" for n in range(12)) + "\n"
_SUITE = "', () => {\n" + "".join(f"  expect(double(a{n}, {n})).toBe(b{n});\n" for n in range(12)) + "});\n"


def _found_keys(root: Path) -> Counter[str]:
    return Counter(violation.key for violation in find_duplicate_code(root))


def keys_changed(root: Path, change: dict[str, str | None]) -> tuple[list[str], list[str]]:
    """The files of the keys ``change`` adds and of those it takes away; ``None`` removes a file."""
    before = _found_keys(root)
    for file in [file for file, text in change.items() if text is None]:
        (root / file).unlink()
    write_tree(root, {file: text for file, text in change.items() if text is not None})
    after = _found_keys(root)
    added, removed = after - before, before - after
    return sorted(key.split(": ")[1] for key in added), sorted(key.split(": ")[1] for key in removed)


def test_a_block_written_twice_is_found_in_each_language(tmp_path: Path) -> None:
    files = {
        "b.py": f"import os\n\n{_PYTHON}",
        "a.py": _PYTHON,
        "one.ts": _TYPESCRIPT,
        ".github/two.ts": _TYPESCRIPT,
    }
    found = {violation.place: violation for violation in find_duplicate_code(write_tree(tmp_path, files))}
    assert sorted(found) == [".github/two.ts:1", "a.py:1", "b.py:3", "one.ts:1"]
    assert re.fullmatch(r"clone [0-9a-f]{12}: a\.py", found["a.py:1"].key)
    assert found["b.py:3"].key == found["a.py:1"].key.replace("a.py", "b.py")
    assert found["b.py:3"].what == "24 lines, from `def double_0(first, second):`"
    assert found["one.ts:1"].key == found[".github/two.ts:1"].key.replace(".github/two.ts", "one.ts")


@pytest.mark.parametrize("other", ["b.tsx", "b.mjs", "b.cjs", "b.js", "b.jsx", "b.mts"])
def test_a_block_written_in_two_kinds_of_script_is_found(tmp_path: Path, other: str) -> None:
    script = _TYPESCRIPT if other.endswith(("tsx", "mts")) else _TYPESCRIPT.replace(": number", "")
    found = find_duplicate_code(write_tree(tmp_path, {"a.ts": script, other: script}))
    assert sorted(violation.place for violation in found) == ["a.ts:1", f"{other}:1"]


def test_a_block_that_stands_twice_in_one_file_is_counted_twice(tmp_path: Path) -> None:
    root = write_tree(tmp_path, {"a.py": f"{_PYTHON}\n\nHOME = {{}}\n\n\n{_PYTHON}"})
    [(key, count)] = _found_keys(root).items()
    assert (key.split(": ")[1], count) == ("a.py", 2)


def test_the_keys_stay_when_the_block_moves(tmp_path: Path) -> None:
    root = write_tree(tmp_path, {"a.py": _PYTHON, "b.py": _PYTHON})
    assert keys_changed(root, {"a.py": f"import os\n\nHOME = os.environ\n\n\n{_PYTHON}"}) == ([], [])


@pytest.mark.parametrize("file", ["a.test.ts", "b.test.ts"])
def test_the_keys_stay_when_the_line_a_block_starts_in_is_renamed_before_it(tmp_path: Path, file: str) -> None:
    root = write_tree(tmp_path, {"a.test.ts": f"describe('one{_SUITE}", "b.test.ts": f"describe('two{_SUITE}"})
    assert len(find_duplicate_code(root)) == 2
    assert keys_changed(root, {file: f"describe('a l\u00f6nger title{_SUITE}"}) == ([], [])


def test_a_violation_shows_the_whole_line_its_text_starts_on_in_its_own_file(tmp_path: Path) -> None:
    root = write_tree(tmp_path, {"a.test.ts": f"describe('one{_SUITE}", "b.test.ts": f"\n  describe('two{_SUITE}"})
    assert {violation.place: violation.what for violation in find_duplicate_code(root)} == {
        "a.test.ts:1": "14 lines, from `describe('one', () => {`",
        "b.test.ts:2": "14 lines, from `describe('two', () => {`",
    }


@pytest.mark.parametrize("file", ["a.test.ts", "b.test.ts"])
def test_a_comment_inside_one_script_changes_the_key_of_that_file_alone(tmp_path: Path, file: str) -> None:
    root = write_tree(tmp_path, {"a.test.ts": f"describe('one{_SUITE}", "b.test.ts": f"describe('two{_SUITE}"})
    commented = _SUITE.replace("{\n", "{\n  // Each pair, doubled.\n", 1)
    assert keys_changed(root, {file: f"describe('edited{commented}"}) == ([file], [file])


@pytest.mark.parametrize("removed", ["a.py", "b.py", "c.py"])
def test_a_copy_removed_takes_its_key_alone(tmp_path: Path, removed: str) -> None:
    root = write_tree(tmp_path, dict.fromkeys(("a.py", "b.py", "c.py"), _PYTHON))
    assert keys_changed(root, {removed: None}) == ([], [removed])


@pytest.mark.parametrize("added", ["0.py", "d.py"])
def test_a_copy_added_adds_its_key_alone(tmp_path: Path, added: str) -> None:
    root = write_tree(tmp_path, dict.fromkeys(("a.py", "b.py", "c.py"), _PYTHON))
    assert keys_changed(root, {added: _PYTHON}) == ([added], [])


def test_an_edit_inside_every_copy_changes_every_key(tmp_path: Path) -> None:
    root = write_tree(tmp_path, {"a.py": _PYTHON, "b.py": _PYTHON})
    edited = _PYTHON.replace("first * 5", "first - 5")
    assert keys_changed(root, {"a.py": edited, "b.py": edited}) == (["a.py", "b.py"], ["a.py", "b.py"])


def test_generated_bundled_and_ignored_files_are_left_out(tmp_path: Path) -> None:
    script = _TYPESCRIPT.replace(": number", "")
    files = {
        ".gitignore": "cache/\n",
        "a.py": _PYTHON,
        "generated.py": f"# Code generated by gen.py. DO NOT EDIT.\n{_PYTHON}",
        "cache/a.py": _PYTHON,
        "plugins/channel-web/src/web/public/page.js": script,
        "plugins/channel-web/src/web/studio/page.js": script,
    }
    assert find_duplicate_code(write_tree(tmp_path, files)) == []


def test_a_tree_with_no_source_is_refused(tmp_path: Path) -> None:
    with pytest.raises(NodeToolError, match="analyzed no files"):
        find_duplicate_code(write_tree(tmp_path, {"README.md": "Nothing here.\n"}))
