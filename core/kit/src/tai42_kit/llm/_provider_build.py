"""One provider's model as the kit builds it: its class, the connection a call reaches it over, and its build.

Each model kind (chat, embedding, classifier) holds one table of these by provider name, which both its build and
the settings of a call read.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from tai42_kit.llm._carry import field_names


def _no_key_elsewhere(_given: Mapping[str, Any]) -> bool:
    return False


def _no_check(_given: Mapping[str, Any]) -> None:
    return None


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


@dataclass(frozen=True)
class ProviderBuild[M]:
    """How one provider's model is built: its class, its connection and its build from settings.

    The class is imported when asked for: each provider's package is an optional extra. A ``model_kwargs`` entry
    named as a setting of the connection is refused: the class would move it into its field, unseen by a call's
    settings, which are read by name.
    """

    import_class: Callable[[], type[Any]]
    connection_of: Callable[[type[Any]], Connection]
    build_from: Callable[[type[Any], dict[str, Any]], M]

    def connection(self) -> Connection:
        """The connection a call reaches this provider's model over."""
        return self.connection_of(self.import_class())

    def build(self, provider: str, kwargs: dict[str, Any]) -> M:
        """This provider's model built from ``kwargs``; ``provider`` is its name in a refusal."""
        model_cls = self.import_class()
        if given := kwargs.get("model_kwargs"):
            self._refuse_connection_settings_in(provider, model_cls, given)
        return self.build_from(model_cls, kwargs)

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
