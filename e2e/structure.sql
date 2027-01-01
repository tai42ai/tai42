CREATE DOMAIN public.principal_kind AS text
	CONSTRAINT principal_kind_check CHECK ((VALUE = ANY (ARRAY['human'::text, 'service'::text, 'deployment'::text])));



CREATE FUNCTION public.versioned_document_versions_role_audit_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF (SELECT kind FROM versioned_documents WHERE id = OLD.document_id) = 'role_audit' THEN
        RAISE EXCEPTION
            'role_audit version rows are immutable and append-only: % on document_id=% version=% is forbidden',
            TG_OP, OLD.document_id, OLD.version;
    END IF;
    RETURN COALESCE(NEW, OLD);
END;
$$;



CREATE FUNCTION public.versioned_documents_role_audit_guard_update() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF OLD.kind = 'role_audit' AND (
        NEW.id IS DISTINCT FROM OLD.id
        OR NEW.kind IS DISTINCT FROM OLD.kind
        OR NEW.name IS DISTINCT FROM OLD.name
        OR NEW.is_active IS DISTINCT FROM OLD.is_active
        OR NEW.created_at IS DISTINCT FROM OLD.created_at
    ) THEN
        RAISE EXCEPTION
            'role_audit documents are append-only: only active_version may change (id=%, name=%)',
            OLD.id, OLD.name;
    END IF;
    RETURN NEW;
END;
$$;



CREATE FUNCTION public.versioned_documents_role_audit_no_delete() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF OLD.kind = 'role_audit' THEN
        RAISE EXCEPTION
            'role_audit documents cannot be deleted: the security audit trail is append-only (id=%, name=%)',
            OLD.id, OLD.name;
    END IF;
    RETURN OLD;
END;
$$;





CREATE TABLE public.access_control_policies (
    id bigint NOT NULL,
    user_id text NOT NULL,
    scopes text[] DEFAULT '{}'::text[] NOT NULL,
    policy_data jsonb DEFAULT '{}'::jsonb NOT NULL,
    condition jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE SEQUENCE public.access_control_policies_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



ALTER SEQUENCE public.access_control_policies_id_seq OWNED BY public.access_control_policies.id;



CREATE TABLE public.access_control_principals (
    user_id text NOT NULL,
    kind public.principal_kind NOT NULL,
    display_name text NOT NULL,
    created_by text,
    disabled boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE TABLE public.access_control_routes (
    id bigint NOT NULL,
    url text NOT NULL,
    scope_id text NOT NULL,
    pattern text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE SEQUENCE public.access_control_routes_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



ALTER SEQUENCE public.access_control_routes_id_seq OWNED BY public.access_control_routes.id;



CREATE TABLE public.accounts_invites (
    id bigint NOT NULL,
    token_hash text NOT NULL,
    user_id text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    consumed_at timestamp with time zone
);



CREATE SEQUENCE public.accounts_invites_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



ALTER SEQUENCE public.accounts_invites_id_seq OWNED BY public.accounts_invites.id;



CREATE TABLE public.accounts_sessions (
    id bigint NOT NULL,
    token_hash text NOT NULL,
    user_id text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    absolute_expires_at timestamp with time zone NOT NULL
);



CREATE SEQUENCE public.accounts_sessions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



ALTER SEQUENCE public.accounts_sessions_id_seq OWNED BY public.accounts_sessions.id;



CREATE TABLE public.accounts_users (
    id bigint NOT NULL,
    user_id text NOT NULL,
    email text NOT NULL,
    password_hash text,
    disabled boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE SEQUENCE public.accounts_users_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



ALTER SEQUENCE public.accounts_users_id_seq OWNED BY public.accounts_users.id;



CREATE TABLE public.connector_category (
    id text NOT NULL,
    display_name text NOT NULL,
    sort_order integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE TABLE public.connector_connections (
    connection_id uuid NOT NULL,
    connector_id text NOT NULL,
    connector_display_name text NOT NULL,
    way text NOT NULL,
    kind text NOT NULL,
    owner text NOT NULL,
    visibility text NOT NULL,
    shared_with text,
    runs_as text,
    runs_as_fingerprint text,
    transferred_by text,
    transferred_at timestamp with time zone,
    account_identity text,
    details jsonb NOT NULL,
    settings jsonb NOT NULL,
    enabled_sub_services text[] NOT NULL,
    granted_scopes text[] NOT NULL,
    scopes_wanted text[] NOT NULL,
    access_token_expires_at timestamp with time zone,
    "grant" jsonb,
    state text NOT NULL,
    state_text text,
    vendor_revocation text,
    single boolean,
    created_at timestamp with time zone NOT NULL,
    credential_written_at timestamp with time zone NOT NULL,
    encrypted_blob bytea NOT NULL,
    session_expires_at timestamp with time zone,
    cache_version bigint DEFAULT ((EXTRACT(epoch FROM clock_timestamp()) * (1000000)::numeric))::bigint NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT connector_connections_kind_check CHECK ((kind = ANY (ARRAY['oauth'::text, 'form'::text, 'external'::text, 'none'::text]))),
    CONSTRAINT connector_connections_state_check CHECK ((state = ANY (ARRAY['connected'::text, 'expired'::text, 'revoked'::text, 'error'::text]))),
    CONSTRAINT connector_connections_vendor_revocation_check CHECK ((vendor_revocation = ANY (ARRAY['revoked'::text, 'skipped'::text, 'failed'::text]))),
    CONSTRAINT connector_connections_visibility_check CHECK ((visibility = ANY (ARRAY['private'::text, 'shared'::text])))
);



CREATE TABLE public.connector_oauth_clients (
    client_row_id uuid NOT NULL,
    connector_id text NOT NULL,
    issuer text NOT NULL,
    client_id text NOT NULL,
    source text NOT NULL,
    redirect_uri text,
    secret_expires_at timestamp with time zone,
    dead boolean DEFAULT false NOT NULL,
    encrypted_blob bytea NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT connector_oauth_clients_source_check CHECK ((source = ANY (ARRAY['manual'::text, 'dynamic'::text])))
);



CREATE TABLE public.custom_connectors (
    connector_id text NOT NULL COLLATE pg_catalog."C",
    name text NOT NULL,
    display_name text NOT NULL,
    description text NOT NULL,
    category text NOT NULL,
    type text NOT NULL,
    definition json NOT NULL,
    credential jsonb NOT NULL,
    prepared jsonb NOT NULL,
    sandbox_profile text,
    session_ttl_seconds bigint,
    ownership jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT custom_connectors_definition_check CHECK (((definition)::jsonb IS NOT NULL))
);



CREATE TABLE public.jq_library_files (
    key text NOT NULL COLLATE pg_catalog."C",
    ownership jsonb NOT NULL,
    source text NOT NULL
);



CREATE TABLE public.managed_entry_listings (
    title text NOT NULL,
    connector_id text NOT NULL,
    tools json NOT NULL,
    listed_at timestamp with time zone NOT NULL,
    CONSTRAINT managed_entry_listings_tools_check CHECK (((tools)::jsonb IS NOT NULL))
);



CREATE TABLE public.marketplace_installs (
    ref text NOT NULL,
    version text NOT NULL,
    source text NOT NULL,
    repository_url text,
    tag text,
    artifact_ref text,
    sha256 text,
    spec jsonb NOT NULL,
    contract_version text,
    skeleton_version text,
    route_mounts jsonb DEFAULT '{}'::jsonb NOT NULL,
    installed_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT marketplace_installs_source_check CHECK ((source = ANY (ARRAY['pypi'::text, 'github'::text, 'spec'::text])))
);



CREATE TABLE public.media_conversions (
    owner text,
    from_format text NOT NULL,
    to_format text NOT NULL,
    tool text NOT NULL,
    file_argument text NOT NULL,
    is_default boolean NOT NULL,
    declared_by text NOT NULL,
    declared_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT media_conversions_check CHECK ((from_format <> to_format))
);



CREATE TABLE public.mounted_server_settings (
    connector_id text NOT NULL,
    sub_service text,
    include text[] NOT NULL,
    exclude text[] NOT NULL,
    extensions jsonb NOT NULL,
    call_timeout_seconds double precision,
    probe_timeout_seconds double precision,
    schema_max_depth integer
);



CREATE TABLE public.owner_transfers (
    id uuid NOT NULL,
    kind text NOT NULL,
    name text NOT NULL,
    former_owner text NOT NULL,
    former_owner_name text NOT NULL,
    former_owner_kind public.principal_kind NOT NULL,
    owner text NOT NULL,
    owner_name text NOT NULL,
    transferred_by text NOT NULL,
    transferred_by_name text NOT NULL,
    transferred_at timestamp with time zone NOT NULL,
    landed_at timestamp with time zone,
    told_at timestamp with time zone,
    holder text,
    lease_until timestamp with time zone
);



CREATE TABLE public.person_limits (
    person text NOT NULL,
    max_open_sessions bigint,
    max_agents bigint,
    max_lifetime_seconds bigint,
    network_reach text,
    environment_reach text,
    share_with_everyone boolean,
    max_publications bigint,
    max_apps bigint,
    max_publication_version_bytes bigint,
    publish_not_live boolean,
    CONSTRAINT person_limits_environment_reach_check CHECK ((environment_reach = ANY (ARRAY['base'::text, 'custom'::text]))),
    CONSTRAINT person_limits_max_agents_check CHECK ((max_agents > 0)),
    CONSTRAINT person_limits_max_apps_check CHECK ((max_apps > 0)),
    CONSTRAINT person_limits_max_lifetime_seconds_check CHECK ((max_lifetime_seconds > 0)),
    CONSTRAINT person_limits_max_open_sessions_check CHECK ((max_open_sessions > 0)),
    CONSTRAINT person_limits_max_publication_version_bytes_check CHECK ((max_publication_version_bytes > 0)),
    CONSTRAINT person_limits_max_publications_check CHECK ((max_publications > 0)),
    CONSTRAINT person_limits_network_reach_check CHECK ((network_reach = ANY (ARRAY['open'::text, 'tools-only'::text])))
);



CREATE TABLE public.principal_ends (
    id uuid NOT NULL,
    principal text NOT NULL,
    principal_name text NOT NULL,
    principal_kind public.principal_kind NOT NULL,
    performed_by text NOT NULL,
    performed_by_name text NOT NULL,
    administrator text NOT NULL,
    administrator_name text NOT NULL,
    administrator_kind public.principal_kind NOT NULL,
    kind text NOT NULL,
    works_on jsonb NOT NULL,
    holders jsonb DEFAULT '[]'::jsonb NOT NULL,
    expired jsonb DEFAULT '[]'::jsonb NOT NULL,
    revoked jsonb DEFAULT '[]'::jsonb NOT NULL,
    removed_with_account jsonb DEFAULT '[]'::jsonb NOT NULL,
    passed jsonb DEFAULT '[]'::jsonb NOT NULL,
    needs_key jsonb DEFAULT '[]'::jsonb NOT NULL,
    released jsonb DEFAULT '[]'::jsonb NOT NULL,
    written_at timestamp with time zone DEFAULT now() NOT NULL,
    done_at timestamp with time zone,
    administrator_told_at timestamp with time zone,
    owner_told_at timestamp with time zone,
    holder text,
    lease_until timestamp with time zone,
    CONSTRAINT principal_ends_kind_check CHECK ((kind = ANY (ARRAY['disabled'::text, 'removed'::text])))
);



CREATE TABLE public.publication_apps (
    document_id bigint NOT NULL,
    lane text NOT NULL,
    session text,
    held_version integer,
    held_profile text,
    starting_since timestamp with time zone,
    started_at timestamp with time zone,
    start_outcome text,
    start_error text,
    start_output text,
    CONSTRAINT publication_apps_lane_check CHECK ((lane = ANY (ARRAY['live'::text, 'test'::text]))),
    CONSTRAINT publication_apps_start_outcome_check CHECK ((start_outcome = ANY (ARRAY['ok'::text, 'start_failed'::text, 'sandbox_failed'::text])))
);



CREATE TABLE public.publication_settings (
    document_id bigint NOT NULL,
    tools text[] DEFAULT '{}'::text[] NOT NULL,
    sandbox_profile text,
    target text,
    domain text,
    test_token text
);



CREATE TABLE public.run_calls (
    run_id text NOT NULL,
    "position" bigint NOT NULL,
    entry json NOT NULL
);



ALTER TABLE public.run_calls ALTER COLUMN "position" ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.run_calls_position_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);



CREATE TABLE public.run_index (
    run_id text NOT NULL,
    kind text NOT NULL,
    door text NOT NULL,
    principal text,
    key text,
    tool_name text,
    preset_name text,
    preset_version integer,
    trace_id text,
    session_id text,
    turn integer,
    interaction_id text,
    outcome text DEFAULT 'running'::text NOT NULL,
    error text,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    ended_at timestamp with time zone,
    cost_usd double precision,
    input_tokens bigint,
    output_tokens bigint,
    attempts jsonb DEFAULT '[]'::jsonb NOT NULL,
    connections jsonb DEFAULT '[]'::jsonb NOT NULL,
    resumed_interactions jsonb DEFAULT '[]'::jsonb NOT NULL,
    order_key uuid DEFAULT gen_random_uuid() NOT NULL,
    CONSTRAINT run_index_kind_check CHECK ((kind = ANY (ARRAY['tool'::text, 'model-call'::text, 'turn'::text]))),
    CONSTRAINT run_index_outcome_check CHECK ((outcome = ANY (ARRAY['running'::text, 'success'::text, 'error'::text, 'parked'::text, 'aborted'::text])))
);



CREATE TABLE public.sandbox_profiles (
    name text NOT NULL COLLATE pg_catalog."C",
    description text DEFAULT ''::text NOT NULL,
    network text,
    cpu double precision,
    memory_mb bigint,
    disk_class text,
    idle_seconds bigint NOT NULL,
    ownership jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT sandbox_profiles_cpu_check CHECK ((cpu > (0)::double precision)),
    CONSTRAINT sandbox_profiles_disk_class_check CHECK ((disk_class <> ''::text)),
    CONSTRAINT sandbox_profiles_idle_seconds_check CHECK ((idle_seconds > 0)),
    CONSTRAINT sandbox_profiles_memory_mb_check CHECK ((memory_mb > 0))
);



CREATE TABLE public.session_commands (
    id bigint NOT NULL,
    session_id text NOT NULL,
    kind text NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    written_at timestamp with time zone DEFAULT now() NOT NULL,
    taken_at timestamp with time zone,
    taken_by text,
    done_at timestamp with time zone,
    CONSTRAINT session_commands_kind_check CHECK ((kind = ANY (ARRAY['open'::text, 'input'::text, 'answer'::text, 'stop'::text, 'close'::text, 'agent_version'::text, 'fork'::text, 'rewind'::text, 'engine_turn'::text, 'fail'::text, 'wake'::text, 'sleep'::text, 'expire'::text, 'remove'::text, 'withdraw'::text])))
);



CREATE SEQUENCE public.session_commands_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



ALTER SEQUENCE public.session_commands_id_seq OWNED BY public.session_commands.id;



CREATE TABLE public.session_events (
    session_id text NOT NULL,
    seq bigint NOT NULL,
    turn integer NOT NULL,
    work_id text,
    at timestamp with time zone DEFAULT now() NOT NULL,
    event text NOT NULL,
    data jsonb NOT NULL,
    frame_id text
);



CREATE TABLE public.session_inputs (
    input_id text NOT NULL,
    session_id text NOT NULL,
    received_at timestamp with time zone DEFAULT now() NOT NULL,
    text text,
    attachments jsonb DEFAULT '[]'::jsonb NOT NULL,
    door text NOT NULL,
    key text,
    reply_to jsonb,
    turn integer,
    shaped jsonb,
    binding jsonb
);



CREATE TABLE public.session_map (
    kind text NOT NULL,
    name text NOT NULL,
    key text NOT NULL,
    session_id text NOT NULL
);



CREATE TABLE public.sessions (
    id text NOT NULL,
    owner text NOT NULL,
    key text,
    origin jsonb,
    forked_from jsonb,
    agent text NOT NULL,
    agent_version integer NOT NULL,
    built_version integer,
    started_builds integer[] DEFAULT '{}'::integer[] NOT NULL,
    kind text NOT NULL,
    state text NOT NULL,
    keep_running boolean NOT NULL,
    sandbox_profile text NOT NULL,
    network text NOT NULL,
    cpu double precision,
    memory_mb bigint,
    disk_class text,
    idle_seconds bigint NOT NULL,
    sandbox_session_id text,
    opened_at timestamp with time zone DEFAULT now() NOT NULL,
    last_turn_at timestamp with time zone,
    last_work_at timestamp with time zone,
    last_files_at timestamp with time zone,
    closed_at timestamp with time zone,
    expires_at timestamp with time zone NOT NULL,
    expiry_cause text NOT NULL,
    kind_state_until timestamp with time zone,
    removal_at timestamp with time zone,
    open_work jsonb DEFAULT '{}'::jsonb NOT NULL,
    holder text,
    lease_until timestamp with time zone,
    event_seq bigint DEFAULT 0 NOT NULL,
    tool_reach jsonb,
    CONSTRAINT sessions_agent_version_check CHECK ((agent_version > 0)),
    CONSTRAINT sessions_expiry_cause_check CHECK ((expiry_cause = ANY (ARRAY['lifetime'::text, 'kind_state'::text, 'account_ended'::text]))),
    CONSTRAINT sessions_idle_seconds_check CHECK ((idle_seconds > 0)),
    CONSTRAINT sessions_network_check CHECK ((network = ANY (ARRAY['none'::text, 'internal'::text, 'egress'::text]))),
    CONSTRAINT sessions_state_check CHECK ((state = ANY (ARRAY['opening'::text, 'idle'::text, 'running'::text, 'waiting'::text, 'failed'::text, 'expired'::text, 'closing'::text, 'closed'::text])))
);



CREATE TABLE public.state_applied_ops (
    state text NOT NULL,
    target_kind text NOT NULL,
    target_name text NOT NULL,
    subject_kind text NOT NULL,
    subject_key text NOT NULL,
    op_id text NOT NULL,
    applied_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE TABLE public.state_attachments (
    state text NOT NULL,
    template text NOT NULL,
    template_id text NOT NULL,
    path jsonb DEFAULT '[]'::jsonb NOT NULL,
    parameters json DEFAULT '{}'::json NOT NULL,
    declarations json DEFAULT '{}'::json NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT state_attachments_declarations_check CHECK (((declarations)::jsonb IS NOT NULL)),
    CONSTRAINT state_attachments_parameters_check CHECK (((parameters)::jsonb IS NOT NULL))
);



CREATE SEQUENCE public.state_catalog_versions
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



CREATE TABLE public.state_declarations (
    name text NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    schema json DEFAULT '{}'::json NOT NULL,
    effective_schema json DEFAULT '{}'::json NOT NULL,
    subject_kinds jsonb DEFAULT '[]'::jsonb NOT NULL,
    default_subject_kind text DEFAULT ''::text NOT NULL,
    retention_days integer,
    ownership jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version bigint DEFAULT nextval('public.state_catalog_versions'::regclass) NOT NULL,
    CONSTRAINT state_declarations_effective_schema_check CHECK (((effective_schema)::jsonb IS NOT NULL)),
    CONSTRAINT state_declarations_schema_check CHECK (((schema)::jsonb IS NOT NULL))
);



CREATE TABLE public.state_migrations (
    state text NOT NULL,
    from_version bigint NOT NULL,
    to_version bigint NOT NULL,
    program text NOT NULL,
    records integer NOT NULL,
    applied_at timestamp with time zone DEFAULT now() NOT NULL,
    door text NOT NULL,
    actor text,
    template text,
    path jsonb
);



CREATE TABLE public.state_outbox (
    id bigint NOT NULL,
    status text NOT NULL,
    record_keys text[] NOT NULL,
    subject_keys text[] NOT NULL,
    targets text[] NOT NULL,
    states text[] NOT NULL,
    run_id text,
    trace_id text,
    parent_span_id text,
    records json NOT NULL,
    subjects json NOT NULL,
    calls json NOT NULL,
    calls_done integer DEFAULT 0 NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp with time zone,
    claimed_by text,
    lease_until timestamp with time zone,
    last_error text,
    failed_phase text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    applicable_at timestamp with time zone,
    records_applied_at timestamp with time zone,
    failed_at timestamp with time zone,
    turn_id text,
    landed_status text,
    CONSTRAINT state_outbox_calls_check CHECK (((calls)::jsonb IS NOT NULL)),
    CONSTRAINT state_outbox_records_check CHECK (((records)::jsonb IS NOT NULL)),
    CONSTRAINT state_outbox_subjects_check CHECK (((subjects)::jsonb IS NOT NULL))
);



CREATE SEQUENCE public.state_outbox_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



ALTER SEQUENCE public.state_outbox_id_seq OWNED BY public.state_outbox.id;



CREATE TABLE public.state_records (
    state text NOT NULL,
    target_kind text NOT NULL,
    target_name text NOT NULL,
    subject_kind text NOT NULL,
    subject_key text NOT NULL,
    data json DEFAULT '{}'::json NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE TABLE public.state_subject_aliases (
    state text NOT NULL,
    target_kind text NOT NULL,
    target_name text NOT NULL,
    alias_kind text NOT NULL,
    alias_key text NOT NULL,
    canonical_kind text NOT NULL,
    canonical_key text NOT NULL,
    mode text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE TABLE public.state_templates (
    name text NOT NULL,
    id text NOT NULL,
    body json DEFAULT '{}'::json NOT NULL,
    programs json DEFAULT '{}'::json NOT NULL,
    jq_source text,
    ownership jsonb NOT NULL,
    shipped_hash text,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version bigint DEFAULT nextval('public.state_catalog_versions'::regclass) NOT NULL,
    CONSTRAINT state_templates_body_check CHECK (((body)::jsonb IS NOT NULL)),
    CONSTRAINT state_templates_programs_check CHECK (((programs)::jsonb IS NOT NULL))
);



CREATE TABLE public.state_writes (
    id bigint NOT NULL,
    state text NOT NULL,
    target_kind text NOT NULL,
    target_name text NOT NULL,
    subject_kind text NOT NULL,
    subject_key text NOT NULL,
    seq double precision,
    at timestamp with time zone DEFAULT now() NOT NULL,
    door text NOT NULL,
    actor text,
    consumer text,
    meta jsonb,
    run_id text,
    turn_id text,
    inbound_id text,
    paths jsonb DEFAULT '[]'::jsonb NOT NULL,
    op_id text
);



CREATE SEQUENCE public.state_writes_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



ALTER SEQUENCE public.state_writes_id_seq OWNED BY public.state_writes.id;



CREATE TABLE public.stored_file_ownership (
    resource_id text NOT NULL COLLATE pg_catalog."C",
    ownership jsonb NOT NULL
);



CREATE TABLE public.tai_schema_history (
    component text NOT NULL,
    version integer NOT NULL,
    name text NOT NULL,
    checksum text NOT NULL,
    applied_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE TABLE public.tool_folders (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    name text NOT NULL,
    parent_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE TABLE public.tool_meta (
    tool_name text NOT NULL,
    display_name text,
    folder_id uuid,
    tags text[] DEFAULT '{}'::text[] NOT NULL,
    hidden boolean,
    badges text[] DEFAULT '{}'::text[] NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);



CREATE TABLE public.variables (
    name text NOT NULL COLLATE pg_catalog."C",
    secret boolean NOT NULL,
    value text,
    sealed_value bytea,
    ownership jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT variables_check CHECK ((secret = (value IS NULL))),
    CONSTRAINT variables_check1 CHECK ((secret OR (sealed_value IS NULL)))
);



CREATE TABLE public.versioned_document_versions (
    id bigint NOT NULL,
    document_id bigint NOT NULL,
    version integer NOT NULL,
    body json NOT NULL,
    tags text[] DEFAULT '{}'::text[] NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT versioned_document_versions_body_check CHECK (((body)::jsonb IS NOT NULL))
);



CREATE SEQUENCE public.versioned_document_versions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



ALTER SEQUENCE public.versioned_document_versions_id_seq OWNED BY public.versioned_document_versions.id;



CREATE TABLE public.versioned_documents (
    id bigint NOT NULL,
    kind text NOT NULL,
    name text NOT NULL,
    active_version integer NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    ownership jsonb
);



CREATE SEQUENCE public.versioned_documents_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;



ALTER SEQUENCE public.versioned_documents_id_seq OWNED BY public.versioned_documents.id;



ALTER TABLE ONLY public.access_control_policies ALTER COLUMN id SET DEFAULT nextval('public.access_control_policies_id_seq'::regclass);



ALTER TABLE ONLY public.access_control_routes ALTER COLUMN id SET DEFAULT nextval('public.access_control_routes_id_seq'::regclass);



ALTER TABLE ONLY public.accounts_invites ALTER COLUMN id SET DEFAULT nextval('public.accounts_invites_id_seq'::regclass);



ALTER TABLE ONLY public.accounts_sessions ALTER COLUMN id SET DEFAULT nextval('public.accounts_sessions_id_seq'::regclass);



ALTER TABLE ONLY public.accounts_users ALTER COLUMN id SET DEFAULT nextval('public.accounts_users_id_seq'::regclass);



ALTER TABLE ONLY public.session_commands ALTER COLUMN id SET DEFAULT nextval('public.session_commands_id_seq'::regclass);



ALTER TABLE ONLY public.state_outbox ALTER COLUMN id SET DEFAULT nextval('public.state_outbox_id_seq'::regclass);



ALTER TABLE ONLY public.state_writes ALTER COLUMN id SET DEFAULT nextval('public.state_writes_id_seq'::regclass);



ALTER TABLE ONLY public.versioned_document_versions ALTER COLUMN id SET DEFAULT nextval('public.versioned_document_versions_id_seq'::regclass);



ALTER TABLE ONLY public.versioned_documents ALTER COLUMN id SET DEFAULT nextval('public.versioned_documents_id_seq'::regclass);



ALTER TABLE ONLY public.access_control_policies
    ADD CONSTRAINT access_control_policies_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.access_control_policies
    ADD CONSTRAINT access_control_policies_user_id_unique UNIQUE (user_id);



ALTER TABLE ONLY public.access_control_principals
    ADD CONSTRAINT access_control_principals_pkey PRIMARY KEY (user_id);



ALTER TABLE ONLY public.access_control_routes
    ADD CONSTRAINT access_control_routes_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.access_control_routes
    ADD CONSTRAINT access_control_routes_url_unique UNIQUE (url);



ALTER TABLE ONLY public.accounts_invites
    ADD CONSTRAINT accounts_invites_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.accounts_invites
    ADD CONSTRAINT accounts_invites_token_hash_unique UNIQUE (token_hash);



ALTER TABLE ONLY public.accounts_invites
    ADD CONSTRAINT accounts_invites_user_id_unique UNIQUE (user_id);



ALTER TABLE ONLY public.accounts_sessions
    ADD CONSTRAINT accounts_sessions_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.accounts_sessions
    ADD CONSTRAINT accounts_sessions_token_hash_unique UNIQUE (token_hash);



ALTER TABLE ONLY public.accounts_users
    ADD CONSTRAINT accounts_users_email_unique UNIQUE (email);



ALTER TABLE ONLY public.accounts_users
    ADD CONSTRAINT accounts_users_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.accounts_users
    ADD CONSTRAINT accounts_users_user_id_unique UNIQUE (user_id);



ALTER TABLE ONLY public.connector_category
    ADD CONSTRAINT connector_category_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.connector_connections
    ADD CONSTRAINT connector_connections_pkey PRIMARY KEY (connection_id);



ALTER TABLE ONLY public.connector_oauth_clients
    ADD CONSTRAINT connector_oauth_clients_natural_key UNIQUE (connector_id, issuer, client_id);



ALTER TABLE ONLY public.connector_oauth_clients
    ADD CONSTRAINT connector_oauth_clients_pkey PRIMARY KEY (client_row_id);



ALTER TABLE ONLY public.custom_connectors
    ADD CONSTRAINT custom_connectors_name_unique UNIQUE (name);



ALTER TABLE ONLY public.custom_connectors
    ADD CONSTRAINT custom_connectors_pkey PRIMARY KEY (connector_id);



ALTER TABLE ONLY public.jq_library_files
    ADD CONSTRAINT jq_library_files_pkey PRIMARY KEY (key);



ALTER TABLE ONLY public.managed_entry_listings
    ADD CONSTRAINT managed_entry_listings_pkey PRIMARY KEY (title);



ALTER TABLE ONLY public.marketplace_installs
    ADD CONSTRAINT marketplace_installs_pkey PRIMARY KEY (ref);



ALTER TABLE ONLY public.media_conversions
    ADD CONSTRAINT media_conversions_tool_unique UNIQUE NULLS NOT DISTINCT (owner, from_format, to_format, tool);



ALTER TABLE ONLY public.mounted_server_settings
    ADD CONSTRAINT mounted_server_settings_server_unique UNIQUE NULLS NOT DISTINCT (connector_id, sub_service);



ALTER TABLE ONLY public.owner_transfers
    ADD CONSTRAINT owner_transfers_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.person_limits
    ADD CONSTRAINT person_limits_pkey PRIMARY KEY (person);



ALTER TABLE ONLY public.principal_ends
    ADD CONSTRAINT principal_ends_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.publication_apps
    ADD CONSTRAINT publication_apps_pkey PRIMARY KEY (document_id, lane);



ALTER TABLE ONLY public.publication_settings
    ADD CONSTRAINT publication_settings_domain_unique UNIQUE (domain);



ALTER TABLE ONLY public.publication_settings
    ADD CONSTRAINT publication_settings_pkey PRIMARY KEY (document_id);



ALTER TABLE ONLY public.run_calls
    ADD CONSTRAINT run_calls_pkey PRIMARY KEY (run_id, "position");



ALTER TABLE ONLY public.run_index
    ADD CONSTRAINT run_index_pkey PRIMARY KEY (run_id);



ALTER TABLE ONLY public.sandbox_profiles
    ADD CONSTRAINT sandbox_profiles_pkey PRIMARY KEY (name);



ALTER TABLE ONLY public.session_commands
    ADD CONSTRAINT session_commands_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.session_events
    ADD CONSTRAINT session_events_pkey PRIMARY KEY (session_id, seq);



ALTER TABLE ONLY public.session_inputs
    ADD CONSTRAINT session_inputs_pkey PRIMARY KEY (input_id);



ALTER TABLE ONLY public.session_map
    ADD CONSTRAINT session_map_pkey PRIMARY KEY (kind, name, key);



ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT sessions_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.state_applied_ops
    ADD CONSTRAINT state_applied_ops_pkey PRIMARY KEY (state, target_kind, target_name, subject_kind, subject_key, op_id);



ALTER TABLE ONLY public.state_attachments
    ADD CONSTRAINT state_attachments_pkey PRIMARY KEY (state, template);



ALTER TABLE ONLY public.state_declarations
    ADD CONSTRAINT state_declarations_pkey PRIMARY KEY (name);



ALTER TABLE ONLY public.state_migrations
    ADD CONSTRAINT state_migrations_pkey PRIMARY KEY (state, to_version);



ALTER TABLE ONLY public.state_outbox
    ADD CONSTRAINT state_outbox_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.state_records
    ADD CONSTRAINT state_records_pkey PRIMARY KEY (state, target_kind, target_name, subject_kind, subject_key);



ALTER TABLE ONLY public.state_subject_aliases
    ADD CONSTRAINT state_subject_aliases_pkey PRIMARY KEY (state, target_kind, target_name, alias_kind, alias_key);



ALTER TABLE ONLY public.state_templates
    ADD CONSTRAINT state_templates_id_key UNIQUE (id);



ALTER TABLE ONLY public.state_templates
    ADD CONSTRAINT state_templates_pkey PRIMARY KEY (name);



ALTER TABLE ONLY public.state_writes
    ADD CONSTRAINT state_writes_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.stored_file_ownership
    ADD CONSTRAINT stored_file_ownership_pkey PRIMARY KEY (resource_id);



ALTER TABLE ONLY public.tai_schema_history
    ADD CONSTRAINT tai_schema_history_pkey PRIMARY KEY (component, version);



ALTER TABLE ONLY public.tool_folders
    ADD CONSTRAINT tool_folders_parent_name_unique UNIQUE NULLS NOT DISTINCT (parent_id, name);



ALTER TABLE ONLY public.tool_folders
    ADD CONSTRAINT tool_folders_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.tool_meta
    ADD CONSTRAINT tool_meta_pkey PRIMARY KEY (tool_name);



ALTER TABLE ONLY public.variables
    ADD CONSTRAINT variables_pkey PRIMARY KEY (name);



ALTER TABLE ONLY public.versioned_document_versions
    ADD CONSTRAINT versioned_document_versions_doc_version_unique UNIQUE (document_id, version);



ALTER TABLE ONLY public.versioned_document_versions
    ADD CONSTRAINT versioned_document_versions_pkey PRIMARY KEY (id);



ALTER TABLE ONLY public.versioned_documents
    ADD CONSTRAINT versioned_documents_pkey PRIMARY KEY (id);



CREATE INDEX accounts_sessions_user_id_idx ON public.accounts_sessions USING btree (user_id);



CREATE UNIQUE INDEX connector_connections_account ON public.connector_connections USING btree (connector_id, account_identity) WHERE ((single IS NULL) AND (state <> 'revoked'::text) AND (account_identity IS NOT NULL));



CREATE INDEX connector_connections_by_connector ON public.connector_connections USING btree (connector_id, owner);



CREATE UNIQUE INDEX connector_connections_private_slot ON public.connector_connections USING btree (connector_id, owner) WHERE (single AND (visibility = 'private'::text));



CREATE UNIQUE INDEX connector_connections_shared_slot ON public.connector_connections USING btree (connector_id) WHERE (single AND (visibility = 'shared'::text));



CREATE UNIQUE INDEX connector_oauth_clients_one_manual ON public.connector_oauth_clients USING btree (connector_id) WHERE (source = 'manual'::text);



CREATE UNIQUE INDEX media_conversions_default ON public.media_conversions USING btree (owner, from_format, to_format) NULLS NOT DISTINCT WHERE is_default;



CREATE INDEX owner_transfers_untold_idx ON public.owner_transfers USING btree (transferred_at) WHERE (told_at IS NULL);



CREATE INDEX principal_ends_administrator_idx ON public.principal_ends USING btree (administrator) WHERE (administrator_told_at IS NULL);



CREATE INDEX principal_ends_owner_untold_idx ON public.principal_ends USING btree (principal) WHERE ((kind = 'disabled'::text) AND (owner_told_at IS NULL));



CREATE INDEX principal_ends_principal_idx ON public.principal_ends USING btree (principal) WHERE (done_at IS NULL);



CREATE INDEX run_index_interaction_idx ON public.run_index USING btree (interaction_id);



CREATE INDEX run_index_key_idx ON public.run_index USING btree (key);



CREATE INDEX run_index_preset_idx ON public.run_index USING btree (preset_name, preset_version);



CREATE INDEX run_index_principal_idx ON public.run_index USING btree (principal);



CREATE INDEX run_index_session_idx ON public.run_index USING btree (session_id);



CREATE INDEX run_index_started_at_idx ON public.run_index USING btree (started_at DESC, order_key DESC);



CREATE INDEX run_index_trace_idx ON public.run_index USING btree (trace_id);



CREATE INDEX session_commands_pending_idx ON public.session_commands USING btree (session_id, id) WHERE (done_at IS NULL);



CREATE INDEX session_events_event_idx ON public.session_events USING btree (session_id, event, seq);



CREATE INDEX session_events_turn_idx ON public.session_events USING btree (session_id, turn, event);



CREATE INDEX session_inputs_session_idx ON public.session_inputs USING btree (session_id);



CREATE INDEX session_map_session_idx ON public.session_map USING btree (session_id);



CREATE INDEX sessions_agent_idx ON public.sessions USING btree (agent) WHERE (state <> 'closed'::text);



CREATE INDEX sessions_owner_idx ON public.sessions USING btree (owner);



CREATE INDEX state_applied_ops_applied_at_idx ON public.state_applied_ops USING btree (applied_at);



CREATE INDEX state_attachments_template_id_idx ON public.state_attachments USING btree (template_id);



CREATE INDEX state_attachments_template_idx ON public.state_attachments USING btree (template);



CREATE INDEX state_outbox_record_keys_gin ON public.state_outbox USING gin (record_keys);



CREATE INDEX state_outbox_states_gin ON public.state_outbox USING gin (states);



CREATE INDEX state_outbox_status_idx ON public.state_outbox USING btree (status, id);



CREATE INDEX state_outbox_subject_keys_gin ON public.state_outbox USING gin (subject_keys);



CREATE INDEX state_outbox_targets_gin ON public.state_outbox USING gin (targets);



CREATE INDEX state_outbox_turn_idx ON public.state_outbox USING btree (turn_id) WHERE (turn_id IS NOT NULL);



CREATE INDEX state_records_data_gin ON public.state_records USING gin (((data)::jsonb) jsonb_path_ops);



CREATE INDEX state_records_subject_idx ON public.state_records USING btree (target_kind, target_name, subject_kind, subject_key);



CREATE INDEX state_subject_aliases_canonical_idx ON public.state_subject_aliases USING btree (state, target_kind, target_name, canonical_kind, canonical_key);



CREATE INDEX state_writes_subject_idx ON public.state_writes USING btree (state, target_kind, target_name, subject_kind, subject_key, id DESC);



CREATE UNIQUE INDEX versioned_documents_active_name_unique ON public.versioned_documents USING btree (kind, name) WHERE is_active;



CREATE TRIGGER trg_versioned_document_versions_role_audit_immutable BEFORE DELETE OR UPDATE ON public.versioned_document_versions FOR EACH ROW EXECUTE FUNCTION public.versioned_document_versions_role_audit_immutable();



CREATE TRIGGER trg_versioned_documents_role_audit_guard_update BEFORE UPDATE ON public.versioned_documents FOR EACH ROW EXECUTE FUNCTION public.versioned_documents_role_audit_guard_update();



CREATE TRIGGER trg_versioned_documents_role_audit_no_delete BEFORE DELETE ON public.versioned_documents FOR EACH ROW EXECUTE FUNCTION public.versioned_documents_role_audit_no_delete();



ALTER TABLE ONLY public.publication_apps
    ADD CONSTRAINT publication_apps_document_id_fkey FOREIGN KEY (document_id) REFERENCES public.versioned_documents(id) ON DELETE CASCADE;



ALTER TABLE ONLY public.publication_settings
    ADD CONSTRAINT publication_settings_document_id_fkey FOREIGN KEY (document_id) REFERENCES public.versioned_documents(id) ON DELETE CASCADE;



ALTER TABLE ONLY public.run_calls
    ADD CONSTRAINT run_calls_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.run_index(run_id) ON DELETE CASCADE;



ALTER TABLE ONLY public.session_commands
    ADD CONSTRAINT session_commands_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.sessions(id) ON DELETE CASCADE;



ALTER TABLE ONLY public.session_events
    ADD CONSTRAINT session_events_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.sessions(id) ON DELETE CASCADE;



ALTER TABLE ONLY public.session_inputs
    ADD CONSTRAINT session_inputs_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.sessions(id) ON DELETE CASCADE;



ALTER TABLE ONLY public.session_map
    ADD CONSTRAINT session_map_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.sessions(id) ON DELETE CASCADE;



ALTER TABLE ONLY public.tool_folders
    ADD CONSTRAINT tool_folders_parent_id_fkey FOREIGN KEY (parent_id) REFERENCES public.tool_folders(id);



ALTER TABLE ONLY public.tool_meta
    ADD CONSTRAINT tool_meta_folder_id_fkey FOREIGN KEY (folder_id) REFERENCES public.tool_folders(id);



ALTER TABLE ONLY public.versioned_document_versions
    ADD CONSTRAINT versioned_document_versions_document_id_fkey FOREIGN KEY (document_id) REFERENCES public.versioned_documents(id) ON DELETE CASCADE;
