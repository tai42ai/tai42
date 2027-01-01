"""The decorators that hand a function to a library or to the platform's own registry, which then calls it."""

from __future__ import annotations

import ast
from fnmatch import fnmatchcase

from vulture.utils import get_decorator_name

# Each a pattern over ``@<dotted name>``; the caller of what one decorates does not name it. A decorator read off what a
# call gives, such as ``@http_surface().custom_route(...)``, has no dotted name: vulture names every such one ``@``, so
# none is told from another and none is listed. A function it decorates is judged as any function.
REGISTERED_BY = [
    "@field_validator",
    "@model_validator",
    "@field_serializer",
    "@model_serializer",
    "@computed_field",
    "@*app.command",
    "@*app.callback",
    "@click.command",
    "@celery_app.task",
    "@operation",
    "@tai42_app.*",
    "@app.get",
    "@app.post",
    "@app.api_route",
    "@register_settings_reset",
    "@register_checkpoint_provider",
    "@pytest.*",
    "@mcp.tool",
    "@tool",
]


def is_registered(node: ast.AST) -> bool:
    """Whether ``node`` defines a function or class that one of :data:`REGISTERED_BY` decorates."""
    names = [get_decorator_name(decorator) for decorator in getattr(node, "decorator_list", [])]
    return any(fnmatchcase(name, pattern) for name in names for pattern in REGISTERED_BY)
