"""Pure data & text transforms: json, json schema, jq, mcp tool output, string, url, yaml."""

from tai42_kit.utils.data.env_markers import (
    ENV_MARKER_PREFIX,
    ENV_REF,
    EnvMarkerRef,
    EnvRef,
    escape_json_pointer_token,
    format_env_marker,
    is_env_marker,
    parse_env_marker,
    scalar_leaves,
    scan_env_marker_refs,
)
from tai42_kit.utils.data.form_text import render_form_text
from tai42_kit.utils.data.jq_errors import (
    JqBudgetExceededError,
    JqCacheBoundError,
    JqCompileError,
    JqEvaluationError,
    JqNoOutputError,
    JqProgramError,
)
from tai42_kit.utils.data.jq_util import current_user, current_user_of_record, run_jq_bounded, run_jq_first
from tai42_kit.utils.data.json_schema_util import json_schema_to_pydantic_model
from tai42_kit.utils.data.mcp_output_util import (
    extract_tool_error,
    extract_tool_output,
    failed_result,
    tool_has_error,
)
from tai42_kit.utils.data.secret_argument import SecretArgument, accepts_secrets, validate_revealed
from tai42_kit.utils.data.string_util import makefun_func_name, snake_to_pascal, text_to_md5
from tai42_kit.utils.data.url_util import build_url
from tai42_kit.utils.data.yaml_util import (
    ManifestParseCache,
    ManifestShapeError,
    ManifestTagError,
    dump_manifest,
    load_manifest,
    merge_and_dump_manifest,
    parse_manifest_expanded,
)

__all__ = [
    "ENV_MARKER_PREFIX",
    "ENV_REF",
    "EnvMarkerRef",
    "EnvRef",
    "JqBudgetExceededError",
    "JqCacheBoundError",
    "JqCompileError",
    "JqEvaluationError",
    "JqNoOutputError",
    "JqProgramError",
    "ManifestParseCache",
    "ManifestShapeError",
    "ManifestTagError",
    "SecretArgument",
    "accepts_secrets",
    "build_url",
    "current_user",
    "current_user_of_record",
    "dump_manifest",
    "escape_json_pointer_token",
    "extract_tool_error",
    "extract_tool_output",
    "failed_result",
    "format_env_marker",
    "is_env_marker",
    "json_schema_to_pydantic_model",
    "load_manifest",
    "makefun_func_name",
    "merge_and_dump_manifest",
    "parse_env_marker",
    "parse_manifest_expanded",
    "render_form_text",
    "run_jq_bounded",
    "run_jq_first",
    "scalar_leaves",
    "scan_env_marker_refs",
    "snake_to_pascal",
    "text_to_md5",
    "tool_has_error",
    "validate_revealed",
]
