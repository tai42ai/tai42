"""The plugin page's table of the ``claude_code`` settings: the names and defaults of the settings class."""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic.fields import FieldInfo

from tai42_agents.claude_code.settings import CONNECTIONS_SETTING, ENV_PREFIX, ClaudeCodeSettings

_PAGE = Path(__file__).resolve().parent.parent / "src" / "tai42_agents" / "docs" / "index.mdx"
_ROW = re.compile(rf"^\| `({ENV_PREFIX}\w+)` \| ([^|]+) \| [^|]+ \|$", re.MULTILINE)

# The platform reads this setting as a list of connection ids and the settings class as a list of
# {connection_id, env} objects: no entry satisfies both, so the page offers no row for it.
_SETTING_WITHOUT_A_ROW = CONNECTIONS_SETTING


def _written_default(field: FieldInfo) -> str:
    """A field's default as the table writes it: ``required``, ``unset``, or the value as JSON in a code span."""
    if field.is_required():
        return "required"
    default = field.get_default(call_default_factory=True)
    return "unset" if default is None else f"`{json.dumps(default)}`"


def test_the_table_holds_each_setting_and_its_default():
    defaults = {
        f"{ENV_PREFIX}{name.upper()}": _written_default(field)
        for name, field in ClaudeCodeSettings.model_fields.items()
    }
    del defaults[_SETTING_WITHOUT_A_ROW]

    rows = _ROW.findall(_PAGE.read_text(encoding="utf-8"))

    assert sorted(rows) == sorted(defaults.items())
