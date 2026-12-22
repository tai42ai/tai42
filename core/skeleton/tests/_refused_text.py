"""The two characters JSON text can escape and ``jsonb`` cannot hold, each with the error Postgres refuses it with."""

from __future__ import annotations

import pytest
from psycopg.errors import InvalidTextRepresentation, UntranslatableCharacter

each_refused_text = pytest.mark.parametrize(
    ("text", "refusal"),
    [
        pytest.param("cut\x00off", UntranslatableCharacter, id="nul"),
        pytest.param("cut\ud83doff", InvalidTextRepresentation, id="lone-surrogate"),
    ],
)

__all__ = ["each_refused_text"]
