"""The plugin page's table of the ``claude_code`` settings: the names and defaults of the settings class."""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic.fields import FieldInfo

from tai42_agents.claude_code.settings import ENV_PREFIX, ClaudeCodeSettings

_PAGE = Path(__file__).resolve().parent.parent / "src" / "tai42_agents" / "docs" / "index.mdx"
_ROW = re.compile(rf"^\| `({ENV_PREFIX}\w+)` \| ([^|]+) \| [^|]+ \|$", re.MULTILINE)


def _written_default(field: FieldInfo) -> str:
    """A field's default as the table writes it: ``required``, ``unset``, or the variable's value in a code span."""
    if field.is_required():
        return "required"
    default = field.get_default(call_default_factory=True)
    if default is None:
        return "unset"
    # A text setting's variable holds the text itself, never its JSON.
    return f"`{default if isinstance(default, str) else json.dumps(default)}`"


def test_the_table_holds_each_setting_and_its_default():
    defaults = {
        f"{ENV_PREFIX}{name.upper()}": _written_default(field)
        for name, field in ClaudeCodeSettings.model_fields.items()
    }

    rows = _ROW.findall(_PAGE.read_text(encoding="utf-8"))

    assert sorted(rows) == sorted(defaults.items())
