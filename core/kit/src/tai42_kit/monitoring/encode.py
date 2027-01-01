r"""The one encoding of a recorded value: JSON text, secrets masked, markers rendered and reserved.

``encode_payload`` runs on the caller's thread, once per recorded input/output/metadata
value. ``json_bytes`` writes the JSON-native types and asks ``_Rendering`` for every other.

The reserved marker namespace (``RESERVED_KEY_PREFIX``): a marker object always renders
with its one key first, as ``{"$tai42_…``; inside a JSON string that text is escaped
(``{\"$tai42_…``) and never matches. So the count of ``{"$tai42_`` in the encoding equals
the markers ``_Rendering`` rendered exactly when the user data carries none; any surplus is a
user value carrying a marker-shaped object, refused loudly.
"""

from __future__ import annotations

import base64
import collections
import dataclasses
import enum
import ipaddress
import pathlib
import re
import uuid
from collections.abc import Callable
from datetime import date, time, timedelta
from decimal import Decimal
from typing import Any

from pydantic import AnyUrl, BaseModel
from pydantic.networks import _BaseMultiHostUrl
from pydantic_core import MultiHostUrl, Url
from tai42_contract.monitoring import PAYLOAD_REF_KEY, RESERVED_KEY_PREFIX, UNRECORDED_KEY
from tai42_contract.secrets import SECRET_PLACEHOLDER, SecretValue

from tai42_kit.monitoring.errors import MonitoringEncodeError
from tai42_kit.monitoring.refs import PayloadRefValue, UnrecordedValue
from tai42_kit.utils.json_bytes import json_bytes, nested_past

__all__ = ["BYTES_KEY", "UNENCODABLE_KEY", "MonitoringEncodeError", "encode_payload"]

# The writer's byte-string form ``{"$tai42_bytes": <base64>}``.
BYTES_KEY = RESERVED_KEY_PREFIX + "bytes"
# The writer's form of a field it could not encode ``{"$tai42_unencodable": <type qualname>}``.
UNENCODABLE_KEY = RESERVED_KEY_PREFIX + "unencodable"

# A door's answer is written to 254 containers inside one another. The answer lies inside at most three of the door's
# own, and a trace's answer puts a recorded value inside at most four.
_DEEPEST_RECORDED = 247

_MARKER_OPENING = '{"' + RESERVED_KEY_PREFIX
_IP_TYPES = (
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
)
_ONE_HOST_URL_TYPES = (AnyUrl, Url)
_MANY_HOST_URL_TYPES = (_BaseMultiHostUrl, MultiHostUrl)


def encode_payload(value: Any) -> str:
    """Encode ``value`` as JSON text, masking secrets and rendering the kit's markers.

    A ``SecretValue`` and the password of a pydantic URL value are written as ``SECRET_PLACEHOLDER``.

    Raises ``MonitoringEncodeError`` for a value of a type with no monitoring form or that
    cannot be read, an integer outside 64 bits, a lone surrogate, a value nested more than 247
    levels deep, or a user object whose first key starts with the reserved ``"$tai42_"`` prefix.
    """
    rendering = _Rendering()
    try:
        try:
            encoded = json_bytes(value, default=rendering)
        except MonitoringEncodeError:
            raise
        except TypeError:
            # The refusal may be a key's alone: every object is given text keys and the value is encoded once more.
            rendering = _Rendering(text_keys=True)
            encoded = json_bytes(_with_text_keys(value), default=rendering)
    except MonitoringEncodeError:
        raise
    except Exception as exc:
        raise MonitoringEncodeError(str(exc)) from exc
    if nested_past(encoded, _DEEPEST_RECORDED):
        raise MonitoringEncodeError(f"a value nested more than {_DEEPEST_RECORDED} levels deep is not recorded")
    text = encoded.decode()
    if text.count(_MARKER_OPENING) != rendering.markers:
        raise MonitoringEncodeError(
            f'value carries an object whose first key starts with the reserved prefix "{RESERVED_KEY_PREFIX}"; '
            "monitoring markers are written by the writer only"
        )
    return text


class _Rendering:
    """The JSON value of every type JSON does not know, counting the markers written."""

    def __init__(self, *, text_keys: bool = False) -> None:
        """``text_keys``: give every object inside a rendered value text keys."""
        self.markers = 0
        self._text_keys = text_keys

    def __call__(self, obj: Any) -> Any:
        """``obj``'s form; whatever its own code raises is the refusal's cause."""
        try:
            form = self._form(obj)
            return _with_text_keys(form) if self._text_keys else form
        except MonitoringEncodeError:
            raise
        except Exception as exc:
            raise MonitoringEncodeError(
                f"cannot encode a value of type {type(obj).__qualname__} for monitoring: {exc}"
            ) from exc

    def _form(self, obj: Any) -> Any:
        if isinstance(obj, (PayloadRefValue, UnrecordedValue, bytes, bytearray)):
            self.markers += 1
        return _form(obj)


def _with_text_keys(value: Any, holders: frozenset[int] = frozenset()) -> Any:
    """``value`` with text keys in every object; ``holders`` are the containers it lies in, by ``id``."""
    if not isinstance(value, (dict, list, tuple)):
        return value
    if id(value) in holders:
        raise MonitoringEncodeError(f"a {type(value).__qualname__} that holds itself cannot be encoded for monitoring")
    holders = holders | {id(value)}
    if isinstance(value, dict):
        return {_text_key(key): _with_text_keys(item, holders) for key, item in value.items()}
    return [_with_text_keys(item, holders) for item in value]


def _text_key(key: Any) -> Any:
    if key is None or isinstance(key, (str, int, float)):
        return key
    if isinstance(key, enum.Enum):
        return _text_key(key.value)
    if isinstance(key, (date, time)):
        return key.isoformat()
    if isinstance(key, uuid.UUID):
        return str(key)
    raise MonitoringEncodeError(f"cannot encode a key of type {type(key).__qualname__} for monitoring")


def _url_text(url: Any, passwords: list[str | None]) -> str:
    """``url`` as its text, each of its ``passwords``, given in their order, as the placeholder."""
    text = str(url)
    for password in passwords:
        if password:
            # The text writes a ``:`` and an ``@`` of a user or a password in percent codes, so the first match is the
            # password's own place.
            text = text.replace(f":{password}@", f":{SECRET_PLACEHOLDER}@", 1)
    return text


# A value is given the form of the first entry whose types hold it. Each model inside a model is written by its own
# class; a field its author covers with a serializer stays covered.
_FORMS: tuple[tuple[tuple[type[Any], ...], Callable[[Any], Any]], ...] = (
    ((date, time), lambda value: value.isoformat()),
    ((uuid.UUID,), str),
    ((PayloadRefValue,), lambda value: {PAYLOAD_REF_KEY: value.ref.model_dump(exclude_none=True)}),
    ((UnrecordedValue,), lambda _value: {UNRECORDED_KEY: True}),
    ((SecretValue,), lambda _value: SECRET_PLACEHOLDER),
    ((BaseModel,), lambda value: value.model_dump(mode="python", polymorphic_serialization=True)),
    ((Decimal,), str),
    ((timedelta,), timedelta.total_seconds),
    ((set, frozenset, collections.deque), list),
    ((bytes, bytearray), lambda value: {BYTES_KEY: base64.b64encode(value).decode()}),
    ((BaseException,), lambda value: {"error_type": type(value).__qualname__, "message": str(value)}),
    ((pathlib.PurePath,), str),
    ((re.Pattern,), lambda value: value.pattern),
    (_IP_TYPES, str),
    (_ONE_HOST_URL_TYPES, lambda value: _url_text(value, [value.password])),
    (_MANY_HOST_URL_TYPES, lambda value: _url_text(value, [host["password"] for host in value.hosts()])),
)
# The form of a value of exactly this type, found in one step.
_FORM_BY_TYPE: dict[type[Any], Callable[[Any], Any]] = {kind: form for types, form in _FORMS for kind in types}


def _form(obj: Any) -> Any:
    exact = _FORM_BY_TYPE.get(type(obj))
    if exact is not None:
        return exact(obj)
    if isinstance(obj, enum.Enum):
        return obj.value
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        names = (field.name for field in dataclasses.fields(obj) if not field.name.startswith("_"))
        # A field left out of ``__init__`` may not be set yet.
        return {name: getattr(obj, name) for name in names if hasattr(obj, name)}
    for types, form in _FORMS:
        if isinstance(obj, types):
            return form(obj)
    raise MonitoringEncodeError(f"cannot encode a value of type {type(obj).__qualname__} for monitoring")
