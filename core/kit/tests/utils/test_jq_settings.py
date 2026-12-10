"""The ``JQ_`` settings group: its defaults and the bounds it refuses."""

import pytest
from pydantic import ValidationError

from tai42_kit.utils.data.jq_util import JqSettings, jq_settings


def test_the_compiled_cache_holds_512_programs_by_default():
    assert JqSettings().compiled_cache_size == 512


def test_the_compiled_cache_size_is_read_from_its_env_var(monkeypatch):
    monkeypatch.setenv("JQ_COMPILED_CACHE_SIZE", "64")
    assert jq_settings().compiled_cache_size == 64


@pytest.mark.parametrize("size", ["0", "-1"])
def test_a_non_positive_compiled_cache_size_is_refused(monkeypatch, size):
    monkeypatch.setenv("JQ_COMPILED_CACHE_SIZE", size)
    with pytest.raises(ValidationError, match="compiled_cache_size") as exc:
        JqSettings()
    assert "greater than or equal to 1" in str(exc.value)
