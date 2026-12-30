"""The ``ask_external`` transformer tool extension: wrap-time validation, the
composed concrete signature, a clean bind through the real apply site (proving
the transformer schema rule), and an end-to-end answer delivered via the helper.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastmcp.exceptions import ValidationError
from fastmcp.tools.function_tool import FunctionTool
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AskAnswer, InteractionResponse
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ComposedToolRef
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils.render import SchemaBodyError

from tai42_skeleton.config.service.serving_side import ServingSideChecks
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.extensions.builtin.ask_external import ask_external
from tai42_skeleton.interactions import InteractionStore
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions.ask import validate as validate_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.marketplace.compat import CorePluginBootError

from .._deployment_settings import set_public_base_url
from .._fakes.mcp_surface import clean_server
from .._fakes.template_renderer import FakeTemplateRenderer
from .._interactions_store import await_add_event, configure_interactions_store

_BUILTIN_MODULE = "tai42_skeleton.extensions.builtin.ask_external"


pytestmark = pytest.mark.usefixtures(clean_server.__name__)


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


async def _answer_first_add(fake_redis, store: InteractionStore, answer) -> None:
    """Wait for the add event, then record ``answer`` for that interaction."""
    iid, gid = await await_add_event(fake_redis, store)
    await store.record_answer(
        fake_redis,
        InteractionResponse(
            interaction_id=iid,
            answer=answer,
            answered_by="system:external-callback",
            answered_at=datetime.now(UTC),
        ),
        gid,
        reply_ttl=60,
    )


# -- wrap-time validation ----------------------------------------------------


def test_wrap_requires_callback_url():
    async def no_cb(*, city: str) -> str:
        return "https://x.example"

    with pytest.raises(TaiValidationError, match="must accept callback_url"):
        ask_external(no_cb, "no_cb", "desc")


@pytest.mark.parametrize("bad", ["question", "answer_schema", "timeout"])
def test_wrap_rejects_control_param_collision(bad):
    async def collide(*, callback_url: str, **_kw) -> str:
        return "https://x.example"

    # Rebuild the signature so the tool declares the colliding control param.
    params = [
        inspect.Parameter("callback_url", inspect.Parameter.KEYWORD_ONLY, annotation=str),
        inspect.Parameter(bad, inspect.Parameter.KEYWORD_ONLY, annotation=str),
    ]
    collide.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]

    with pytest.raises(TaiValidationError, match=f"'{bad}'"):
        ask_external(collide, "collide", "desc")


def test_wrap_rejects_positional_only_param():
    def tool(document, /, *, callback_url):  # positional-only document
        return "https://x.example"

    with pytest.raises(TaiValidationError, match="cannot use parameter 'document'"):
        ask_external(tool, "tool", "desc")


def test_wrap_rejects_var_positional():
    def tool(*args, callback_url):
        return "https://x.example"

    with pytest.raises(TaiValidationError, match="cannot use parameter 'args'"):
        ask_external(tool, "tool", "desc")


def test_wrap_carries_an_open_root_last():
    def tool(*, document: str, callback_url: str, **extra: int) -> str:
        return "https://x.example"

    composed = ask_external(tool, "tool", "desc")
    params = list(inspect.signature(composed).parameters.values())

    assert params[-1].name == "extra"
    assert params[-1].kind is inspect.Parameter.VAR_KEYWORD
    assert params[-1].annotation == "int"  # this module's annotations are postponed
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params[:-1])


async def test_an_open_roots_undeclared_keys_reach_the_wrapped_tool(monkeypatch) -> None:
    received: dict[str, Any] = {}

    async def _fake_ask(question, *, answer_format, schema, timeout, link, verifier):
        await link("https://callback.example/cb")
        return AskAnswer(answer="answered", reply_to=None, params=None)

    monkeypatch.setitem(ask_external.__globals__, "ask", _fake_ask)

    async def make_url(*, callback_url: str, **extra: int) -> str:
        received.update(extra)
        return "https://ext.example/go"

    composed = ask_external(make_url, "make_url", "desc")
    with tai42_app.bound(_AnswerApp()):
        await composed(question="Approve?", k=1)
    assert received == {"k": 1}


async def test_a_caller_given_callback_url_on_an_open_root_is_refused(monkeypatch) -> None:
    async def _fake_ask(question, *, answer_format, schema, timeout, link, verifier):
        await link("https://callback.example/cb")
        return AskAnswer(answer="answered", reply_to=None, params=None)

    monkeypatch.setitem(ask_external.__globals__, "ask", _fake_ask)

    async def make_url(*, callback_url: str, **extra: str) -> str:
        return "https://ext.example/go"

    composed = ask_external(make_url, "make_url", "desc")
    with tai42_app.bound(_AnswerApp()), pytest.raises(TaiValidationError, match="'callback_url' is supplied by"):
        await composed(question="Approve?", callback_url="https://caller.example/cb")


def test_wrap_rejects_positional_only_callback_url():
    def tool(callback_url, /):  # positional-only callback_url would crash at call time
        return "https://x.example"

    with pytest.raises(TaiValidationError, match="cannot use parameter 'callback_url'"):
        ask_external(tool, "tool", "desc")


# -- composed signature ------------------------------------------------------


def test_composed_signature_is_concrete_without_callback_url():
    async def tool(*, document: str, callback_url: str) -> str:
        return "https://x.example"

    composed = ask_external(tool, "tool", "desc")
    params = inspect.signature(composed).parameters

    assert "callback_url" not in params
    assert "document" in params  # the tool's own input survives
    assert {"question", "answer_schema", "timeout"} <= set(params)
    # ``verifier`` is author-bound via config — it must NEVER be an LLM-facing
    # tool param the agent could set, drop, or forge.
    assert "verifier" not in params
    # Concrete, not a bare (*args, **kwargs) passthrough.
    assert not all(p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD) for p in params.values())


# -- apply-site bind ---------------------------------------------------------


def test_binds_as_transformer_branch_at_apply_site():
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_BUILTIN_MODULE],
            "tools": [
                {
                    "title": "fxt",
                    "module": "tests.extensions._fixtures.tools_external",
                    "include": ["make_signature"],
                    "extensions": {"make_signature": [["ask_external"]]},
                }
            ],
        }
    )

    async def run() -> None:
        async with app.app_context(manifest):
            tools = await app.tools.get_tools()
            assert {"make_signature", "make_signature_ask_external"} <= set(tools)

    asyncio.run(run())


def test_binds_with_author_bound_config_at_apply_site():
    # The manifest dict combo element ``{"name", "config"}`` binds the verifier as
    # author config; it must thread through tool_extensions -> binding -> the
    # ask_external factory and produce the branch tool, with NO verifier param.
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_BUILTIN_MODULE],
            "tools": [
                {
                    "title": "fxt",
                    "module": "tests.extensions._fixtures.tools_external",
                    "include": ["make_signature"],
                    "extensions": {
                        "make_signature": [
                            [{"name": "ask_external", "config": {"verifier": {"verifier": "github", "config": {}}}}]
                        ]
                    },
                }
            ],
        }
    )

    async def run() -> None:
        async with app.app_context(manifest):
            tools = await app.tools.get_tools()
            assert {"make_signature", "make_signature_ask_external"} <= set(tools)
            branch = tools["make_signature_ask_external"]
            assert "verifier" not in (branch.parameters.get("properties", {}))

    asyncio.run(run())


def test_factory_accepts_config_detects_config_param():
    from tai42_skeleton.extensions.registry import factory_accepts_config

    def three(func, name, desc): ...
    def positional_config(func, name, desc, config=None): ...
    def keyword_only_config(func, name, desc, *, config): ...
    def fourth_not_config(func, name, desc, extra): ...

    assert factory_accepts_config(three) is False
    assert factory_accepts_config(positional_config) is True
    # A keyword-only ``config`` is detected too (the apply site passes it by keyword).
    assert factory_accepts_config(keyword_only_config) is True
    # A fourth parameter not named ``config`` is not config — the factory is agnostic.
    assert factory_accepts_config(fourth_not_config) is False


def test_a_branch_names_the_wrapped_tool_with_its_own_arguments():
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_BUILTIN_MODULE],
            "tools": [
                {
                    "title": "fxt",
                    "module": "tests.extensions._fixtures.tools_external",
                    "include": ["make_signature"],
                    "extensions": {"make_signature": [["ask_external"]]},
                }
            ],
        }
    )

    async def run() -> None:
        async with app.app_context(manifest):
            reads = app.tools.tool_refs_extractor("make_signature_ask_external")
            assert reads is not None
            assert list(reads({"question": "ready?", "timeout": 5, "doc": "a"})) == [
                ComposedToolRef(name="make_signature", site="the wrapped tool", tool_kwargs={"doc": "a"})
            ]

    asyncio.run(run())


def test_config_on_config_agnostic_extension_rejected_at_apply_site():
    # A three-argument (config-agnostic) factory is called without config; binding a
    # non-empty config to it would silently drop the author's intent, so the apply
    # site raises loudly.
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    manifest = Manifest.model_validate(
        {
            "extensions_modules": ["tests.extensions._fixtures.ext_noconfig"],
            "tools": [
                {
                    "title": "fxt",
                    "module": "tests.extensions._fixtures.tools_external",
                    "include": ["make_signature"],
                    "extensions": {"make_signature": [[{"name": "noconfig", "config": {"foo": 1}}]]},
                }
            ],
        }
    )

    async def run() -> None:
        async with app.app_context(manifest):
            pass  # pragma: no cover — start() aborts before the body runs

    with pytest.raises(CorePluginBootError, match="does not accept config"):
        asyncio.run(run())


# -- end-to-end --------------------------------------------------------------


async def test_end_to_end_answer_delivered(monkeypatch, fake_redis, fake_client_ctx):
    set_public_base_url(monkeypatch, "https://cb.example")
    settings = InteractionsSettings()
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    store = InteractionStore(settings.key_prefix)

    async def make_url(*, city: str, callback_url: str) -> str:
        return f"https://ext.example/{city}?cb={callback_url}"

    composed = ask_external(make_url, "make_url", "desc")

    task = asyncio.create_task(_answer_first_add(fake_redis, store, {"signed": True}))
    result = await composed(city="NYC", question="Sign the document?", timeout=WAIT_TIMEOUT_S)
    await task

    assert result == {"signed": True}


async def test_sync_wrapped_tool_works(monkeypatch, fake_redis, fake_client_ctx):
    # A synchronous wrapped tool (returns a plain str, not a coroutine) must work
    # too — the wrapper awaits only when the result is awaitable.
    set_public_base_url(monkeypatch, "https://cb.example")
    settings = InteractionsSettings()
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    store = InteractionStore(settings.key_prefix)

    def make_url(*, callback_url):  # sync tool
        return f"https://ext.example/go?cb={callback_url}"

    composed = ask_external(make_url, "make_url", "desc")

    task = asyncio.create_task(_answer_first_add(fake_redis, store, "ok"))
    result = await composed(question="Approve?", timeout=WAIT_TIMEOUT_S)
    await task
    assert result == "ok"


async def test_a_refused_argument_is_told_under_the_tools_name() -> None:
    async def tool(*, count: int, callback_url: str) -> str:
        return callback_url

    branch = FunctionTool.from_function(ask_external(tool, "some-tool", "desc"))
    with pytest.raises(ValidationError, match=r"call\[some_tool\]"):
        await branch.run({"count": "many", "question": "Approve?"})


async def test_a_blocking_tool_leaves_the_event_loop_serving(monkeypatch) -> None:
    async def _fake_ask(question, *, answer_format, schema, timeout, link, verifier):
        return AskAnswer(answer=await link("https://callback.example/cb"), reply_to=None, params=None)

    monkeypatch.setitem(ask_external.__globals__, "ask", _fake_ask)
    loop_served = threading.Event()

    def make_url(*, callback_url: str) -> str:
        # Only the event loop sets this, so a body that holds the loop never sees it set.
        return "served" if loop_served.wait(WAIT_TIMEOUT_S) else "starved"

    composed = ask_external(make_url, "make_url", "desc")
    asyncio.get_running_loop().call_soon(loop_served.set)
    with tai42_app.bound(_AnswerApp()):
        assert await composed(question="Approve?") == "served"


async def test_author_bound_verifier_lands_in_format_payload(monkeypatch, fake_redis, fake_client_ctx):
    # The AUTHOR-BOUND ``verifier`` (supplied as extension config at build time)
    # must be threaded through ask -> _build_payload into the persisted
    # external ``format_payload`` — regardless of any agent input, since it is not
    # an LLM-facing param.
    set_public_base_url(monkeypatch, "https://cb.example")
    settings = InteractionsSettings()
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    store = InteractionStore(settings.key_prefix)

    # ask validates the verifier name against the registry at bind time; stub
    # the lookup so the passthrough plumbing can be exercised without a live app.
    class _Registry:
        def get(self, name: str) -> object:
            if name == "github":
                return object()
            raise KeyError(name)

    monkeypatch.setattr(validate_module, "tai42_app", SimpleNamespace(webhook_verifiers=_Registry()))

    async def make_url(*, callback_url: str) -> str:
        return f"https://ext.example/go?cb={callback_url}"

    binding = {"verifier": "github", "config": {"secret_env": "GH"}}
    # The verifier is closed over from author config — never a call-time param.
    composed = ask_external(make_url, "make_url", "desc", {"verifier": binding})
    assert "verifier" not in inspect.signature(composed).parameters

    async def _capture_then_answer():
        iid, gid = await await_add_event(fake_redis, store)
        state = await store.get_state(fake_redis, iid)
        assert state is not None
        # The author-bound verifier rides the persisted external format_payload.
        assert (state.request.format_payload or {}).get("verifier") == binding
        await store.record_answer(
            fake_redis,
            InteractionResponse(
                interaction_id=iid, answer="ok", answered_by="system:external-callback", answered_at=datetime.now(UTC)
            ),
            gid,
            reply_ttl=60,
        )

    task = asyncio.create_task(_capture_then_answer())
    result = await composed(question="Sign?", timeout=WAIT_TIMEOUT_S)
    await task
    assert result == "ok"


def test_no_config_binds_no_verifier():
    # A plain-string combo element (no config) closes over no verifier — the
    # composed tool exposes no verifier param and rides the open ticket path.
    async def make_url(*, callback_url: str) -> str:
        return f"https://ext.example/go?cb={callback_url}"

    composed = ask_external(make_url, "make_url", "desc")
    assert "verifier" not in inspect.signature(composed).parameters
    # An explicit empty config is equivalent to no config.
    composed_empty = ask_external(make_url, "make_url", "desc", {})
    assert "verifier" not in inspect.signature(composed_empty).parameters


def test_unknown_config_key_rejected_loudly():
    async def make_url(*, callback_url: str) -> str:
        return f"https://ext.example/go?cb={callback_url}"

    with pytest.raises(TaiValidationError, match="unknown key"):
        ask_external(make_url, "make_url", "desc", {"verfier": {"verifier": "github"}})


@pytest.mark.parametrize("raw", [{"name": "github", "config": {}}, {"verifier": ""}, "github", ["github"], None])
def test_a_verifier_of_another_shape_is_refused_at_wrap_time(raw):
    # The author-bound verifier is a ``{"verifier", "config"}`` binding; any other shape fails the
    # manifest load, never the first callback.
    async def make_url(*, callback_url: str) -> str:
        return f"https://ext.example/go?cb={callback_url}"

    with pytest.raises(TaiValidationError, match="ask_external config 'verifier' must be"):
        ask_external(make_url, "make_url", "desc", {"verifier": raw})


async def test_verifier_rejected_at_ask_time_when_malformed_or_unknown(monkeypatch, fake_redis, fake_client_ctx):
    # A non-dict verifier, or a name that does not resolve in the registry, is
    # rejected LOUDLY at ask time — never stashed to silently degrade the question
    # into an open, unverified one at the callback door.
    from tai42_skeleton.interactions.helper import ask

    set_public_base_url(monkeypatch, "https://cb.example")
    settings = InteractionsSettings()
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)

    class _Empty:
        def get(self, name: str) -> object:
            raise KeyError(name)

    monkeypatch.setattr(validate_module, "tai42_app", SimpleNamespace(webhook_verifiers=_Empty()))

    with pytest.raises(ValueError, match="verifier must be a"):
        await ask("Sign?", answer_format="external", link="https://x/{callback_url}", verifier=cast(Any, "not-a-dict"))
    with pytest.raises(ValueError, match="verifier must be a"):
        await ask(
            "Sign?", answer_format="external", link="https://x/{callback_url}", verifier=cast(Any, {"name": "nope"})
        )
    with pytest.raises(ValueError, match="unknown webhook verifier"):
        await ask(
            "Sign?", answer_format="external", link="https://x/{callback_url}", verifier=cast(Any, {"verifier": "nope"})
        )


# --------------------------------------------------------------------------- #
# by-id (TemplatedText) answer_schema — the TemplatedText | dict union          #
# --------------------------------------------------------------------------- #
_ANSWER_SCHEMA_RESOURCES = {
    "stored-answer-schema": '{"type": "object", "properties": {"ok": {"type": "boolean"}}}',
    "not-json-answer": "this is not JSON",
}


class _AnswerStorage:
    def __init__(self) -> None:
        self.resource_manager = FakeTemplateRenderer(_ANSWER_SCHEMA_RESOURCES)


class _AnswerApp:
    def __init__(self) -> None:
        self.storage = _AnswerStorage()


async def test_answer_schema_by_id_is_rendered_and_passed_to_ask(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    async def _fake_ask(question, *, answer_format, schema, timeout, link, verifier):
        captured["schema"] = schema
        return AskAnswer(answer="answered", reply_to=None, params=None)

    monkeypatch.setitem(ask_external.__globals__, "ask", _fake_ask)

    async def make_url(*, callback_url: str) -> str:
        return f"https://ext.example/go?cb={callback_url}"

    composed = ask_external(make_url, "make_url", "desc")
    with tai42_app.bound(_AnswerApp()):
        result = await composed(question="Approve?", answer_schema=TemplatedText(id="stored-answer-schema"))
    assert result == "answered"
    assert captured["schema"] == {"type": "object", "properties": {"ok": {"type": "boolean"}}}


async def test_answer_schema_by_id_unfetchable_fails_loudly(monkeypatch) -> None:
    monkeypatch.setitem(ask_external.__globals__, "ask", lambda *a, **k: None)

    async def make_url(*, callback_url: str) -> str:
        return "https://ext.example/go"

    composed = ask_external(make_url, "make_url", "desc")
    with tai42_app.bound(_AnswerApp()), pytest.raises(SchemaBodyError, match="which could not be fetched"):
        await composed(question="Approve?", answer_schema=TemplatedText(id="missing-answer"))


async def test_answer_schema_by_id_invalid_json_fails_loudly(monkeypatch) -> None:
    monkeypatch.setitem(ask_external.__globals__, "ask", lambda *a, **k: None)

    async def make_url(*, callback_url: str) -> str:
        return "https://ext.example/go"

    composed = ask_external(make_url, "make_url", "desc")
    with tai42_app.bound(_AnswerApp()), pytest.raises(SchemaBodyError, match="did not render to valid JSON"):
        await composed(question="Approve?", answer_schema=TemplatedText(id="not-json-answer"))


def _external_manifest(element):
    from tai42_skeleton.manifest import Manifest

    return Manifest.model_validate(
        {
            "extensions_modules": [_BUILTIN_MODULE],
            "tools": [
                {
                    "title": "fxt",
                    "module": "tests.extensions._fixtures.tools_external",
                    "include": ["make_signature"],
                    "extensions": {"make_signature": [[element]]},
                }
            ],
        }
    )


def test_declared_settings_schema_refuses_what_the_factory_refuses():
    from tai42_skeleton.app.instance import app

    refusals = [
        ({"verfier": {"verifier": "github"}}, "at $: breaks the schema's 'additionalProperties' rule: false"),
        ({"verifier": None}, "at $.verifier: breaks the schema's 'type' rule: 'object'"),
        ({"verifier": {"config": {}}}, "at $.verifier: breaks the schema's 'required' rule: 'verifier'"),
    ]

    async def run() -> None:
        async with app.app_context(_external_manifest("ask_external")):
            registry = app._extension_registry
            schema = registry.config_schema("ask_external")
            assert schema is not None
            assert schema["additionalProperties"] is False
            registry.validate_config({"name": "ask_external", "config": {}})
            registry.validate_config("ask_external")
            registry.validate_config(
                {"name": "ask_external", "config": {"verifier": {"verifier": "github", "config": {"k": "v"}}}}
            )
            for config, tail in refusals:
                with pytest.raises(TaiValidationError) as caught:
                    registry.validate_config({"name": "ask_external", "config": config})
                assert str(caught.value) == (
                    f"extension 'ask_external' config: value does not match schema {tail} (the value is not shown)"
                )

    asyncio.run(run())


def test_settings_breaking_the_declared_schema_refuse_the_boot():
    from tai42_skeleton.app.instance import app

    manifest = _external_manifest({"name": "ask_external", "config": {"verifier": {"config": {}}}})

    async def run() -> None:
        async with app.app_context(manifest):
            pass  # pragma: no cover — start() aborts before the body runs

    with pytest.raises(
        CorePluginBootError,
        match=r"extension 'ask_external' config: value does not match schema at \$\.verifier: "
        r"breaks the schema's 'required' rule: 'verifier' \(the value is not shown\)",
    ):
        asyncio.run(run())


def test_a_manifest_write_attaching_it_to_a_tool_without_callback_url_is_refused():
    from tai42_skeleton.app.instance import app
    from tai42_skeleton.manifest import Manifest

    from ..config.fake_pipeline import FakeConfigStore, _service

    document = {
        "extensions_modules": [_BUILTIN_MODULE],
        "tools": [{"title": "a", "module": "tests.app._fixtures.tools_check", "include": ["echo"]}],
    }

    def attach(stored: dict[str, Any]) -> None:
        stored["tools"][0]["extensions"] = {"echo": [["ask_external"]]}

    async def run() -> None:
        async with app.app_context(Manifest.model_validate(document)):
            store = FakeConfigStore(manifest=dict(document))
            service, admin, _bus = _service(store, live_surface_checks=ServingSideChecks(app))
            with pytest.raises(ValueError, match="must accept callback_url") as caught:
                await service.apply_change(attach)
            assert str(caught.value) == (
                "tools[a].extensions[echo][0]: extension 'ask_external' on tool 'echo' cannot bind: "
                "tool wrapped by ask_external must accept callback_url"
            )
            assert store.manifest == document
            assert store.persisted == []
            assert admin.calls == 0

    asyncio.run(run())
