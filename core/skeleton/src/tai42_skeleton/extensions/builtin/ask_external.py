"""The ``ask_external`` builtin tool extension.

A tool extension extends a single tool (plugins extend the platform).
``ask_external`` is a TRANSFORMER: it wraps a tool that builds an external
resource from a ``callback_url`` and returns that resource's URL, presenting a
composed signature that drives the human-in-the-loop ``ask`` external flow.
The wrapped tool's own inputs stay; the injected control params ``question`` /
``answer_schema`` / ``timeout`` are added, and ``callback_url`` is hidden (the
platform supplies it).

The ``verifier`` that authenticates the signed server-to-server callback is
AUTHOR-BOUND: it is supplied as extension config on the manifest ``extensions``
entry (``{"name": "ask_external", "config": {"verifier": {"verifier": <name>, "config": {...}}}}``,
the inner value a :class:`~tai42_contract.hooks.TopicVerifierBinding`) and closed over
at build time — it is NEVER an LLM-facing tool param, so a calling agent can
neither drop nor forge the callback authentication.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from typing import Any, cast

from makefun import create_function
from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.extensions import ExtensionKind
from tai42_contract.hooks import TopicVerifierBinding
from tai42_contract.interactions import AskAnswer
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ComposedToolRef
from tai42_kit.utils.data import makefun_func_name
from tai42_kit.utils.off_loop_call import call_off_loop
from tai42_kit.utils.render import resolve_schema_body

from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.interactions.helper import ask

# Injected onto the composed signature — a tool param sharing one of these names
# would be silently shadowed, so a collision is rejected at wrap time. ``verifier``
# is deliberately absent: it is author-bound via extension config, never a param.
_CONTROL_PARAMS = ("question", "answer_schema", "timeout")

# The keys ``ask_external`` accepts in its author-supplied extension config.
_CONFIG_KEYS = frozenset({"verifier"})

# The declared settings: an optional ``verifier`` binding, nothing else.
_CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verifier": {
            **TopicVerifierBinding.model_json_schema(),
            "title": "Verifier",
            "description": "The webhook verifier that authenticates the signed callback, and its per-binding settings.",
        }
    },
    "additionalProperties": False,
}


def _author_verifier(raw: object) -> TopicVerifierBinding:
    """The author-bound verifier binding, validated at wrap time (manifest load and reload)."""
    try:
        return TopicVerifierBinding.model_validate(raw)
    except ValidationError as exc:
        raise TaiValidationError(
            f"ask_external config 'verifier' must be a {{'verifier': <name>, 'config': {{...}}}} binding: "
            f"{exc.errors()[0]['msg']}"
        ) from None


def _check_wrapped_params(params: Mapping[str, inspect.Parameter]) -> None:
    """Refuse a wrapped tool whose params cannot ride the composed signature."""
    if "callback_url" not in params:
        raise TaiValidationError("tool wrapped by ask_external must accept callback_url")
    for control in _CONTROL_PARAMS:
        if control in params:
            raise TaiValidationError(
                f"tool wrapped by ask_external must not define '{control}'; it collides with an injected control param"
            )
    # Every param is forwarded by keyword: the tool's own params ride the composed
    # signature (re-presented keyword-only, an open root's ``**extra`` kept last) into
    # ``**tool_kwargs``, and ``callback_url`` is passed by name in ``build``. A
    # positional-only param or ``*args`` cannot survive that round-trip and would crash
    # at call time — including a positional-only ``callback_url`` — so reject them
    # loudly at wrap time (checking ``callback_url`` too, not just the tool params).
    unsupported = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.VAR_POSITIONAL)
    for p in params.values():
        if p.kind in unsupported:
            raise TaiValidationError(
                f"tool wrapped by ask_external cannot use parameter '{p.name}' of kind {p.kind.description}; "
                "its params must be positional-or-keyword, keyword-only or a trailing **extra"
            )


def _composed_tools(extended_tool: str, kwargs: dict[str, Any]) -> list[ComposedToolRef]:
    """The tool an external question names: the wrapped one, with its own arguments."""
    arguments = {name: value for name, value in kwargs.items() if name not in _CONTROL_PARAMS}
    return [ComposedToolRef(name=extended_tool, site="the wrapped tool", tool_kwargs=arguments)]


@tai42_app.extensions.extension(
    kind=ExtensionKind.TRANSFORMER, name="ask_external", config_schema=_CONFIG_SCHEMA, tool_refs=_composed_tools
)
def ask_external(
    func: Callable[..., Any], name: str, description: str, config: dict[str, Any] | None = None
) -> Callable[..., Any]:
    """Wrap ``func`` into an external-question tool.

    ``func`` must accept a ``callback_url`` parameter and return the external URL
    the human visits (the helper enforces the http(s)-str check). The composed
    tool presents ``func``'s params minus ``callback_url``, plus ``question`` /
    ``answer_schema`` / ``timeout``, and ``func``'s ``**extra`` last; calling it opens the external interaction and
    blocks until the callback delivers the answer.

    ``config`` is the author-supplied extension config: its optional ``verifier``
    binds a webhook verifier to the callback so the signed answer is authenticated.
    It is closed over here, never surfaced as an LLM-facing param.
    """
    config = config or {}
    unknown = sorted(set(config) - _CONFIG_KEYS)
    if unknown:
        raise TaiValidationError(f"ask_external config has unknown key(s): {', '.join(unknown)}")
    verifier = _author_verifier(config["verifier"]) if "verifier" in config else None

    params = inspect.signature(func).parameters
    _check_wrapped_params(params)

    async def wrapper(
        *,
        question: str,
        answer_schema: TemplatedText | dict | None = None,
        timeout: float | None = None,
        **tool_kwargs,
    ):
        # An open root admits any key, so a caller can name the URL this extension supplies.
        if "callback_url" in tool_kwargs:
            raise TaiValidationError("'callback_url' is supplied by ask_external; a caller cannot pass it")

        async def build(callback_url: str) -> str:
            return await call_off_loop(func, callback_url=callback_url, **tool_kwargs)

        resolved_schema = await resolve_schema_body("ask_external answer_schema", answer_schema)
        answered = await ask(
            question,
            answer_format="external",
            schema=resolved_schema,
            timeout=timeout,
            link=build,
            verifier=verifier,
        )
        # A sync ask always answers with an ``AskAnswer``. The external system answers through
        # its callback, never over a channel, so no quote or params reach it: the answer is the
        # callback payload alone.
        if not isinstance(answered, AskAnswer):
            raise TypeError(f"a sync ask answered with {type(answered).__name__}, not an AskAnswer")
        return answered.answer

    # Composed signature: original params (minus callback_url) re-presented as
    # keyword-only so makefun forwards them by name into ``**tool_kwargs``, plus
    # the three control params, then the tool's ``**extra`` when its root is open.
    # ``verifier`` is NOT presented — it is author-bound via config and closed over
    # above. A concrete presented signature satisfies the transformer schema rule.
    extra = [p for p in params.values() if p.kind is inspect.Parameter.VAR_KEYWORD]
    composed = [
        p.replace(kind=inspect.Parameter.KEYWORD_ONLY)
        for p in params.values()
        if p.name != "callback_url" and p.kind is not inspect.Parameter.VAR_KEYWORD
    ]
    composed.extend(
        [
            inspect.Parameter("question", inspect.Parameter.KEYWORD_ONLY, annotation=str),
            inspect.Parameter(
                "answer_schema", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=TemplatedText | dict | None
            ),
            inspect.Parameter("timeout", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=float | None),
            *extra,
        ]
    )
    composed_sig = inspect.Signature(parameters=composed, return_annotation=Any)

    return create_function(
        func_signature=composed_sig,
        # makefun's ``func_impl`` is annotated ``Callable[[Any], Any]`` but it
        # drives the separate presented signature above; our keyword-only impl is
        # valid at runtime.
        func_impl=cast("Callable[[Any], Any]", wrapper),
        # A refused argument is told under this name.
        func_name=makefun_func_name(name),
        module_name=func.__module__,
        doc=description,
    )
