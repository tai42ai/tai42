"""Full dispatch-adapter coverage.

``mcp_tool_to_func`` / ``mcp_tool_call_wrapper`` are driven end-to-end with a
faked ``FastMCPClient`` at the adapter's import seam (no network), covering the
schema-building helpers, transport detection, the non-managed call path, and the
error-response annotation branch. ``lc_tool_to_func`` is covered for the model,
schemaless, async/sync, output-schema, and dict-schema-reject branches.
"""

from __future__ import annotations

import asyncio
import inspect
import keyword
import uuid
from datetime import date
from typing import Annotated, Any, ClassVar, Literal, cast
from unittest.mock import patch

import mcp.types
import pytest
from langchain_core.tools import BaseTool
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    Strict,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_kit.utils.data.argument_schema import ArgumentSchema
from tai42_kit.utils.unset import UNSET

from tai42_skeleton.manifest.transport import detect_transport
from tai42_skeleton.tools.adapters.input_root import input_root
from tai42_skeleton.tools.adapters.lc_tool_to_func import lc_tool_to_func
from tai42_skeleton.tools.adapters.mcp_tool_to_func import (
    _build_input_model,
    _build_input_value,
    _build_output_schema,
    _build_signature,
    mcp_tool_call_wrapper,
    mcp_tool_to_func,
)

_CLIENT = "tai42_skeleton.tools.adapters.mcp_tool_to_func.FastMCPClient"
CONN = "11111111-1111-1111-1111-111111111111"


# -- faked client -------------------------------------------------------------


class _FakeMcpClient:
    """Yields a stub session per ``current(config=...)`` enter whose
    ``call_tool_mcp`` returns the single scripted response."""

    def __init__(self, response):
        self._response = response
        self.captured_configs: list = []
        self.captured_args: list = []

    def current(self, *, config):
        self.captured_configs.append(config)
        outer = self

        class _Session:
            async def __aenter__(self):
                return self

            @staticmethod
            async def __aexit__(*exc):
                return False

            @staticmethod
            async def call_tool_mcp(name, arguments, meta=None, timeout=None):
                outer.captured_args.append((name, arguments, meta))
                return outer._response

        return _Session()


def _ok_result(text: str = '{"result": "done"}'):
    return mcp.types.CallToolResult(content=[mcp.types.TextContent(type="text", text=text)], isError=False)


def _err_result(text: str = "boom"):
    return mcp.types.CallToolResult(content=[mcp.types.TextContent(type="text", text=text)], isError=True)


def _http_config():
    return TaiMCPConfig(title="srv", config=MCPConfig(type="http", url="http://x/mcp"))


# -- schema helpers -----------------------------------------------------------


class _FakeTool:
    name = "lookup"
    description = "look up"
    inputSchema: ClassVar[dict] = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    outputSchema: ClassVar[dict] = {}


def test_build_input_model_defaults_when_no_schema():
    class _NoSchema:
        inputSchema = None

    model = _build_input_model(_NoSchema(), 50)
    assert issubclass(model, BaseModel)
    # Empty object schema -> a model with no required fields.
    assert model().model_dump() == {}


def test_build_output_schema_unwraps_result_envelope():
    # The ``x-fastmcp-wrap-result`` marker is the authoritative wrap signal.
    tool_schema = {
        "type": "object",
        "properties": {"result": {"type": "string"}},
        "x-fastmcp-wrap-result": True,
        "$defs": {"X": {"type": "object"}},
    }

    class _T:
        outputSchema = tool_schema

    out = _build_output_schema(_T())
    # The inner ``result`` schema is lifted out and the parent ``$defs`` is
    # carried onto it.
    assert out["type"] == "string"
    assert out["$defs"] == {"X": {"type": "object"}}


def test_build_output_schema_envelope_without_defs():
    class _T:
        outputSchema: ClassVar[dict] = {
            "type": "object",
            "properties": {"result": {"type": "number"}},
            "x-fastmcp-wrap-result": True,
        }

    # Marked-enveloped but no parent ``$defs`` -> inner schema lifted as-is.
    assert _build_output_schema(_T()) == {"type": "number"}


def test_build_output_schema_passthrough_when_not_enveloped():
    class _T:
        outputSchema: ClassVar[dict] = {"type": "integer"}

    assert _build_output_schema(_T()) == {"type": "integer"}


def test_build_output_schema_preserves_object_with_result_field_without_marker():
    # A genuine object-returning tool that merely has a ``result`` field but does
    # NOT carry the ``x-fastmcp-wrap-result`` marker must be forwarded whole — its
    # sibling fields are not stripped and its schema is not lifted to ``result``.
    schema = {
        "type": "object",
        "properties": {"result": {"type": "string"}, "version": {"type": "integer"}},
    }

    class _T:
        outputSchema = schema

    assert _build_output_schema(_T()) == schema


def test_unmarked_single_result_field_value_not_unwrapped():
    # The real false-positive case: a genuine object tool whose sole field is
    # ``result`` and which does NOT carry the marker. Its value ``{"result": ...}``
    # must pass through whole, not be unwrapped to the bare inner value.
    class _T:
        name = "obj_tool"
        description = "returns an object"
        inputSchema: ClassVar[dict] = {"type": "object", "properties": {}}
        outputSchema: ClassVar[dict] = {"type": "object", "properties": {"result": {"type": "string"}}}

    fake = _FakeMcpClient(_ok_result('{"result": "value"}'))
    with patch(_CLIENT, return_value=fake):
        func = mcp_tool_to_func(_http_config(), cast(mcp.types.Tool, _T()), "obj_tool", "mod")
        out = asyncio.run(func())
    assert out == {"result": "value"}


def _declared_names(func) -> set[str]:
    """The names of ``func``'s keyword parameters; an open root's ``**extra`` is not one."""
    return {p.name for p in inspect.signature(func).parameters.values() if p.kind is not inspect.Parameter.VAR_KEYWORD}


def test_build_signature_advertises_a_field_default_and_leaves_the_parameter_unset():
    # A required field maps to ``Parameter.empty``; a field WITH a default maps to
    # ``UNSET`` and carries its default on the parameter's advertised schema.

    class _M(BaseModel):
        q: str
        n: int = 7

    sig = _build_signature(input_root(_M, "t"), {}, 50)
    assert sig.parameters["q"].default is inspect.Parameter.empty
    assert sig.parameters["n"].default is UNSET
    assert TypeAdapter(sig.parameters["n"].annotation).json_schema() == {"type": "integer", "default": 7}


def test_build_input_value_applies_alias_and_drops_unset():
    class _M(BaseModel):
        q: str = Field(alias="query")
        n: int | None = None

    # A usable alias is the exposed signature name, so callers pass by it; the
    # dump emits the alias and drops the unset Optional ``n``.
    wire, recorded = _build_input_value(_M, "t", {"query": "hi"})
    assert wire == recorded == {"query": "hi"}


def _tool_with_arg(arg_name: str):
    class _T:
        name = "t"
        description = "d"
        inputSchema: ClassVar[dict] = {
            "type": "object",
            "properties": {arg_name: {"type": "string"}},
            "required": [arg_name],
        }
        outputSchema: ClassVar[dict] = {}

    return _T()


def test_reserved_word_arg_exposed_verbatim_and_reaches_wire():
    # A child arg named ``type`` sanitizes to field ``type_`` with alias ``type``.
    # ``type`` is a usable identifier, so the advertised signature exposes it
    # verbatim and the value reaches the wire under the original name.
    client = _FakeMcpClient(_ok_result())
    func = mcp_tool_to_func(_http_config(), cast(mcp.types.Tool, _tool_with_arg("type")), name="t", module="mod")
    assert _declared_names(func) == {"type"}
    with patch(_CLIENT, return_value=client):
        asyncio.run(func(type="x"))
    assert client.captured_args[0][1] == {"type": "x"}


def test_non_identifier_arg_exposes_sanitized_name_but_wire_keeps_original():
    # ``a-b`` is not a valid Python identifier, so the signature exposes the
    # sanitized ``a_b`` while the wire still carries the original ``a-b``.
    client = _FakeMcpClient(_ok_result())
    func = mcp_tool_to_func(_http_config(), cast(mcp.types.Tool, _tool_with_arg("a-b")), name="t", module="mod")
    assert _declared_names(func) == {"a_b"}
    with patch(_CLIENT, return_value=client):
        asyncio.run(func(a_b="x"))
    assert client.captured_args[0][1] == {"a-b": "x"}


def test_keyword_arg_exposes_sanitized_name_but_wire_keeps_original():
    # ``class`` is a Python keyword, so the alias is unusable as a parameter: the
    # signature exposes the sanitized ``class_`` while the wire carries ``class``.
    client = _FakeMcpClient(_ok_result())
    func = mcp_tool_to_func(_http_config(), cast(mcp.types.Tool, _tool_with_arg("class")), name="t", module="mod")
    assert _declared_names(func) == {"class_"}
    with patch(_CLIENT, return_value=client):
        asyncio.run(func(class_="x"))
    assert client.captured_args[0][1] == {"class": "x"}


class _NullableArgsTool:
    name = "t"
    description = "d"
    inputSchema: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "required_nullable": {"type": ["string", "null"]},
            "defaulted": {"type": ["integer", "null"], "default": 5},
            "optional": {"type": "string"},
            "nested": {
                "type": "object",
                "properties": {"inner": {"type": ["integer", "null"]}},
                "required": ["inner"],
            },
        },
        "required": ["required_nullable", "nested"],
    }
    outputSchema: ClassVar[dict] = {}


def test_explicit_null_arguments_reach_the_wire():
    # An explicitly-passed ``None`` is forwarded as ``null`` — for a required nullable argument, a
    # nested required nullable field, and an argument whose default differs from ``None`` — while
    # an argument the caller did not pass stays off the wire for the child to fill.
    client = _FakeMcpClient(_ok_result())
    func = mcp_tool_to_func(_http_config(), cast(mcp.types.Tool, _NullableArgsTool()), name="t", module="mod")
    with patch(_CLIENT, return_value=client):
        asyncio.run(func(required_nullable=None, defaulted=None, nested={"inner": None}))
    assert client.captured_args[0][1] == {"required_nullable": None, "defaulted": None, "nested": {"inner": None}}


# -- transport detection ------------------------------------------------------


def test_detect_transport_each_kind():
    assert detect_transport(MCPConfig(type="http", url="http://x")) == "http"
    assert detect_transport(MCPConfig(type="stdio", command="uvx")) == "stdio"
    assert detect_transport(MCPConfig(type="uds", uds="/tmp/s.sock")) == "uds"


def test_detect_transport_none_raises():
    with pytest.raises(RuntimeError, match="no transport"):
        detect_transport(MCPConfig(type=None))


def test_detect_transport_ambiguous_raises():
    cfg = MCPConfig.model_construct(type="http", url="http://x", command="uvx")
    with pytest.raises(RuntimeError, match="ambiguous"):
        detect_transport(cfg)


# -- mcp_tool_to_func + wrapper (non-managed) ---------------------------------


def test_mcp_tool_to_func_builds_signature():
    # ``mcp.types.Tool`` is a concrete pydantic model the adapter only reads a few
    # attributes off; the fake matches those, so cast it to the declared type.
    func = mcp_tool_to_func(_http_config(), cast(mcp.types.Tool, _FakeTool()), name="lookup", module="srv")
    assert callable(func)
    assert _declared_names(func) == {"q"}
    assert func.__name__ == "lookup"


def test_mcp_tool_to_func_non_identifier_name_binds():
    # A remote MCP tool name is a wider charset than a Python identifier. makefun
    # emits ``def <func_name>(...)`` and SyntaxErrors on a non-identifier name, so
    # the adapter must normalize func_name for the compiled wrapper. Build with a
    # name carrying a hyphen, a leading digit, and a keyword segment.
    func = mcp_tool_to_func(_http_config(), cast(mcp.types.Tool, _FakeTool()), name="2-lookup-class", module="srv")
    assert callable(func)
    # The cosmetic wrapper name is a real identifier (this is what makefun compiles).
    assert func.__name__.isidentifier()
    assert not keyword.iskeyword(func.__name__)
    # The signature (return annotation included) still compiled correctly.
    assert _declared_names(func) == {"q"}


def test_wrapper_non_managed_dispatches_and_extracts_output():
    client = _FakeMcpClient(_ok_result())

    async def go():
        with patch(_CLIENT, return_value=client):
            return await mcp_tool_call_wrapper(
                _http_config(),
                "lookup",
                _build_input_model(_FakeTool(), 50),
                {"q": "x"},
                advertised_schema=ArgumentSchema(_FakeTool().inputSchema),
            )

    out = asyncio.run(go())
    assert out == {"result": "done"}
    # Non-managed -> no _meta token injected.
    assert client.captured_args[0][2] is None


def test_mcp_tool_to_func_call_drives_wrapper():
    # Calling the built function runs its inner ``func_impl`` -> the wrapper.
    client = _FakeMcpClient(_ok_result('{"result": 1}'))
    func = mcp_tool_to_func(_http_config(), cast(mcp.types.Tool, _FakeTool()), name="lookup", module="srv")
    with patch(_CLIENT, return_value=client):
        out = asyncio.run(func(q="hi"))
    assert out == {"result": 1}
    assert client.captured_args[0][0] == "lookup"


@pytest.fixture
def provider_g():
    """The connector ``g`` installed (an ``oauth`` way), its ``m`` server at ``http://x/mcp``, the managed url."""
    from tai42_contract.connectors.installed import InstalledConnector
    from tai42_contract.connectors.providers import (
        ConnectorDescriptor,
        ConnectorWay,
        McpServerDescriptor,
        OAuthEndpoints,
        OAuthSignIn,
        SubServiceDescriptor,
        WayCredential,
    )

    from tai42_skeleton.connectors.providers import registry

    sign_in = OAuthSignIn(
        endpoints=OAuthEndpoints(authorize="https://g.test/authorize", token="https://g.test/token"),
        issuer="https://g.test",
    )
    registry.reset_registry()
    registry.register_connector(
        InstalledConnector(
            item="g",
            plugin="g",
            display_name="G",
            connector=ConnectorDescriptor(
                id="g",
                category="productivity",
                ways=[
                    ConnectorWay(id="signin", label="Sign in", credential=WayCredential(kind="oauth", oauth=sign_in))
                ],
                sub_services={
                    "m": SubServiceDescriptor(
                        id="m",
                        display_name="M",
                        scopes=["m.read"],
                        mcp_server=McpServerDescriptor(type="http", url="http://x/mcp"),
                    ),
                },
            ),
        )
    )
    yield
    registry.reset_registry()


def test_wrapper_managed_token_expired_force_refreshes_and_retries(provider_g):
    # Managed OAuth entry: a first ``token_expired`` sentinel drives the
    # force-refresh + retry-once branch of the managed-credential seam.
    from unittest.mock import AsyncMock

    from tai42_contract.connectors.models import ConnectorRef

    from tai42_skeleton.connectors.token_injection import CONNECTOR_ERROR_PREFIX, ManagedAuth

    managed = TaiMCPConfig(
        title="srv",
        config=MCPConfig(type="http", url="http://x/mcp", headers={}),
        managed=ConnectorRef(connector_id="g", sub_service="m"),
    )

    expired = mcp.types.CallToolResult(
        content=[mcp.types.TextContent(type="text", text=f'{CONNECTOR_ERROR_PREFIX}{{"code": "token_expired"}}')],
        isError=True,
    )

    class _RetryClient:
        def __init__(self):
            self._responses = [expired, _ok_result()]
            self.calls = 0

        def current(self, *, config):
            outer = self

            class _S:
                async def __aenter__(self):
                    return self

                @staticmethod
                async def __aexit__(*exc):
                    return False

                @staticmethod
                async def call_tool_mcp(name, arguments, meta=None, timeout=None):
                    outer.calls += 1
                    return outer._responses.pop(0)

            return _S()

    client = _RetryClient()
    resolver = AsyncMock(return_value=ManagedAuth(connection_id=CONN, access_token="t1"))
    refresher = AsyncMock(return_value=ManagedAuth(connection_id=CONN, access_token="t2"))

    async def go():
        with (
            patch(_CLIENT, return_value=client),
            patch("tai42_skeleton.connectors.token_injection._resolve_for_config", new=resolver),
            patch("tai42_skeleton.connectors.token_injection._force_refresh", new=refresher),
        ):
            return await mcp_tool_call_wrapper(
                managed,
                "lookup",
                _build_input_model(_FakeTool(), 50),
                {"q": "x"},
                advertised_schema=ArgumentSchema(_FakeTool().inputSchema),
            )

    out = asyncio.run(go())
    assert out == {"result": "done"}
    assert client.calls == 2  # original + one retry
    refresher.assert_awaited_once()


def test_wrapper_managed_no_expiry_skips_retry(provider_g):
    # Managed OAuth entry whose first call succeeds: no "token expired" outcome,
    # so the seam's refresh-and-retry branch is skipped.
    from unittest.mock import AsyncMock

    from tai42_contract.connectors.models import ConnectorRef

    from tai42_skeleton.connectors.token_injection import ManagedAuth

    managed = TaiMCPConfig(
        title="srv",
        config=MCPConfig(type="http", url="http://x/mcp", headers={}),
        managed=ConnectorRef(connector_id="g", sub_service="m"),
    )
    client = _FakeMcpClient(_ok_result())
    resolver = AsyncMock(return_value=ManagedAuth(connection_id=CONN, access_token="t1"))
    refresher = AsyncMock()

    async def go():
        with (
            patch(_CLIENT, return_value=client),
            patch("tai42_skeleton.connectors.token_injection._resolve_for_config", new=resolver),
            patch("tai42_skeleton.connectors.token_injection._force_refresh", new=refresher),
        ):
            return await mcp_tool_call_wrapper(
                managed,
                "lookup",
                _build_input_model(_FakeTool(), 50),
                {"q": "x"},
                advertised_schema=ArgumentSchema(_FakeTool().inputSchema),
            )

    assert asyncio.run(go()) == {"result": "done"}
    refresher.assert_not_awaited()


def test_wrapper_error_response_annotates_span_and_returns():
    client = _FakeMcpClient(_err_result("upstream failed"))
    recorded = {}

    class _Writer:
        @staticmethod
        def current_trace_id():
            return None

        def update_current_span(self, level, status_message):
            recorded["level"] = level
            recorded["msg"] = status_message

    class _Mon:
        writer = _Writer()

    async def go():
        with (
            patch(_CLIENT, return_value=client),
            patch("tai42_skeleton.tools.adapters.mcp_tool_to_func.get_monitoring", return_value=_Mon()),
        ):
            return await mcp_tool_call_wrapper(
                _http_config(),
                "lookup",
                _build_input_model(_FakeTool(), 50),
                {"q": "x"},
                advertised_schema=ArgumentSchema(_FakeTool().inputSchema),
            )

    result = asyncio.run(go())
    # The error path annotates the active span with the extracted error text.
    assert "upstream failed" in recorded["msg"]
    # An error response carries no usable output: it is handed back unchanged.
    assert result is client._response
    assert result.isError is True


# -- lc_tool_to_func ----------------------------------------------------------


class _EchoArgs(BaseModel):
    x: int
    y: str = "hi"
    tags: list[str] = Field(default_factory=list)


class _EchoTool(BaseTool):
    name: str = "echo"
    description: str = "echo args"
    args_schema: type = _EchoArgs

    def _run(self, x: int, y: str = "hi", tags=()):
        return {"x": x, "y": y, "tags": list(tags)}


def test_lc_tool_model_schema_sync_with_default_factory():
    func = lc_tool_to_func(_EchoTool(), async_mode=False)
    params = inspect.signature(func).parameters
    assert set(params) == {"x", "y", "tags"}
    # An optional parameter is left unset, so the tool fills its own default.
    assert params["x"].default is inspect.Parameter.empty
    assert params["y"].default is UNSET
    assert params["tags"].default is UNSET
    assert func(x=1) == {"x": 1, "y": "hi", "tags": []}


def test_lc_tool_async_mode_runs():
    func = lc_tool_to_func(_EchoTool(), async_mode=True)
    assert asyncio.run(func(x=5, y="z")) == {"x": 5, "y": "z", "tags": []}


class _NoSchemaTool(BaseTool):
    name: str = "raw"
    description: str = "passes the raw input string"
    # No ``args_schema`` declared -> BaseTool leaves it None (schemaless).

    def _run(self, tool_input):
        return f"got:{tool_input}"


def test_lc_tool_schemaless_uses_input_param():
    func = lc_tool_to_func(_NoSchemaTool(), async_mode=False)
    params = inspect.signature(func).parameters
    assert set(params) == {"input"}
    assert func(input="abc") == "got:abc"


def test_lc_tool_with_output_schema_sets_return_annotation():
    out_schema = {"type": "object", "properties": {"x": {"type": "integer"}}}
    func = lc_tool_to_func(_EchoTool(), async_mode=False, output_schema=out_schema)
    assert inspect.signature(func).return_annotation is not None


def test_lc_tool_rejects_dict_args_schema():
    class _DictSchemaTool(BaseTool):
        name: str = "bad"
        description: str = "dict schema not supported"
        args_schema: dict = {"type": "object", "properties": {}}  # noqa: RUF012

        def _run(self, **kw):
            return kw

    with pytest.raises(TypeError, match="non-model args_schema"):
        lc_tool_to_func(_DictSchemaTool())


class _AliasArgs(BaseModel):
    q: str = Field(alias="query")


class _AliasTool(BaseTool):
    name: str = "aliased"
    description: str = "echo the aliased field"
    args_schema: type = _AliasArgs

    def _run(self, **kwargs):
        return kwargs


def test_build_signature_aliased_field_keyed_by_field_name():
    # ``build_signature`` iterates ``model_fields`` and keys each parameter by the
    # FIELD name (not the alias), so an aliased field binds correctly.
    from tai42_skeleton.tools.adapters.lc_tool_to_func import build_signature

    sig = build_signature(_AliasArgs)
    assert set(sig.parameters) == {"q"}


def test_lc_tool_aliased_field_binds_without_keyerror():
    # Building the adapter over an aliased-schema tool keys the synthesized
    # signature by the FIELD name (not the alias).
    func = lc_tool_to_func(_AliasTool(), async_mode=False)
    assert set(inspect.signature(func).parameters) == {"q"}


class _OpenArgs(BaseModel):
    model_config = ConfigDict(extra="allow")
    __pydantic_extra__: dict[str, int] = Field(init=False)

    x: int


class _OpenTool(BaseTool):
    name: str = "open"
    description: str = "echo every key"
    args_schema: type = _OpenArgs

    def _run(self, **kwargs):
        return kwargs


def test_lc_tool_with_an_open_args_schema_passes_its_undeclared_keys():
    func = lc_tool_to_func(_OpenTool(), async_mode=False)
    params = list(inspect.signature(func).parameters.values())

    assert [p.name for p in params] == ["x", "extra"]
    assert params[-1].kind is inspect.Parameter.VAR_KEYWORD
    assert func(x=1, k=2) == {"x": 1, "k": 2}
    with pytest.raises(ValidationError):
        func(x=1, k="s")


def test_an_open_root_shows_the_limits_of_its_undeclared_values():
    tool = mcp.types.Tool(
        name="t",
        inputSchema={
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "additionalProperties": {"type": "integer", "maximum": 3},
        },
    )
    sig = _build_signature(input_root(_build_input_model(tool, 50), "t"), {}, 50)

    shown = TypeAdapter(sig.parameters["extra"].annotation).json_schema()
    assert (shown["type"], shown["maximum"]) == ("integer", 3)


class _NoneArgs(BaseModel):
    n: int | None = 5


class _NoneTool(BaseTool):
    name: str = "noner"
    description: str = "echo n"
    args_schema: type = _NoneArgs

    def _run(self, n: int | None = 5):
        return {"n": n}


def test_lc_tool_preserves_explicit_none():
    func = lc_tool_to_func(_NoneTool(), async_mode=False)
    # An explicitly-passed ``None`` (differing from the default 5) is preserved,
    # not silently dropped as ``exclude_none`` would.
    assert func(n=None) == {"n": None}
    assert func(n=5) == {"n": 5}
    assert func() == {"n": 5}


def _lc_tool(schema: type[BaseModel]) -> BaseTool:
    """A toolkit tool of ``schema`` that answers the arguments it ran on."""

    class _AnswersItsArguments(BaseTool):
        name: str = "answers"
        description: str = "answers its arguments"
        args_schema: type = schema

        def _run(self, **kwargs: Any) -> dict[str, Any]:
            return kwargs

    return _AnswersItsArguments()


class _Forecast(BaseModel):
    days: int = Field(description="How many days ahead.", ge=1, le=9)
    unit: Annotated[str, StringConstraints(max_length=3)] = Field(default="C", description="The unit.")
    day: Annotated[date, Strict()] = date(2026, 1, 2)
    label: Annotated[str, AfterValidator(lambda text: f"{text}!")] = "x"


def test_lc_tool_parameters_carry_their_descriptions_and_bounds():
    func = lc_tool_to_func(_lc_tool(_Forecast), async_mode=False)
    parameters = inspect.signature(func).parameters

    assert TypeAdapter(parameters["days"].annotation).json_schema() == {
        "type": "integer",
        "description": "How many days ahead.",
        "minimum": 1,
        "maximum": 9,
    }
    assert TypeAdapter(parameters["unit"].annotation).json_schema() == {
        "type": "string",
        "description": "The unit.",
        "maxLength": 3,
        "default": "C",
    }
    assert TypeAdapter(parameters["day"].annotation).json_schema() == {
        "type": "string",
        "format": "date",
        "default": "2026-01-02",
    }
    with pytest.raises(ValidationError):
        TypeAdapter(parameters["days"].annotation).validate_python(0)
    # What changes a value stays with the tool's own schema, so it runs on the value the caller gave.
    assert TypeAdapter(parameters["label"].annotation).validate_python("a") == "a"
    assert TypeAdapter(parameters["day"].annotation).validate_python("2026-03-04") == date(2026, 3, 4)


class _Mail(BaseModel):
    via: Literal["mail"] = "mail"
    retries: int = 1


class _Text(BaseModel):
    via: Literal["text"] = "text"
    retries: int = 1
    note: str = cast(str, None)


class _Send(BaseModel):
    how: _Mail | _Text


class _TaggedSend(BaseModel):
    how: _Mail | _Text = Field(discriminator="via")


@pytest.mark.parametrize("schema", [_Send, _TaggedSend])
def test_lc_tool_runs_on_the_shape_the_caller_sent(schema: type[BaseModel]):
    func = lc_tool_to_func(_lc_tool(schema), async_mode=False)

    assert func(how={"via": "text", "retries": 7}) == {"how": _Text(retries=7)}


class _Request(BaseModel):
    request_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    limit: int = cast(int, None)


def test_lc_tool_makes_a_generated_default_anew_on_every_call():
    func = lc_tool_to_func(_lc_tool(_Request), async_mode=False)
    first, second = func(), func()

    assert first["request_id"] != second["request_id"]
    assert first["limit"] is None
    assert func(request_id="r")["request_id"] == "r"


def test_the_auth_retry_runs_inside_one_dispatch_and_the_reconnect_retry_outside_it(provider_g):
    # A 401 on the first request is the seam's: one forced refresh and one retry, inside the same
    # dispatch. That retry finding its session gone is the reconnect's: the whole dispatch runs once more,
    # resolving the credential again. Neither retry is taken twice.
    import httpx
    from tai42_contract.connectors.models import ConnectorRef
    from tai42_contract.errors import ClientRequestNotRunError

    from tai42_skeleton.connectors.token_injection import ManagedAuth

    events: list[str] = []
    request = httpx.Request("POST", "http://x/mcp")
    refused = httpx.HTTPStatusError("401", request=request, response=httpx.Response(401, request=request))
    outcomes: list = [refused, ClientRequestNotRunError("gone"), _ok_result()]
    managed = TaiMCPConfig(
        title="srv",
        config=MCPConfig(type="http", url="http://x/mcp", headers={}),
        managed=ConnectorRef(connector_id="g", sub_service="m"),
    )

    class _Client:
        def current(self, *, config):
            token = (config["config"].get("headers") or {}).get("authorization")

            class _S:
                async def __aenter__(self):
                    return self

                @staticmethod
                async def __aexit__(*exc):
                    return False

                @staticmethod
                async def call_tool_mcp(name, arguments, meta=None, timeout=None):
                    events.append(f"call {token}")
                    nxt = outcomes.pop(0)
                    if isinstance(nxt, BaseException):
                        raise nxt
                    return nxt

            return _S()

        async def close_where(self, match):
            events.append("close")

    tokens = iter(["stale", "fresh"])

    async def resolve(*args, **kwargs):
        events.append("resolve")
        return ManagedAuth(connection_id=CONN, access_token=next(tokens))

    async def refresh(config, served, failed_access_token):
        events.append(f"refresh fenced on {failed_access_token}")
        return ManagedAuth(connection_id=CONN, access_token="fresh")

    async def go():
        with (
            patch(_CLIENT, return_value=_Client()),
            patch("tai42_skeleton.connectors.token_injection._resolve_for_config", new=resolve),
            patch("tai42_skeleton.connectors.token_injection._force_refresh", new=refresh),
        ):
            return await mcp_tool_call_wrapper(
                managed,
                "lookup",
                _build_input_model(_FakeTool(), 50),
                {"q": "x"},
                advertised_schema=ArgumentSchema(_FakeTool().inputSchema),
            )

    assert asyncio.run(go()) == {"result": "done"}
    assert events == [
        "resolve",
        "call Bearer stale",
        "refresh fenced on stale",
        "call Bearer fresh",
        "close",  # the superseded session, evicted whatever the retry answered
        "resolve",
        "call Bearer fresh",
    ]
