"""What a provider's model can carry: the shared check behind the chat and the embedding builders.

The kit's rule: each setting handed to a model builder reaches the provider — a connection setting is
configured on the provider's client, a generation setting is sent in its request — or the build
refuses it with ``ValueError`` naming it. No setting is dropped. What a provider carries is read from
its own client: the model class's declared fields (by name or alias) that it applies, plus, where the
model forwards its ``model_kwargs`` into the SDK call it makes, the parameters that call accepts. The
same setting given twice (under two names, or once directly and once in a client option) is refused
naming both, never collapsed to one value.
"""

import inspect
from collections.abc import Callable, Collection, Mapping
from typing import Any

from pydantic import AliasChoices, BaseModel
from pydantic.fields import FieldInfo

# What a model forwards through ``model_kwargs``: a fixed set of names, ``None`` for any name, or a
# function of the class, the declared kwargs and the forwarded ``model_kwargs`` that names the set for
# the SDK call that model will make.
type Forwardable = frozenset[str] | Callable[[type[BaseModel], dict[str, Any], dict[str, Any]], frozenset[str]] | None

# Sent as the key of a call that sets its own channel and no key; a key-less server ignores it.
NO_KEY = "no-key"

# Set by the kit alone, among the settings of a call that sets its own channel: the build takes it out and keeps the
# custom headers, the organization and the project the host's environment sets off the model's clients.
OWN_CHANNEL = "own_channel"


def _field_names(name: str, info: FieldInfo) -> frozenset[str]:
    """The names one field is accepted by: its own and its aliases."""
    names = {name}
    if isinstance(info.alias, str):
        names.add(info.alias)
    if isinstance(info.validation_alias, str):
        names.add(info.validation_alias)
    elif isinstance(info.validation_alias, AliasChoices):
        names.update(choice for choice in info.validation_alias.choices if isinstance(choice, str))
    return frozenset(names)


def declared_names(model_cls: type[BaseModel]) -> frozenset[str]:
    """Every name ``model_cls`` accepts at construction: its fields and their aliases."""
    return frozenset[str]().union(*(_field_names(name, info) for name, info in model_cls.model_fields.items()))


def field_names(model_cls: type[BaseModel], name: str) -> frozenset[str]:
    """Every name of the field ``model_cls`` accepts ``name`` for; empty where it accepts no such name."""
    for field, info in model_cls.model_fields.items():
        names = _field_names(field, info)
        if name in names:
            return names
    return frozenset()


def parameters(*calls: Callable[..., Any]) -> frozenset[str]:
    """The keyword parameters the SDK ``calls`` accept (their signatures are the authority)."""
    return frozenset(
        name
        for call in calls
        for name, parameter in inspect.signature(call).parameters.items()
        if name != "self" and parameter.kind in (parameter.KEYWORD_ONLY, parameter.POSITIONAL_OR_KEYWORD)
    )


def refuse(provider: str, names: Collection[str], *, model: str = "chat model") -> None:
    """Refuse the settings ``names`` that ``provider``'s ``model`` can carry neither way."""
    if names:
        listed = ", ".join(repr(name) for name in sorted(names))
        raise ValueError(
            f"{provider}: {listed} cannot reach the provider: its {model} neither applies nor sends such a setting"
        )


def refuse_twice(provider: str, first: str, second: str) -> None:
    """Refuse one setting given twice, as ``first`` and as ``second``."""
    raise ValueError(f"{provider}: {first!r} and {second!r} are the same setting given twice; give only one")


def _refuse_fields_given_twice(
    provider: str, model_cls: type[BaseModel], flat: Collection[str], nested: Collection[str]
) -> None:
    """Refuse a field of ``model_cls`` given under two of its names, ``flat`` or ``nested`` in ``model_kwargs``.

    A ``model_kwargs`` inside ``model_kwargs`` is a parameter of the call it is forwarded to, not the field again.
    """
    for field, info in model_cls.model_fields.items():
        if field == "model_kwargs":
            continue
        names = _field_names(field, info)
        places = [
            *sorted(names.intersection(flat)),
            *(f"model_kwargs[{name!r}]" for name in sorted(names.intersection(nested))),
        ]
        if len(places) > 1:
            refuse_twice(provider, places[0], places[1])


def fields_lifted(provider: str, kwargs: Mapping[str, Any], model_cls: type[BaseModel]) -> dict[str, Any]:
    """``kwargs`` with each ``model_kwargs`` entry that names a field of ``model_cls`` given as that field."""
    nested = kwargs.get("model_kwargs") or {}
    _refuse_fields_given_twice(provider, model_cls, kwargs, nested)
    fields = declared_names(model_cls).intersection(nested) - {"model_kwargs"}
    if not fields:
        return dict(kwargs)
    rest = {name: value for name, value in nested.items() if name not in fields}
    return {**kwargs, **{name: nested[name] for name in fields}, "model_kwargs": rest}


def carried(
    provider: str,
    kwargs: Mapping[str, Any],
    model_cls: type[BaseModel],
    forwardable: Forwardable,
    *,
    unsent: frozenset[str] = frozenset(),
    model: str = "chat model",
) -> dict[str, Any]:
    """The constructor kwargs for ``model_cls``: declared names as given, the rest as ``model_kwargs``.

    ``forwardable`` names what the model's SDK call accepts through ``model_kwargs`` (``None``: any
    name, written into the request body; empty: the model forwards none). ``unsent`` names declared
    fields the model never applies; they are refused even where any other name is forwarded. A name
    given both directly and inside ``model_kwargs`` is refused as given twice, as is a field given under
    two of its names, and any ``model_kwargs`` entry the SDK call does not accept is refused with the rest.
    """
    declared = declared_names(model_cls) - unsent
    built = {key: value for key, value in kwargs.items() if key in declared}
    given = dict(built.pop("model_kwargs", None) or {}) if "model_kwargs" in declared else {}
    _refuse_fields_given_twice(provider, model_cls, kwargs, given)
    undeclared = {key: value for key, value in kwargs.items() if key not in declared and key not in unsent}
    for key in undeclared:
        if key in given:
            refuse_twice(provider, key, f"model_kwargs[{key!r}]")
    forwarded = {**given, **undeclared}
    allowed = forwardable(model_cls, built, forwarded) if callable(forwardable) else forwardable
    # An unsent name is refused given flat or inside the caller's ``model_kwargs`` (from which the
    # model would move it into the declared field it never reads).
    rejected = {key for key in kwargs if key in unsent} | {key for key in given if key in unsent}
    if allowed is not None:
        rejected |= {key for key in forwarded if key not in allowed}
    refuse(provider, rejected, model=model)
    if forwarded:
        built["model_kwargs"] = forwarded
    return built


def first_try_counted[M: BaseModel](model: M) -> M:
    """``model``, whose library counts the first try in ``max_retries``, set to try again as often as it was asked to.

    The given number is read off the built model, so the library has already judged it. One the library chose itself
    stands, as does a null one.
    """
    settings: Any = model
    if "max_retries" in settings.model_fields_set and settings.max_retries is not None:
        settings.max_retries += 1
    return model


def _option_path(path: tuple[str, ...]) -> str:
    return "".join([path[0], *(f"[{part!r}]" for part in path[1:])])


def set_client_option(
    provider: str,
    kwargs: dict[str, Any],
    path: tuple[str, ...],
    value: Any,
    *,
    flat: str,
    header: bool = False,
    also: tuple[str, ...] = (),
    keep: bool = False,
) -> None:
    """Set the client option ``kwargs[path[0]]…[path[-1]] = value`` for the flat setting ``flat``.

    ``header`` marks ``path[-1]`` as an HTTP header name in a header mapping, compared without letter
    case (HTTP header names are case-insensitive). ``also`` names other containers whose entries reach
    the same client (a per-client override of ``path[0]``, merged over it one level deep): one the caller
    set, holding its own ``path[1]`` where the path is deeper, gets the value too. A value the caller already set
    at that place in any of them is refused as the same setting given twice, or, with ``keep``, stands
    there while the other containers get ``value``; a null or empty one is no value and is replaced.
    """
    taken = client_option_taken(kwargs, path, header=header, also=also)
    if taken is not None and not keep:
        refuse_twice(provider, flat, taken)
    for container in (path[0], *also):
        if container != path[0] and not _holds(kwargs, (container, *path[1:-1])):
            continue
        if client_option_taken(kwargs, (container, *path[1:]), header=header) is not None:
            continue
        target = kwargs
        for part in (container, *path[1:-1]):
            target[part] = dict(target.get(part) or {})
            target = target[part]
        for key in [key for key in target if _same_option(key, path[-1], header=header)]:
            del target[key]
        target[path[-1]] = value


def client_option_taken(
    kwargs: Mapping[str, Any], path: tuple[str, ...], *, header: bool = False, also: tuple[str, ...] = ()
) -> str | None:
    """Where the caller already set the client option ``path`` in ``kwargs`` to a value, or ``None``.

    ``header`` and ``also`` read as :func:`set_client_option` reads them; a null or empty value is none.
    """
    for container in (path[0], *also):
        node: Any = kwargs.get(container) or {}
        for part in path[1:-1]:
            node = (node or {}).get(part) or {}
        taken = [
            key for key, value in node.items() if _same_option(key, path[-1], header=header) and not is_blank(value)
        ]
        if taken:
            return _option_path((container, *path[1:-1], taken[0]))
    return None


def is_blank(value: Any) -> bool:
    """Whether a setting's value is null or empty, which counts as the setting not given."""
    return value is None or value == ""


def _same_option(key: str, name: str, *, header: bool) -> bool:
    return key.lower() == name.lower() if header else key == name


def _holds(kwargs: Mapping[str, Any], parts: tuple[str, ...]) -> bool:
    """Whether the caller set ``kwargs[parts[0]]…[parts[-1]]``, whatever its value."""
    node: Any = kwargs
    for part in parts:
        if not isinstance(node, Mapping) or part not in node:
            return False
        node = node[part]
    return True
