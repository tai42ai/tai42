"""How a timeout and a key reach the HTTP clients of Ollama's chat and embedding models.

Ollama's classes declare neither: both travel in the options of their HTTP clients or in the address.
"""

from collections.abc import Mapping
from typing import Any

from tai42_kit.llm._carry import NO_KEY, is_blank, refuse_twice, set_client_option

# The containers whose entries reach Ollama's HTTP clients: shared, then per client.
OLLAMA_CLIENT_OVERRIDES = ("sync_client_kwargs", "async_client_kwargs")


def ollama_client_options(provider: str, kwargs: dict[str, Any]) -> None:
    """Move ``timeout`` and ``api_key`` into Ollama's ``client_kwargs`` (its HTTP clients' options).

    ``api_key`` becomes a bearer ``authorization`` header; credentials in the ``base_url`` (with or
    without a scheme) become the ``Authorization`` header the library's own ``parse_url_with_auth`` gives
    them, set here too so that a per-client override holding its own headers keeps them. The same option
    set another way — in ``client_kwargs`` or a per-client ``sync_client_kwargs`` / ``async_client_kwargs``
    (header names compared without letter case), or as both an ``api_key`` and address credentials — is
    refused as given twice, so the sync and the async client never send different values. The stand-in
    key (:data:`NO_KEY`) is the exception: a client given a key keeps it, and one given none gets the stand-in.
    """
    if "timeout" in kwargs:
        set_client_option(
            provider,
            kwargs,
            ("client_kwargs", "timeout"),
            kwargs.pop("timeout"),
            flat="timeout",
            also=OLLAMA_CLIENT_OVERRIDES,
        )
    address_key = _address_authorization(kwargs)
    if "api_key" in kwargs:
        if address_key is not None:
            refuse_twice(provider, "api_key", "base_url")
        api_key = kwargs.pop("api_key")
        key, flat, stand_in = f"Bearer {api_key}", "api_key", api_key == NO_KEY
    elif address_key is not None:
        key, flat, stand_in = address_key, "base_url", False
    else:
        return
    set_client_option(
        provider,
        kwargs,
        ("client_kwargs", "headers", "authorization"),
        key,
        flat=flat,
        header=True,
        also=OLLAMA_CLIENT_OVERRIDES,
        keep=stand_in,
    )


def _address_authorization(kwargs: Mapping[str, Any]) -> str | None:
    """The ``Authorization`` value of the credentials in Ollama's ``base_url``, or ``None`` where it has none.

    The address is read with the library's own ``parse_url_with_auth``.
    """
    from langchain_ollama._utils import parse_url_with_auth  # pyright: ignore[reportMissingImports]

    _, url_auth = parse_url_with_auth(kwargs.get("base_url"))
    return url_auth["Authorization"] if url_auth else None


def ollama_key_elsewhere(kwargs: Mapping[str, Any]) -> bool:
    """Whether ``kwargs`` give both of Ollama's HTTP clients a key other than ``api_key``.

    Credentials in the ``base_url`` reach both. An ``authorization`` header reaches a client from its own
    override's headers, or from the shared ones where its override holds no headers.
    """
    if _address_authorization(kwargs) is not None:
        return True
    shared = kwargs.get("client_kwargs") or {}
    headers = [{**shared, **(kwargs.get(override) or {})}.get("headers") or {} for override in OLLAMA_CLIENT_OVERRIDES]
    return all(
        any(name.lower() == "authorization" and not is_blank(value) for name, value in own.items()) for own in headers
    )
