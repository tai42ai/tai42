"""What arq's own log line of a starting tool job says of the job's arguments: the placeholder of a secret.

arq writes the arguments' ``repr``, cut at a length, into the line itself and takes no text for it, so which of
them the tool's schema marks a secret cannot be told there and they are hidden whole.
"""

from __future__ import annotations

import re

from tai42_contract.secrets import SECRET_PLACEHOLDER
from tai42_kit.logging import register_record_redactor

from tai42_backend_arq.tasks import tool_execution

# Of arq's lines on a job only the one of its start opens a parenthesis after the function's name.
_START_MARKER = f":{tool_execution.__name__}("

# Greedy up to the line's last parenthesis, since an argument's text may hold the same tail.
_ARGUMENTS = re.compile(rf"({re.escape(_START_MARKER)}).*(\)(?: try=\d+)?(?: delayed=\d+\.\d+s)?)\Z", re.DOTALL)


def _hide_arguments(line: str) -> str:
    return _ARGUMENTS.sub(rf"\g<1>{SECRET_PLACEHOLDER}\g<2>", line)


def register_job_log_redaction() -> None:
    """Register the start line's rule with the kit's record redaction (replaces by name)."""
    register_record_redactor("arq-job-arguments", markers=(_START_MARKER,), redact=_hide_arguments)
