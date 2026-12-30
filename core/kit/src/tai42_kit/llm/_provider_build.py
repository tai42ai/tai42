"""One provider's model as the kit builds it: its class, the connection a call reaches it over, and its build.

Each model kind (chat, embedding, classifier) holds one table of these by provider name, which both its build and
the settings of a call read.
"""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError, create_model
from pydantic_core import ErrorDetails

from tai42_kit.llm._carry import OWN_CHANNEL, field_names, is_blank, parameters
from tai42_kit.model_refusals import _rule_text


def _no_key_elsewhere(_given: Mapping[str, Any]) -> bool:
    return False


def _no_check(_given: Mapping[str, Any]) -> None:
    return None


def _no_clients(_model: Any) -> tuple[()]:
    return ()


@dataclass(frozen=True)
class Connection:
    """Where a provider's build sends a call and the key it sends there.

    ``channel`` names every setting that decides which server receives the request or by which path it travels:
    the address, a proxy, a transport or HTTP client of the caller's, and every container of HTTP-client options
    the library hands whole to its client. ``key`` names every setting the build takes its key under;
    ``key_elsewhere`` answers whether settings give the build its key in another form. ``check`` raises
    ``ValueError`` for given settings on a call's own channel that the build cannot keep the host's credentials
    off. A setting of ``channel`` or ``key`` is taken under its own name only, never inside ``model_kwargs``.
    """

    channel: frozenset[str]
    key: frozenset[str]
    key_elsewhere: Callable[[Mapping[str, Any]], bool] = _no_key_elsewhere
    check: Callable[[Mapping[str, Any]], None] = _no_check


def declared(model_cls: type[BaseModel], *names: str) -> frozenset[str]:
    """Every name ``model_cls`` accepts each of the fields ``names`` under, aliases included.

    A name ``model_cls`` declares no field for raises ``LookupError``: the library no longer takes it.
    """
    accepted: set[str] = set()
    for name in names:
        found = field_names(model_cls, name)
        if not found:
            raise LookupError(f"{model_cls.__name__} declares no field {name!r}")
        accepted |= found
    return frozenset(accepted)


# The account ids a provider's client looks up in the host's environment when it is given none, and sends as headers.
_ACCOUNT_IDS = ("organization", "project")


def _send_only(client: Any, headers: Mapping[str, str] | None, account_ids: Mapping[str, str | None]) -> None:
    """Make ``headers`` the whole of the custom headers ``client`` sends, and ``account_ids`` its account ids.

    The client took both from the host's environment when it was made, the custom headers merged under its own. It has
    no public way to drop such a header, and a copy of it reads the environment again. Which account ids it takes is
    read from its constructor.
    """
    if not hasattr(client, "_custom_headers"):
        raise LookupError(
            f"{type(client).__name__} holds no '_custom_headers': the host's custom headers would be sent"
        )
    client._custom_headers = dict(headers or {})
    taken = parameters(type(client).__init__)
    for name in _ACCOUNT_IDS:
        if name not in taken:
            continue
        if not hasattr(client, name):
            raise LookupError(f"{type(client).__name__} holds no {name!r}: the host's {name} would be sent")
        setattr(client, name, account_ids[name])


def _refuses(annotation: Any, value: Any) -> bool:
    """Whether a field declared as ``annotation`` refuses ``value``, a type of the library that fails on it included."""
    declared_as = create_model("Setting", __config__=ConfigDict(arbitrary_types_allowed=True), value=(annotation, ...))
    try:
        declared_as(value=value)
    except (ValidationError, TypeError, AttributeError):
        return True
    return False


@dataclass(frozen=True)
class ProviderBuild[M]:
    """How one provider's model is built: its class, its connection and its build from settings.

    ``library_names`` holds, for each flat setting the build hands to the library under another name, that name.
    ``connects`` is whether the built model opens connections, ``False`` for one that runs in this process.
    ``header_reading_clients`` gives every client a built model has that reads headers to send from the host's
    environment, each with the custom headers the model's settings give it.

    The class is imported when asked for: each provider's package is an optional extra. A ``model_kwargs`` entry
    named as a setting of the connection is refused: the class would move it into its field, unseen by a call's
    settings, which are read by name.
    """

    import_class: Callable[[], type[Any]]
    connection_of: Callable[[type[Any]], Connection]
    build_from: Callable[[type[Any], dict[str, Any]], M]
    library_names: Mapping[str, str] = field(default_factory=dict)
    connects: bool = True
    header_reading_clients: Callable[[M], Iterable[tuple[Any, Mapping[str, str] | None]]] = _no_clients

    def connection(self) -> Connection:
        """The connection a call reaches this provider's model over."""
        return self.connection_of(self.import_class())

    def setting_names(self, name: str) -> frozenset[str]:
        """Every name the build takes the setting ``name`` under."""
        model_cls, own_name = self.import_class(), self.library_names.get(name, name)
        accepted = field_names(model_cls, name) | field_names(model_cls, own_name) | {name, own_name}
        return accepted | {flat for flat, own in self.library_names.items() if own in accepted}

    def build(self, provider: str, kwargs: dict[str, Any]) -> M:
        """This provider's model built from ``kwargs``; ``provider`` is its name in a refusal.

        Under :data:`OWN_CHANNEL` its clients send the custom headers, the organization and the project of the
        settings, and none the host's environment sets.
        """
        model_cls = self.import_class()
        own_channel = kwargs.pop(OWN_CHANNEL, False)
        given = kwargs.get("model_kwargs")
        if given is not None:
            if not isinstance(given, Mapping):
                raise ValueError(f"{provider}: model_kwargs: must be an object of settings by their names")
            self._refuse_connection_settings_in(provider, model_cls, given)
        account_ids = {name: self._given(name, kwargs) for name in _ACCOUNT_IDS} if own_channel else {}
        with self.refusals_named(provider, kwargs):
            model = self.build_from(model_cls, kwargs)
            # Read in here: a library that makes its clients at first use refuses a setting only now.
            clients = list(self.header_reading_clients(model)) if own_channel else []
        for client, headers in clients:
            _send_only(client, headers, account_ids)
        return model

    def _given(self, name: str, settings: Mapping[str, Any]) -> Any:
        """The value ``settings`` give the setting ``name``, flat or inside ``model_kwargs``; ``None`` for none."""
        names = self.setting_names(name)
        places = (settings, settings.get("model_kwargs") or {})
        return next(
            (value for place in places for own, value in place.items() if own in names and not is_blank(value)), None
        )

    @contextmanager
    def refusals_named(self, provider: str, settings: Mapping[str, Any]) -> Iterator[None]:
        """Raise the library's refusal of ``settings`` as a ``ValueError`` naming the settings, with no value.

        The library's own text is not repeated where it may quote a value, as its validators' texts may.
        """
        try:
            yield
        except ValidationError as exc:
            refusals = dict.fromkeys(self._refusal(settings, error) for error in exc.errors(include_url=False))
            raise ValueError(f"{provider}: {'; '.join(refusals)}") from None
        except (TypeError, AttributeError, httpx.InvalidURL) as exc:
            raise ValueError(f"{provider}: {self._refused_value(settings, str(exc))}") from exc

    def _refusal(self, settings: Mapping[str, Any], error: ErrorDetails) -> str:
        """One validation error of the library as ``<setting>: <rule>``."""
        if not error["loc"]:
            return self._refused_value(settings, error["msg"])
        setting = self._setting_named(settings, str(error["loc"][0]))
        if error["type"] in ("value_error", "assertion_error"):
            return f"{setting}: its value is refused"
        return f"{setting}: {_rule_text(error)}"

    def _setting_named(self, settings: Mapping[str, Any], library_name: str) -> str:
        """The name in ``settings`` of what the library calls ``library_name``, its own where none is given."""
        accepted = field_names(self.import_class(), library_name) | {library_name}
        return next((name for name in settings if self.library_names.get(name, name) in accepted), library_name)

    def _refused_value(self, settings: Mapping[str, Any], text: str) -> str:
        """The refusal of a value the library failed on with ``text``, which names no field.

        The settings at fault are those whose declared type refuses their value, else those ``text`` names, else
        any of them.
        """
        fields = self.import_class().model_fields
        names = [
            name
            for name, value in settings.items()
            for own, info in fields.items()
            if self.library_names.get(name, name) in field_names(self.import_class(), own)
            and _refuses(info.annotation, value)
        ] or [name for name in settings if re.search(rf"\b{re.escape(name)}\b", text)]
        if len(names) == 1:
            return f"{names[0]}: its value is refused"
        return f"the value of one of these settings is refused: {', '.join(sorted(names or settings))}"

    def _refuse_connection_settings_in(self, provider: str, model_cls: type[Any], given: Mapping[str, Any]) -> None:
        connection = self.connection_of(model_cls)
        nested = sorted(name for name in given if name in connection.channel | connection.key)
        if nested:
            listed = ", ".join(f"model_kwargs[{name!r}]" for name in nested)
            raise ValueError(
                f"{provider}: {listed} cannot be given inside model_kwargs: "
                "a connection setting is given under its own name"
            )


def provider_build[M](builds: Mapping[str, ProviderBuild[M]], provider: str, kind: str) -> ProviderBuild[M]:
    """The build of ``provider`` in ``builds``, a table of ``kind`` models; an unknown provider raises."""
    try:
        return builds[provider]
    except KeyError:
        raise ValueError(f"Unsupported {kind} provider: '{provider}'") from None
