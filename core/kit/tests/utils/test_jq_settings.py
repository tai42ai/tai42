"""The ``JQ_`` settings group: its defaults and the bounds it refuses."""

import pytest
from pydantic import ValidationError

from tai42_kit.settings import registered_settings
from tai42_kit.utils.data.jq_util import JqSettings, jq_settings


def test_the_compiled_cache_holds_8_mib_of_program_source_by_default():
    assert JqSettings().compiled_cache_source_bytes == 8 * 1024 * 1024


def test_the_compiled_cache_bound_is_read_from_its_env_var(monkeypatch):
    monkeypatch.setenv("JQ_COMPILED_CACHE_SOURCE_BYTES", "65536")
    assert jq_settings().compiled_cache_source_bytes == 65536


@pytest.mark.parametrize("size", ["0", "-1"])
def test_a_non_positive_compiled_cache_bound_is_refused(monkeypatch, size):
    monkeypatch.setenv("JQ_COMPILED_CACHE_SOURCE_BYTES", size)
    with pytest.raises(ValidationError, match="compiled_cache_source_bytes") as exc:
        JqSettings()
    assert "greater than or equal to 1" in str(exc.value)


def test_the_compiled_cache_bound_changes_through_a_process_recycle():
    group = next(info for info in registered_settings() if info.name == "JqSettings")
    field = next(field for field in group.fields if field.name == "compiled_cache_source_bytes")
    assert field.env_var == "JQ_COMPILED_CACHE_SOURCE_BYTES"
    assert field.reload_class == "recycle"
