"""Generated route->column shapes for the CLI's table renderer.

DO NOT EDIT BY HAND. Each entry is derived from a route's declared response model
by ``core/skeleton/tests/cli/_gen_route_columns.py``; the drift gate in
``core/skeleton/tests/cli/test_route_columns.py`` fails if this table falls out of
sync with the models. Regenerate with ``python core/skeleton/tests/cli/_gen_route_columns.py``.

``emit_records`` reads a route's shape here: ``items_key`` is the envelope's list
field (``None`` when the body itself is the list) and ``columns`` are the row
model's field names in declaration order (``("value",)`` for a bare-scalar row).
"""

from __future__ import annotations

from typing import NamedTuple


class RouteShape(NamedTuple):
    items_key: str | None
    columns: tuple[str, ...]


ROUTE_TABLE_SHAPES: dict[tuple[str, str], RouteShape] = {
    ("DELETE", "/api/agents-config/entries/{title}"): RouteShape(
        items_key="awaiting_respawn", columns=("name", "keys")
    ),
    ("DELETE", "/api/conversations/persons/{person_id}"): RouteShape(
        items_key=None, columns=("person_id", "removed", "erased", "states_erased", "absorbed_person_ids")
    ),
    ("DELETE", "/api/mcp-config/entries/{title}"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("DELETE", "/api/tools-config/entries/{title}"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("GET", "/api/agent-kinds"): RouteShape(
        items_key="items",
        columns=("name", "description", "capabilities", "kind_settings_schema", "skills_path", "signin_connector"),
    ),
    ("GET", "/api/agents"): RouteShape(
        items_key="items", columns=("name", "kind", "version", "owner", "visibility", "shared_with", "enabled")
    ),
    ("GET", "/api/agents/spec-runnable"): RouteShape(
        items_key="items", columns=("name", "description", "tool_name", "input_schema", "spec_runnable")
    ),
    ("GET", "/api/agents/{name}"): RouteShape(items_key="skills", columns=("name", "source")),
    ("GET", "/api/agents/{name}/versions"): RouteShape(
        items_key=None, columns=("version", "body", "tags", "created_at", "is_current")
    ),
    ("GET", "/api/agents/{name}/versions/{version}"): RouteShape(
        items_key=None, columns=("version", "body", "tags", "created_at", "is_current")
    ),
    ("GET", "/api/auth/api-keys/{user_id}/policy/versions"): RouteShape(
        items_key=None, columns=("version", "body", "tags", "created_at", "is_current")
    ),
    ("GET", "/api/auth/capabilities"): RouteShape(items_key="providers", columns=("name", "mintable")),
    ("GET", "/api/auth/member-actions"): RouteShape(
        items_key="actions",
        columns=("key", "label", "provider_name", "scope", "destructive", "input_schema", "result_schema"),
    ),
    ("GET", "/api/auth/principals"): RouteShape(
        items_key=None, columns=("user_id", "kind", "display_name", "created_by", "disabled", "created_at")
    ),
    ("GET", "/api/auth/public-routes"): RouteShape(items_key=None, columns=("value",)),
    ("GET", "/api/auth/roles"): RouteShape(
        items_key=None, columns=("condition", "name", "description", "scopes", "base_tier", "allow_all", "grants")
    ),
    ("GET", "/api/auth/routes"): RouteShape(
        items_key=None,
        columns=("path", "methods", "mapped", "tags", "summary", "action", "role_reach", "declared_public"),
    ),
    ("GET", "/api/auth/tokens-payload"): RouteShape(
        items_key=None,
        columns=("user_id", "description", "scopes", "policy_data", "condition", "principal", "orphaned"),
    ),
    ("GET", "/api/backup/sections"): RouteShape(items_key=None, columns=("name", "secret")),
    ("GET", "/api/channels"): RouteShape(items_key="channels", columns=("name", "identity_hint")),
    ("GET", "/api/config/profiles"): RouteShape(items_key=None, columns=("name", "description")),
    ("GET", "/api/config/profiles/{name}"): RouteShape(items_key=None, columns=("description", "env", "secret_keys")),
    ("GET", "/api/config/profiles/{name}/versions"): RouteShape(
        items_key=None, columns=("version", "tags", "created_at", "is_current")
    ),
    ("GET", "/api/config/profiles/{name}/versions/{version}"): RouteShape(
        items_key=None, columns=("version", "tags", "created_at", "is_current", "body")
    ),
    ("GET", "/api/config/settings-schema"): RouteShape(
        items_key="groups", columns=("name", "module", "qualname", "fields")
    ),
    ("GET", "/api/connections"): RouteShape(
        items_key="items",
        columns=(
            "connection_id",
            "connector_id",
            "way",
            "kind",
            "owner",
            "visibility",
            "account_identity",
            "state",
            "state_text",
            "vendor_revocation",
            "holds_slot",
            "enabled_sub_services",
            "granted_scopes",
            "scopes_wanted",
            "unreachable_sub_services",
            "created_at",
        ),
    ),
    ("GET", "/api/conversation-configs"): RouteShape(
        items_key="items", columns=("target_kind", "target_name", "multichannel", "greeting_template", "state_binding")
    ),
    ("GET", "/api/conversations"): RouteShape(
        items_key="items",
        columns=(
            "owner",
            "visibility",
            "enabled",
            "shared_with",
            "runs_as",
            "runs_as_fingerprint",
            "transferred_by",
            "transferred_at",
            "cancel_expr",
            "resume_expr",
            "start_expr",
            "extras_expr",
            "route_name",
            "target_kind",
            "target_name",
            "reply_expr",
            "initial_mode",
            "turns_per_hour_override",
            "reply_texts",
            "locale",
            "overlap",
            "door",
            "our_identity",
            "callback_url",
        ),
    ),
    ("GET", "/api/conversations/messages/failed"): RouteShape(
        items_key="items",
        columns=(
            "message_id",
            "route_name",
            "door",
            "thread_id",
            "client_address",
            "our_identity",
            "provider_message_id",
            "callback_url",
            "caller_principal",
            "origin",
            "sent_by",
            "turn_message_id",
            "operator_send",
            "inbound_text",
            "inbound_form",
            "inbound_form_tag",
            "inbound_attachments",
            "inbound_location",
            "inbound_reply_to",
            "inbound_locale",
            "inbound_message_id",
            "inbound_kind",
            "inbound_event",
            "submitted_by",
            "answer_status",
            "answer",
            "answer_parts",
            "error",
            "successor_id",
            "delivery_status",
            "route_missing",
            "sends",
            "ask",
            "ask_reply",
            "attempts",
            "pending_receipt",
            "created_at",
            "updated_at",
        ),
    ),
    ("GET", "/api/conversations/persons/{person_id}"): RouteShape(
        items_key="addresses", columns=("door", "routes", "our_identity", "address", "linked_at")
    ),
    ("GET", "/api/conversations/{route_name}/messages/search"): RouteShape(
        items_key="items",
        columns=(
            "message_id",
            "route_name",
            "door",
            "thread_id",
            "client_address",
            "our_identity",
            "provider_message_id",
            "callback_url",
            "caller_principal",
            "origin",
            "sent_by",
            "turn_message_id",
            "operator_send",
            "inbound_text",
            "inbound_form",
            "inbound_form_tag",
            "inbound_attachments",
            "inbound_location",
            "inbound_reply_to",
            "inbound_locale",
            "inbound_message_id",
            "inbound_kind",
            "inbound_event",
            "submitted_by",
            "answer_status",
            "answer",
            "answer_parts",
            "error",
            "successor_id",
            "delivery_status",
            "route_missing",
            "sends",
            "ask",
            "ask_reply",
            "attempts",
            "pending_receipt",
            "created_at",
            "updated_at",
        ),
    ),
    ("GET", "/api/conversations/{route_name}/messages/{message_id}"): RouteShape(
        items_key="sends", columns=("part", "chars", "provider_message_ids")
    ),
    ("GET", "/api/conversations/{route_name}/threads"): RouteShape(
        items_key="items",
        columns=("thread_id", "client_address", "last_activity_at", "message_count", "last_delivery_status"),
    ),
    ("GET", "/api/conversations/{route_name}/transcript"): RouteShape(
        items_key="items",
        columns=(
            "message_id",
            "route_name",
            "door",
            "thread_id",
            "client_address",
            "our_identity",
            "provider_message_id",
            "callback_url",
            "caller_principal",
            "origin",
            "sent_by",
            "turn_message_id",
            "operator_send",
            "inbound_text",
            "inbound_form",
            "inbound_form_tag",
            "inbound_attachments",
            "inbound_location",
            "inbound_reply_to",
            "inbound_locale",
            "inbound_message_id",
            "inbound_kind",
            "inbound_event",
            "submitted_by",
            "answer_status",
            "answer",
            "answer_parts",
            "error",
            "successor_id",
            "delivery_status",
            "route_missing",
            "sends",
            "ask",
            "ask_reply",
            "attempts",
            "pending_receipt",
            "created_at",
            "updated_at",
        ),
    ),
    ("GET", "/api/doors"): RouteShape(
        items_key="doors", columns=("name", "identity", "thread", "may_start", "studio_page", "owner")
    ),
    ("GET", "/api/extensions"): RouteShape(items_key=None, columns=("name", "kind", "multiple", "config_schema")),
    ("GET", "/api/fleet/workers"): RouteShape(
        items_key="workers",
        columns=("name", "kind", "pid", "generation", "joined_at", "beat_at", "state", "stale", "last_op"),
    ),
    ("GET", "/api/hook-runs"): RouteShape(
        items_key="items",
        columns=(
            "id",
            "topic",
            "hook",
            "status",
            "attempts",
            "next_attempt_at",
            "acted",
            "acted_ids",
            "claim_intent",
            "last_error",
            "last_error_kind",
            "created_at",
            "failed_at",
        ),
    ),
    ("GET", "/api/hooks"): RouteShape(
        items_key="items",
        columns=(
            "owner",
            "visibility",
            "enabled",
            "shared_with",
            "runs_as",
            "runs_as_fingerprint",
            "transferred_by",
            "transferred_at",
            "cancel_expr",
            "resume_expr",
            "start_expr",
            "extras_expr",
            "condition",
            "name",
            "topic",
            "tool",
            "tool_kwargs",
            "subject",
            "state_binding",
        ),
    ),
    ("GET", "/api/hooks/trigger-links"): RouteShape(
        items_key="items",
        columns=(
            "owner",
            "visibility",
            "enabled",
            "shared_with",
            "runs_as",
            "runs_as_fingerprint",
            "transferred_by",
            "transferred_at",
            "name",
            "topic",
            "require_api_key",
            "tool_kwargs",
            "created_at",
            "expires_at",
            "token_hash_prefix",
            "trigger_auth",
        ),
    ),
    ("GET", "/api/hooks/verifiers"): RouteShape(items_key=None, columns=("value",)),
    ("GET", "/api/interactions"): RouteShape(
        items_key="items",
        columns=(
            "interaction_id",
            "group_id",
            "question",
            "answer_format",
            "format_payload",
            "created_at",
            "timeout_at",
            "sensitive",
            "server_verified",
            "channel",
            "recipient",
            "origin",
            "audience",
            "media",
            "payload",
        ),
    ),
    ("GET", "/api/interactions/pending"): RouteShape(
        items_key="items",
        columns=(
            "interaction_id",
            "group_id",
            "question",
            "channel",
            "recipient",
            "audience",
            "thread_id",
            "expiry_at",
            "created_at",
            "mode",
        ),
    ),
    ("GET", "/api/manifest/mcp-env-refs"): RouteShape(items_key=None, columns=("var", "pointer", "has_default", "set")),
    ("GET", "/api/marketplace/categories"): RouteShape(items_key=None, columns=("value",)),
    ("GET", "/api/marketplace/installed"): RouteShape(
        items_key="installed",
        columns=(
            "ref",
            "version",
            "source",
            "delivery",
            "installed_at",
            "latest",
            "update_available",
            "incompatible_newer",
            "missing_upstream",
            "compat",
            "items",
            "route_mounts",
        ),
    ),
    ("GET", "/api/marketplace/items/{item}/connectors/{connector}/vendor-app/discovery"): RouteShape(
        items_key=None, columns=("authorization_servers", "redirect_uri", "client_set")
    ),
    ("GET", "/api/marketplace/kinds"): RouteShape(items_key=None, columns=("value",)),
    ("GET", "/api/mcp-status"): RouteShape(
        items_key="failed", columns=("title", "status", "category", "message", "http_status")
    ),
    ("GET", "/api/mcp-status/failed"): RouteShape(
        items_key="results", columns=("name", "outcome", "payload", "error", "detail")
    ),
    ("GET", "/api/notifications"): RouteShape(
        items_key="notifications",
        columns=(
            "id",
            "message",
            "recipient",
            "audience",
            "owner",
            "key",
            "about",
            "media",
            "template",
            "options",
            "location",
            "sections",
            "header",
            "footer",
            "schema",
            "data",
            "pages",
            "wording",
            "created_at",
        ),
    ),
    ("GET", "/api/observability/runs/{trace_id}/trace/outline"): RouteShape(
        items_key="spans",
        columns=(
            "id",
            "parentId",
            "traceId",
            "name",
            "kind",
            "level",
            "statusMessage",
            "start",
            "end",
            "model",
            "inputTokens",
            "outputTokens",
            "totalTokens",
            "metadata",
        ),
    ),
    ("GET", "/api/ownership/team-things"): RouteShape(items_key="items", columns=("name", "kind", "owner", "enabled")),
    ("GET", "/api/plugins"): RouteShape(
        items_key=None, columns=("name", "version", "api_version", "entry", "integrity", "contributions", "mounts")
    ),
    ("GET", "/api/presets"): RouteShape(
        items_key=None,
        columns=(
            "owner",
            "visibility",
            "enabled",
            "shared_with",
            "runs_as",
            "runs_as_fingerprint",
            "transferred_by",
            "transferred_at",
            "name",
            "base_tool",
            "description",
            "active_version",
            "extensions",
            "output_schema",
            "input_schema",
            "input_map",
            "output_map",
            "conflicted",
            "conflicted_reason",
            "uses",
            "used_by",
        ),
    ),
    ("GET", "/api/presets/{name}/referees"): RouteShape(
        items_key="holders", columns=("kind", "tag", "name", "locator", "summary", "owned_kind")
    ),
    ("GET", "/api/presets/{name}/versions"): RouteShape(
        items_key=None, columns=("version", "body", "tags", "created_at", "is_current")
    ),
    ("GET", "/api/presets/{name}/versions/{version}"): RouteShape(
        items_key=None, columns=("version", "body", "tags", "created_at", "is_current")
    ),
    ("GET", "/api/runs"): RouteShape(
        items_key="items",
        columns=(
            "runId",
            "kind",
            "door",
            "principal",
            "key",
            "tool",
            "preset",
            "version",
            "outcome",
            "startedAt",
            "endedAt",
            "costUsd",
            "inputTokens",
            "outputTokens",
            "traceId",
            "session",
            "turn",
            "interactionId",
            "attempts",
            "calls",
            "connections",
            "resumedInteractions",
        ),
    ),
    ("GET", "/api/schedules"): RouteShape(
        items_key=None,
        columns=(
            "name",
            "tool",
            "cadence",
            "paused",
            "enabled",
            "owner",
            "visibility",
            "shared_with",
            "transferred_by",
            "transferred_at",
            "next_run_at_ts",
            "next_run_at_iso",
            "error",
        ),
    ),
    ("GET", "/api/sessions"): RouteShape(
        items_key="items",
        columns=(
            "owner",
            "visibility",
            "enabled",
            "shared_with",
            "runs_as",
            "runs_as_fingerprint",
            "transferred_by",
            "transferred_at",
            "id",
            "key",
            "origin",
            "forked_from",
            "agent",
            "agent_version",
            "built_version",
            "kind",
            "state",
            "keep_running",
            "network",
            "sandbox_session_id",
            "opened_at",
            "last_turn_at",
            "last_work_at",
            "last_files_at",
            "closed_at",
            "expires_at",
            "expiry_cause",
            "kind_state_until",
            "removal_at",
            "idle_shutdown_seconds",
            "open_work",
            "holder",
            "lease_until",
            "compute",
            "compute_cause",
            "compute_detail",
        ),
    ),
    ("GET", "/api/state-pending-saves"): RouteShape(
        items_key="items",
        columns=(
            "id",
            "status",
            "run_id",
            "states",
            "subjects",
            "calls",
            "attempts",
            "last_error",
            "failed_phase",
            "created_at",
            "failed_at",
        ),
    ),
    ("GET", "/api/state-templates"): RouteShape(
        items_key=None,
        columns=(
            "kind",
            "name",
            "description",
            "parameters",
            "schema_",
            "regimes",
            "declarations",
            "trace",
            "template_jq",
            "reconcile",
            "attached_to",
            "shipped_default",
        ),
    ),
    ("GET", "/api/state-templates/{name}"): RouteShape(items_key="regimes", columns=("path", "regime")),
    ("GET", "/api/states"): RouteShape(
        items_key=None,
        columns=(
            "name",
            "description",
            "schema_",
            "subject_kinds",
            "default_subject_kind",
            "retention_days",
            "effective_schema",
            "regimes",
            "updated_at",
        ),
    ),
    ("GET", "/api/states/{name}/attachments"): RouteShape(
        items_key=None, columns=("template", "path", "parameters", "declarations", "state")
    ),
    ("GET", "/api/states/{name}/attachments/{template}"): RouteShape(
        items_key=None, columns=("template", "path", "parameters", "declarations", "state")
    ),
    ("GET", "/api/states/{name}/attachments/{template}/referees"): RouteShape(
        items_key="holders", columns=("kind", "tag", "name", "locator", "summary", "owned_kind")
    ),
    ("GET", "/api/states/{name}/consumers"): RouteShape(
        items_key=None, columns=("kind", "name", "detail", "link", "unavailable")
    ),
    ("GET", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/writes"): RouteShape(
        items_key="items", columns=("seq", "at", "origin", "paths")
    ),
    ("GET", "/api/states/{name}/subjects"): RouteShape(items_key="subjects", columns=("subject", "updated_at")),
    ("GET", "/api/storage/resources"): RouteShape(
        items_key="resources",
        columns=(
            "owner",
            "visibility",
            "enabled",
            "shared_with",
            "runs_as",
            "runs_as_fingerprint",
            "transferred_by",
            "transferred_at",
            "id",
        ),
    ),
    ("GET", "/api/system/kinds"): RouteShape(items_key=None, columns=("kind", "state", "plugin", "detail")),
    ("GET", "/api/templates"): RouteShape(items_key=None, columns=("value",)),
    ("GET", "/api/tool-runs"): RouteShape(
        items_key=None, columns=("run_id", "tool_name", "status", "started_at", "finished_at")
    ),
    ("GET", "/api/tools"): RouteShape(items_key=None, columns=("value",)),
    ("GET", "/api/tools/tags"): RouteShape(
        items_key=None, columns=("name", "description", "tags", "hidden", "badges", "schedulable")
    ),
    ("PATCH", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"): RouteShape(
        items_key="folded_from", columns=("target_kind", "target_name", "kind", "key")
    ),
    ("POST", "/api/agents"): RouteShape(items_key="skills", columns=("name", "source")),
    ("POST", "/api/agents-config/entries"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("POST", "/api/agents/{name}/rename"): RouteShape(items_key="skills", columns=("name", "source")),
    ("POST", "/api/agents/{name}/rollback"): RouteShape(items_key="skills", columns=("name", "source")),
    ("POST", "/api/agents/{name}/versions"): RouteShape(items_key="skills", columns=("name", "source")),
    ("POST", "/api/api-tools"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("POST", "/api/auth/api-keys/{user_id}/scopes"): RouteShape(
        items_key=None, columns=("user_id", "updated", "scopes")
    ),
    ("POST", "/api/auth/roles"): RouteShape(
        items_key=None, columns=("condition", "name", "description", "scopes", "base_tier", "allow_all", "grants")
    ),
    ("POST", "/api/auth/roles/{name}/grants"): RouteShape(
        items_key=None, columns=("condition", "name", "description", "scopes", "base_tier", "allow_all", "grants")
    ),
    ("POST", "/api/auth/roles/{name}/rollback"): RouteShape(
        items_key=None, columns=("condition", "name", "description", "scopes", "base_tier", "allow_all", "grants")
    ),
    ("POST", "/api/config/env"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("POST", "/api/hook-runs/{id}/retry"): RouteShape(
        items_key=None,
        columns=(
            "id",
            "topic",
            "hook",
            "status",
            "attempts",
            "next_attempt_at",
            "acted",
            "acted_ids",
            "claim_intent",
            "last_error",
            "last_error_kind",
            "created_at",
            "failed_at",
        ),
    ),
    ("POST", "/api/manifest/replace"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("POST", "/api/marketplace/uninstall"): RouteShape(
        items_key=None, columns=("ref", "uninstalled", "manifest_written", "reload", "notes")
    ),
    ("POST", "/api/mcp-config"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("POST", "/api/mcp-config/entries"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("POST", "/api/mcp-config/secret-env"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("POST", "/api/mcp-status/reload-failed"): RouteShape(
        items_key="results", columns=("name", "outcome", "payload", "error", "detail")
    ),
    ("POST", "/api/mcp-status/{title}/deregister"): RouteShape(
        items_key="results", columns=("name", "outcome", "payload", "error", "detail")
    ),
    ("POST", "/api/mcp-status/{title}/reload"): RouteShape(
        items_key="results", columns=("name", "outcome", "payload", "error", "detail")
    ),
    ("POST", "/api/presets/{name}/versions"): RouteShape(
        items_key=None, columns=("version", "body", "tags", "created_at", "is_current", "fanout")
    ),
    ("POST", "/api/states/{name}/records/search"): RouteShape(items_key="matches", columns=("subject", "updated_at")),
    ("POST", "/api/states/{name}/records/validate"): RouteShape(items_key="reasons", columns=("path", "message")),
    ("POST", "/api/sub-mcp"): RouteShape(items_key=None, columns=("slug", "tools", "transport")),
    ("POST", "/api/tools-config/entries"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("POST", "/api/tools/reload"): RouteShape(
        items_key="results", columns=("name", "outcome", "payload", "error", "detail")
    ),
    ("POST", "/api/tools/remove"): RouteShape(
        items_key="results", columns=("name", "outcome", "payload", "error", "detail")
    ),
    ("POST", "/api/tools/{name}/extensions"): RouteShape(items_key="awaiting_respawn", columns=("name", "keys")),
    ("PUT", "/api/agents/{name}/versions/{version}/tags"): RouteShape(
        items_key=None, columns=("name", "version", "tags")
    ),
    ("PUT", "/api/auth/roles/{name}"): RouteShape(
        items_key=None, columns=("condition", "name", "description", "scopes", "base_tier", "allow_all", "grants")
    ),
    ("PUT", "/api/connections/{connection_id}/sub-services"): RouteShape(
        items_key=None,
        columns=("connection_id", "enabled_sub_services", "consent_required", "flow_id", "authorize_url"),
    ),
    ("PUT", "/api/conversations/persons/{person_id}/locale"): RouteShape(
        items_key="addresses", columns=("door", "routes", "our_identity", "address", "linked_at")
    ),
    ("PUT", "/api/mcp-config/entries/{title}/tool-filter"): RouteShape(
        items_key="awaiting_respawn", columns=("name", "keys")
    ),
    ("PUT", "/api/presets/{name}/versions/{version}/tags"): RouteShape(
        items_key=None, columns=("name", "version", "tags")
    ),
    ("PUT", "/api/state-templates/{name}"): RouteShape(items_key="regimes", columns=("path", "regime")),
    ("PUT", "/api/states/{name}"): RouteShape(
        items_key=None,
        columns=(
            "name",
            "description",
            "schema_",
            "subject_kinds",
            "default_subject_kind",
            "retention_days",
            "effective_schema",
            "regimes",
            "updated_at",
            "held",
        ),
    ),
    ("PUT", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"): RouteShape(
        items_key="folded_from", columns=("target_kind", "target_name", "kind", "key")
    ),
}
