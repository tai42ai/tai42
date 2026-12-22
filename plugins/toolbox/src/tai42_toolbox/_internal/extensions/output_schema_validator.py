"""Runtime validation for the ``output_schema`` tool extension.

Calls the wrapped tool, then validates its result against the configured JSON
Schema with tai42-kit's faithful draft-2020-12 validator. A conforming result is
handed on; a mismatch raises ``JsonSchemaValidationError`` (carrying the
JSON-path of the first offending node) loudly, never a silent pass or degrade.
The composed signature the extension presents lives with its factory; this module
holds only the runner.
"""

import inspect
from collections.abc import Callable
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.secrets import contains_secrets, unwrap_secrets
from tai42_kit.utils.data.json_schema_util import validate_against_json_schema


async def enforce_output_schema(
    func: Callable[..., Any],
    name: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    schema: dict[str, Any],
) -> Any:
    """Run ``func``, the tool ``name``, and hand its result on once the value it answers matches ``schema``.

    A mismatch raises; the value of a result that carries a secret is not quoted in it.
    """
    result = func(*args, **kwargs)
    if inspect.isawaitable(result):
        result = await result

    def check(value: Any) -> None:
        validate_against_json_schema(unwrap_secrets(value), schema, redact_value=contains_secrets(value))

    return tai42_app.tools.checked_return(name, result, check)
