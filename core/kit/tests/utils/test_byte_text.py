import pytest

from tai42_kit.utils.byte_text import byte_count_text


@pytest.mark.parametrize(("count", "text"), [(0, "0 bytes"), (1, "1 byte"), (2, "2 bytes"), (1024, "1024 bytes")])
def test_a_byte_count_reads_right_for_one_and_many(count: int, text: str) -> None:
    assert byte_count_text(count) == text
