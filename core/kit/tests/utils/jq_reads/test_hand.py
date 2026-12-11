"""What a program is handed: its input and its variables narrowed to the keys it reads."""

from tai42_kit.utils.data.jq_reads import ReadSet, SourceReads, handed_variables, narrowed

_KEYS = SourceReads(frozenset({"a", "c"}), whole=False)


def test_an_object_is_narrowed_to_the_keys_read_in_its_own_order() -> None:
    assert list(narrowed({"c": 3, "b": 2, "a": 1}, _KEYS).items()) == [("c", 3), ("a", 1)]


def test_a_value_read_whole_or_not_a_source_or_not_an_object_is_handed_as_it_is() -> None:
    value = {"a": 1, "b": 2}
    assert narrowed(value, SourceReads(frozenset(), whole=True)) is value
    assert narrowed(value, None) is value
    assert narrowed([1, 2], _KEYS) == [1, 2]
    assert narrowed(None, _KEYS) is None


def test_every_variable_stays_bound_and_one_never_read_is_null() -> None:
    reads = ReadSet(document=None, fields={}, variables={"x": _KEYS}, fallback_reason=None)
    assert handed_variables({"x": {"a": 1, "b": 2}, "y": {"a": 1}}, reads) == {"x": {"a": 1}, "y": None}


def test_a_program_the_analysis_cannot_read_is_handed_every_variable_whole() -> None:
    reads = ReadSet.whole("'label'", document=True, fields=())
    values = {"x": {"a": 1, "b": 2}, "y": [1]}
    assert handed_variables(values, reads) == values
