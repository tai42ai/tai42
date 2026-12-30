"""A thing's own values over the installation's: the shape they are declared in, and how they win.

A thing's own value, where set, wins; where unset, the installation's value applies.

A settings class whose fields have rules a thing's own values must hold too names them in an
``own_rules: ClassVar[OwnRules]``: functions, each of which takes the settings and returns the
settings it accepts, or raises ``ValueError``. The class's validators hold the same rules.
"""

from collections.abc import Callable, Iterable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model

from tai42_kit.settings.base import TaiBaseSettings
from tai42_kit.typed_stored_refs import field_annotation

# The rules of one settings class, applied in order.
type OwnRules = tuple[Callable[[Any], Any], ...]


def own_model_of(settings_class: type[TaiBaseSettings], fields: Iterable[str] | None = None) -> type[BaseModel]:
    """The shape of a thing's own values over ``settings_class``: its fields, or only ``fields``, each one optional.

    A field keeps its type, constraints and description; unset or ``None`` leaves the installation's
    value. An unknown key is refused. Raises ``KeyError`` for a name in ``fields`` the class does not have.
    """
    declared = settings_class.model_fields
    own: dict[str, Any] = {
        name: (field_annotation(declared[name]) | None, Field(default=None, description=declared[name].description))
        for name in (declared if fields is None else fields)
    }
    return create_model(
        f"Own{settings_class.__name__}",
        __config__=ConfigDict(extra="forbid"),
        __module__=settings_class.__module__,
        **own,
    )


def own_over[S: TaiBaseSettings](installation: S, own: BaseModel | None) -> S:
    """``installation`` with the values ``own`` sets laid over it, held to the class's ``own_rules``.

    Raises ``ValueError``, in the rule's own words, where the values together break one.
    """
    # Read off the model, not dumped: a value that is itself a model stays one.
    values = {} if own is None else {name: value for name, value in own if value is not None}
    if not values:
        return installation
    settings = installation.model_copy(update=values)
    for rule in getattr(type(installation), "own_rules", ()):
        settings = rule(settings)
    return settings
