"""yaml_util: comment-preserving round-trip load/dump, the parse-once cache + the merge helper."""

import copy
import threading
from pathlib import Path

import pytest
import yaml

import tai42_kit.utils.data.yaml_util as yaml_util
from tai42_kit.time_testing import poll_until_blocking
from tai42_kit.utils.data.yaml_util import (
    ManifestParseCache,
    ManifestShapeError,
    ManifestTagError,
    dump_manifest,
    load_manifest,
    merge_and_dump_manifest,
    parse_manifest_expanded,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "manifest.yml"


def test_load_manifest_preserves_env_marker():
    doc = load_manifest("db:\n  host: !ENV DB_HOST\n  port: 5432\n")
    assert doc["db"]["host"] == "!ENV DB_HOST"
    assert doc["db"]["port"] == 5432


def test_load_manifest_empty_is_empty_mapping():
    assert load_manifest("") == {}
    assert dict(load_manifest("# only a comment\n")) == {}


def test_load_manifest_non_mapping_raises():
    with pytest.raises(ManifestShapeError):
        load_manifest("- a\n- b\n")


def test_commented_fixture_is_byte_stable_round_trip():
    src = _FIXTURE.read_text()
    assert dump_manifest(load_manifest(src)) == src


def test_env_tag_survives_round_trip_as_marker():
    doc = load_manifest("host: !ENV DB_HOST\n")
    out = dump_manifest(doc)
    # Emitted as a real !ENV tag, never the whole marker wrapped as a quoted
    # scalar (which would reload as literal text rather than a tag).
    assert "'!ENV DB_HOST'" not in out
    assert '"!ENV DB_HOST"' not in out
    assert "!ENV" in out
    assert load_manifest(out)["host"] == "!ENV DB_HOST"


def test_env_marker_with_special_chars_round_trips():
    # A marker value carrying YAML-significant characters (a colon, a default
    # expansion, a quote) must still emit as an !ENV tag and reload exactly.
    doc = load_manifest('host: !ENV "DB_HOST:-it\'s:default"\n')
    assert doc["host"] == "!ENV DB_HOST:-it's:default"
    out = dump_manifest(doc)
    assert "!ENV" in out
    assert load_manifest(out)["host"] == "!ENV DB_HOST:-it's:default"


def test_caller_authored_marker_string_emits_as_tag():
    # A marker string assigned directly onto the document (not produced by
    # load_manifest) must still dump back as a genuine !ENV tag.
    doc = load_manifest("host: placeholder\n")
    doc["host"] = "!ENV NEW_VAR"
    out = dump_manifest(doc)
    assert "host: !ENV NEW_VAR" in out
    assert load_manifest(out)["host"] == "!ENV NEW_VAR"


def test_sequences_indented_under_parent_key():
    out = merge_and_dump_manifest(defaults={"items": ["x", "y"]}, current=load_manifest(""), manifest={})
    lines = out.splitlines()
    assert lines[0] == "items:"
    assert lines[1] == "  - x"
    assert lines[2] == "  - y"


def test_merge_values_identical_to_shallow_dict_merge():
    defaults = {"a": 1, "b": 1}
    current = load_manifest("b: 2\nc: 2\n")
    manifest = {"c": 3}
    out = merge_and_dump_manifest(defaults, current, manifest)
    # defaults | current | manifest -> later sources win on conflict.
    assert dict(load_manifest(out)) == {"a": 1, "b": 2, "c": 3}


def test_merge_backfills_missing_defaults_only():
    current = load_manifest("kept: existing\n")
    out = merge_and_dump_manifest(defaults={"kept": "default", "added": "default"}, current=current, manifest={})
    parsed = load_manifest(out)
    assert parsed["kept"] == "existing"
    assert parsed["added"] == "default"


def test_merge_preserves_untouched_comments():
    src = _FIXTURE.read_text()
    current = load_manifest(src)
    # Edit one top-level key; every untouched key's comment must survive.
    out = merge_and_dump_manifest(defaults={}, current=current, manifest={"backend_module": "myapp.backend"})
    assert "myapp.backend" in out
    # A comment attached to an untouched, unrelated section is intact.
    assert "modules with on_startup / on_reload handlers" in out
    assert "registers the Storage provider" in out
    # The edited key kept its own trailing inline comment.
    assert "backend_module:" in out
    assert "# registers the agent backend" in out


def test_dump_manifest_preserves_env_marker_export_convention():
    # A dump/load cycle must keep marker strings satisfying the "!ENV <expr>"
    # convention.
    doc = load_manifest("a: !ENV ONE\nb:\n  c: !ENV TWO\n")
    exported = load_manifest(dump_manifest(doc))
    assert exported["a"] == "!ENV ONE"
    assert exported["b"]["c"] == "!ENV TWO"


# A blank line between a key and its block sequence is a comment token that the key and
# the sequence share; a writer holds a deep copy of the loaded document.
_BLANK_BEFORE_SEQUENCE = "plugins:\n\n- title: a\n"
_BLANK_BEFORE_SEQUENCE_DUMPED = "plugins:\n\n  - title: a\n"


def test_dump_manifest_twice_gives_the_same_text():
    document = copy.deepcopy(load_manifest(_BLANK_BEFORE_SEQUENCE))
    first = dump_manifest(document)
    second = dump_manifest(document)
    assert first == _BLANK_BEFORE_SEQUENCE_DUMPED
    assert second == first


def test_merge_and_dump_after_a_dump_of_the_same_document_reloads():
    # A write dumps the document it validated (resolving it) and then merges and dumps it.
    defaults = load_manifest(_BLANK_BEFORE_SEQUENCE)
    document = copy.deepcopy(defaults)
    document["mcp"] = [{"title": "server"}]
    dump_manifest(document)
    out = merge_and_dump_manifest(defaults, document, {})
    assert out == _BLANK_BEFORE_SEQUENCE_DUMPED + "mcp:\n  - title: server\n"
    assert load_manifest(out)["plugins"] == [{"title": "a"}]


def test_dump_manifest_twice_through_a_plain_container_gives_the_same_text():
    document = copy.deepcopy(load_manifest("top:\n  inner:\n    tags:\n\n    - t\n"))
    document["top"] = dict(document["top"])
    first = dump_manifest(document)
    assert first == "top:\n  inner:\n    tags:\n\n      - t\n"
    assert dump_manifest(document) == first


def test_dump_manifest_twice_behind_a_merge_key_gives_the_same_text():
    source = "entries:\n- &base\n  title: a\n  tags:\n\n  - t\n- <<: *base\n  title: b\n"
    document = copy.deepcopy(load_manifest(source))
    first = dump_manifest(document)
    assert dump_manifest(document) == first
    assert [entry["tags"] for entry in load_manifest(first)["entries"]] == [["t"], ["t"]]


def test_loads_and_dumps_from_concurrent_threads():
    src = _FIXTURE.read_text()
    errors: list[BaseException] = []
    outputs: list[str] = []

    def work() -> None:
        try:
            for _ in range(25):
                outputs.append(dump_manifest(load_manifest(src)))
        except Exception as exc:  # collected for the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    poll_until_blocking(lambda: not any(thread.is_alive() for thread in threads))
    assert errors == []
    assert outputs == [src] * 100


def _counted_parses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    parsed: list[str] = []
    real = yaml_util.load_manifest

    def counting(text: str):
        parsed.append(text)
        return real(text)

    monkeypatch.setattr(yaml_util, "load_manifest", counting)
    return parsed


def test_the_parse_cache_serves_one_document_per_text(monkeypatch: pytest.MonkeyPatch):
    parsed = _counted_parses(monkeypatch)
    cache = ManifestParseCache()

    first = cache.load("a: !ENV A\n")
    second = cache.load("a: !ENV A\n")

    assert first == {"a": "!ENV A"}
    assert second is first
    assert parsed == ["a: !ENV A\n"]


def test_the_parse_cache_parses_a_changed_text(monkeypatch: pytest.MonkeyPatch):
    parsed = _counted_parses(monkeypatch)
    cache = ManifestParseCache()

    assert cache.load("a: 1\n") == {"a": 1}
    assert cache.load("a: 2\n") == {"a": 2}
    assert cache.load("a: 1\n") == {"a": 1}

    assert parsed == ["a: 1\n", "a: 2\n", "a: 1\n"]


def test_the_parse_cache_raises_a_bad_text_and_keeps_the_last_good_one(monkeypatch: pytest.MonkeyPatch):
    parsed = _counted_parses(monkeypatch)
    cache = ManifestParseCache()
    good = cache.load("a: 1\n")

    with pytest.raises(ManifestShapeError):
        cache.load("- a\n")

    assert cache.load("a: 1\n") is good
    assert parsed == ["a: 1\n", "- a\n"]


# --- texts the runtime's YAML 1.1 read would turn into another type --------------------------------

_AMBIGUOUS_TEXTS = ["NO", "no", "on", "Off", "yes", "22:30", "190:20:30.15", "010", "1_000", "=", "<<", "null", "1.5"]


@pytest.mark.parametrize("text", _AMBIGUOUS_TEXTS)
def test_a_written_text_reads_back_as_the_same_text(text: str) -> None:
    document = load_manifest("kept: 1\n")
    document["env"] = {"VALUE": text, "LIST": [text]}
    document[text] = "key"

    dumped = dump_manifest(document)

    assert yaml.safe_load(dumped) == {"kept": 1, "env": {"VALUE": text, "LIST": [text]}, text: "key"}
    assert load_manifest(dumped) == document


def test_a_text_that_every_read_takes_as_text_stays_unquoted() -> None:
    document = load_manifest("")
    document.update({"a": "plain", "b": "http://host:80/x", "c": "y", "d": "12:99:x"})
    assert dump_manifest(document) == "a: plain\nb: http://host:80/x\nc: y\nd: 12:99:x\n"


def test_a_plain_value_written_by_hand_keeps_its_meaning() -> None:
    source = "a: NO\nb: 'NO'\nc: on  # note\nd: 22:30\ne: !!str 22:30\non: [no, \"no\"]\n"
    document = copy.deepcopy(load_manifest(source))
    document["added"] = "x"
    assert dump_manifest(document) == source + "added: x\n"
    assert document["a"] == "NO"


# --- a manifest that holds only comments -----------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "# mcp:\n#   - title: a\n",
        "# first\n\n# second, after a blank line\n",
        "\n  # indented\n# last line without an end",
        "---\n# under a document start\n",
    ],
)
def test_a_manifest_of_only_comments_keeps_them_through_the_first_write(source: str) -> None:
    document = load_manifest(source)
    assert document == {}
    comments = [line.strip() for line in source.splitlines() if line.strip().startswith("#")]

    untouched = dump_manifest(copy.deepcopy(document))
    assert yaml.safe_load(untouched) == {}
    assert [line.strip() for line in untouched.splitlines() if line.strip().startswith("#")] == comments

    written = merge_and_dump_manifest({"default": 1}, document, {"mcp": [{"title": "b"}]})
    assert yaml.safe_load(written) == {"default": 1, "mcp": [{"title": "b"}]}
    assert [line.strip() for line in written.splitlines() if line.strip().startswith("#")] == comments
    assert "mcp:\n  - title: b\n" in written


def test_parse_manifest_expanded_gives_a_markers_value(monkeypatch):
    monkeypatch.setenv("KEPT_VALUE", "kept")
    assert parse_manifest_expanded("token: !ENV ${KEPT_VALUE}\nname: app\n") == {"token": "kept", "name": "app"}


def test_parse_manifest_expanded_gives_a_variable_with_an_empty_default_its_value(monkeypatch):
    monkeypatch.setenv("KEPT_VALUE", "kept")
    monkeypatch.delenv("ABSENT_VALUE", raising=False)
    text = "set: !ENV ${KEPT_VALUE:}\nunset: !ENV ${ABSENT_VALUE:}\n"
    assert parse_manifest_expanded(text) == {"set": "kept", "unset": ""}


@pytest.mark.parametrize("written", ['"!ENV ${KEPT_VALUE}"', "'!ENV ${KEPT_VALUE}'", "|-\n  !ENV ${KEPT_VALUE}"])
def test_parse_manifest_expanded_gives_a_marker_written_as_text_its_value(monkeypatch, written):
    """Every reader of the document as written takes such a text for a reference, so its value is the variable's."""
    monkeypatch.setenv("KEPT_VALUE", "kept")
    text = f"token: {written}\n"
    assert load_manifest(text)["token"] == "!ENV ${KEPT_VALUE}"
    assert parse_manifest_expanded(text) == {"token": "kept"}


@pytest.mark.parametrize("text", ["", "# only a comment\n"])
def test_parse_manifest_expanded_of_a_text_without_a_value_is_an_empty_manifest(text):
    assert parse_manifest_expanded(text) == {}


def test_parse_manifest_expanded_returns_another_document_as_it_is():
    assert parse_manifest_expanded("- a\n- b\n") == ["a", "b"]


def test_parse_manifest_expanded_names_a_tag_fault_by_its_type_alone(monkeypatch):
    monkeypatch.setenv("KEPT_VALUE", "kept")
    with pytest.raises(ManifestTagError) as refused:
        parse_manifest_expanded("limit: !ENV tag:yaml.org,2002:int ${KEPT_VALUE}\n")
    assert str(refused.value) == "a value its YAML tag does not take (ValueError)"
    assert refused.value.__suppress_context__


def test_parse_manifest_expanded_passes_a_yaml_fault():
    with pytest.raises(yaml.YAMLError):
        parse_manifest_expanded("a: : :")
