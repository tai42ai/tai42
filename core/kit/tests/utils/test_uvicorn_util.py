import pytest

from tai42_kit.utils.runtime.uvicorn_util import _is_value_token, parse_and_validate_uvicorn_args


class TestIsValueToken:
    @pytest.mark.parametrize(
        ("token", "expected"),
        [
            ("--reload", False),  # double-dash flag
            ("--port=1", False),  # double-dash flag with inline value
            ("-q", False),  # single-dash flag
            ("-abc", False),  # single-dash flag, multi-char
            ("-", False),  # bare dash is not a value
            ("-5", True),  # negative int
            ("-5.5", True),  # negative float
            ("-5e3", True),  # negative scientific notation
            ("8000", True),  # plain number
            ("plain", True),  # plain word
            ("", True),  # empty token is a (degenerate) value
        ],
    )
    def test_table(self, token, expected):
        assert _is_value_token(token) is expected


class TestParseAndValidateUvicornArgs:
    def test_space_separated_pairs(self):
        out = parse_and_validate_uvicorn_args(("--host", "0.0.0.0", "--port", "8080"))
        assert out["host"] == "0.0.0.0"
        assert out["port"] == 8080
        assert isinstance(out["port"], int)

    def test_equals_form(self):
        out = parse_and_validate_uvicorn_args(("--port=9000",))
        assert out["port"] == 9000

    def test_dash_to_underscore_key(self):
        out = parse_and_validate_uvicorn_args(("--log-level", "debug"))
        assert out["log_level"] == "debug"

    def test_bool_true_variants(self):
        out = parse_and_validate_uvicorn_args(("--reload", "yes"))
        assert out["reload"] is True

    def test_bool_false_variants(self):
        out = parse_and_validate_uvicorn_args(("--reload", "off"))
        assert out["reload"] is False

    def test_flag_without_value_is_true(self):
        out = parse_and_validate_uvicorn_args(("--reload",))
        assert out["reload"] is True

    def test_negative_number_treated_as_value(self):
        # The parser recognizes -N as a value rather than the next flag.
        out = parse_and_validate_uvicorn_args(("--port", "-1"))
        assert out["port"] == -1

    def test_negative_float_treated_as_value(self):
        out = parse_and_validate_uvicorn_args(("--ws-ping-interval", "-5.5"))
        assert out["ws_ping_interval"] == -5.5

    def test_single_dash_flag_not_consumed_as_value(self):
        # "-q" is a flag, not a value: the preceding flag stays bare-true and
        # parsing continues at the following tokens.
        out = parse_and_validate_uvicorn_args(("--reload", "-q", "--port", "8000"))
        assert out["reload"] is True
        assert out["port"] == 8000

    @pytest.mark.parametrize(
        "option", ["--log-levle", "--timeout-notify", "--callback-notify", "--app", "--factory", "--return"]
    )
    @pytest.mark.parametrize("rest", [(), ("info",)])
    def test_an_option_the_server_does_not_take_is_refused_by_name(self, option, rest):
        with pytest.raises(ValueError, match=f"^{option} is not an option of the server$"):
            parse_and_validate_uvicorn_args((option, *rest))

    def test_non_flag_tokens_ignored(self):
        out = parse_and_validate_uvicorn_args(("garbage", "--port", "8000"))
        assert out == {"port": 8000}

    @pytest.mark.parametrize(
        ("option", "value"),
        [
            ("--port", "abc"),
            ("--port", "80.5"),
            ("--port", ""),
            ("--limit-concurrency", "ten"),
            ("--limit-concurrency", "true"),
            ("--ws-ping-interval", "true"),
            ("--timeout-keep-alive", "null"),
            ("--headers", "x"),
            ("--lifespan", "sometimes"),
        ],
    )
    def test_a_value_not_of_its_options_type_is_refused_by_name(self, option, value):
        with pytest.raises(ValueError, match=f"^{option}: {value!r} is not "):
            parse_and_validate_uvicorn_args((option, value))
        with pytest.raises(ValueError, match=f"^{option}: "):
            parse_and_validate_uvicorn_args((f"{option}={value}",))

    @pytest.mark.parametrize("option", ["--limit-concurrency", "--port", "--host", "--headers", "--log-level"])
    @pytest.mark.parametrize("rest", [(), ("--reload",), ("-q",)])
    def test_an_option_that_needs_a_value_and_is_given_none_is_refused_by_name(self, option, rest):
        with pytest.raises(ValueError, match=f"^{option} needs a value$"):
            parse_and_validate_uvicorn_args((option, *rest))

    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            (("--limit-concurrency", "10"), {"limit_concurrency": 10}),
            (("--ws-ping-interval", "5"), {"ws_ping_interval": 5.0}),
            (("--ws-ping-interval", "0.5"), {"ws_ping_interval": 0.5}),
            (("--lifespan", "off"), {"lifespan": "off"}),
            (("--loop", "uvloop"), {"loop": "uvloop"}),
            (("--loop", "module:factory"), {"loop": "module:factory"}),
            (("--http", "h11"), {"http": "h11"}),
            (("--log-level", "debug"), {"log_level": "debug"}),
            (("--env-file", ".env"), {"env_file": ".env"}),
            (("--headers", '[["x-a", "1"]]'), {"headers": [["x-a", "1"]]}),
            (("--log-config", '{"version": 1}'), {"log_config": {"version": 1}}),
            (("--log-config", "log.yaml"), {"log_config": "log.yaml"}),
            (("--root-path", ""), {"root_path": ""}),
            (("--use-colors",), {"use_colors": True}),
            (("--app-dir", "src"), {"app_dir": "src"}),
        ],
    )
    def test_a_value_is_read_as_its_options_type(self, args, expected):
        out = parse_and_validate_uvicorn_args(args)
        assert out == expected
        assert [type(value) for value in out.values()] == [type(value) for value in expected.values()]

    def test_flag_followed_by_another_flag_is_true(self):
        # A known flag whose next token is itself a flag takes no value -> "true".
        out = parse_and_validate_uvicorn_args(("--reload", "--port", "8000"))
        assert out["reload"] is True
        assert out["port"] == 8000

    def test_json_value_wrong_type_falls_through_to_cast(self):
        # host is str-typed: json parses "123" to an int, which fails the type
        # check, so it is cast back to the string the str target wants.
        out = parse_and_validate_uvicorn_args(("--host", "123"))
        assert out["host"] == "123"

    def test_bool_unknown_token_raises(self):
        # A bool target with a token in neither true/false set must fail loudly
        # rather than silently casting every non-empty string to True.
        with pytest.raises(ValueError, match=r"^--reload: 'maybe' is not a boolean"):
            parse_and_validate_uvicorn_args(("--reload", "maybe"))

    def test_list_typed_arg_json_value_parsed(self):
        # reload_dirs is typed list[str] | str | None; a JSON array value is
        # loaded as a real list rather than passed through as a raw string.
        out = parse_and_validate_uvicorn_args(("--reload-dirs", '["src"]'))
        assert out["reload_dirs"] == ["src"]

    def test_list_typed_arg_bare_value_passed_raw_not_split(self):
        # A bare (non-JSON) value for a list-typed arg is passed through raw for
        # uvicorn's own validation — it must NOT be fed to list("src") and split
        # into characters.
        out = parse_and_validate_uvicorn_args(("--reload-dirs", "src"))
        assert out["reload_dirs"] == "src"
        assert out["reload_dirs"] != ["s", "r", "c"]
