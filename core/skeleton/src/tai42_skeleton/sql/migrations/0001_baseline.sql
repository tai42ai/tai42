-- ============================================================
-- skeleton component — baseline schema (migration 0001)
-- ============================================================
-- The full core-owned schema the skeleton features require: the connector
-- token store, OAuth client store and market catalog, the custom connectors, the generic
-- versioned-document store and its role_audit append-only triggers, the
-- access-control policy/route tables, the
-- marketplace install-attribution record, the per-person settings overrides, the
-- publications' settings and app sandboxes, the media conversions, the ownership acts'
-- transfers and ended principals, the tool-metadata overlay, and the platform-side runs
-- index. One transaction (the runner wraps each file); every object guards with
-- IF NOT EXISTS / ON CONFLICT so a replay is inert.
-- ============================================================

-- ------------------------------------------------------------
-- Connectors — per-connection token store (durable source of truth)
-- ------------------------------------------------------------
-- Durable home of the connections, one row each: its non-secret facts as columns
-- and its secrets sealed beside them in `encrypted_blob`, AES-GCM ciphertext the DB
-- never sees opened. The redis-pg ConnectorTokenStore caches a row in Redis and
-- falls back to this table on a cache miss.
--
-- `connection_id` is the single global identity (uuid4, globally unique) and
-- the whole primary key: the store is single-namespace, with no tenant
-- partition. `session_expires_at` ends a session nothing wrote or used: a row past
-- it is served by no read.
--
-- `encrypted_blob` is empty on a connection ended with its secrets dropped unread.
-- It is sealed for its row's connector, owner and visibility, so a row whose plain
-- columns name another is refused where it is opened.
--
-- `single` says whether the connection holds the slot its `visibility` names on a
-- connector of cardinality `one`; NULL on a `many` connector's, which holds none. Two
-- partial unique indexes arbitrate the slots: at most one `private` connection per
-- (connector, owner) and at most one `shared` connection per connector. A third
-- arbitrates a `many` connector's accounts: at most one connection not `revoked` per
-- (connector, account). Of two racing writes the second hits the index and is refused.
--
-- `cache_version` grows with every durable write, and is read off the clock so that it
-- also outranks what a cache kept from another database holds. A cache write applies
-- only when its version is newer, so a slow cache-miss populate holding an old snapshot
-- never overwrites a fresher entry (cache-coherence fence).
CREATE TABLE IF NOT EXISTS connector_connections (
    connection_id           UUID         NOT NULL,
    connector_id            TEXT         NOT NULL,
    connector_display_name  TEXT         NOT NULL,
    way                     TEXT         NOT NULL,
    kind                    TEXT         NOT NULL CHECK (kind IN ('oauth', 'form', 'external', 'none')),
    owner                   TEXT         NOT NULL,
    visibility              TEXT         NOT NULL CHECK (visibility IN ('private', 'shared')),
    shared_with             TEXT,
    runs_as                 TEXT,
    runs_as_fingerprint     TEXT,
    transferred_by          TEXT,
    transferred_at          TIMESTAMPTZ,
    account_identity        TEXT,
    details                 JSONB        NOT NULL,
    settings                JSONB        NOT NULL,
    enabled_sub_services    TEXT[]       NOT NULL,
    granted_scopes          TEXT[]       NOT NULL,
    scopes_wanted           TEXT[]       NOT NULL,
    access_token_expires_at TIMESTAMPTZ,
    "grant"                 JSONB,
    state                   TEXT         NOT NULL CHECK (state IN ('connected', 'expired', 'revoked', 'error')),
    state_text              TEXT,
    vendor_revocation       TEXT         CHECK (vendor_revocation IN ('revoked', 'skipped', 'failed')),
    single                  BOOLEAN,
    created_at              TIMESTAMPTZ  NOT NULL,
    credential_written_at   TIMESTAMPTZ  NOT NULL,
    encrypted_blob          BYTEA        NOT NULL,
    session_expires_at      TIMESTAMPTZ,
    cache_version           BIGINT       NOT NULL DEFAULT (extract(epoch FROM clock_timestamp()) * 1000000)::bigint,
    updated_at              TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (connection_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS connector_connections_private_slot
    ON connector_connections (connector_id, owner) WHERE single AND visibility = 'private';
CREATE UNIQUE INDEX IF NOT EXISTS connector_connections_shared_slot
    ON connector_connections (connector_id) WHERE single AND visibility = 'shared';
CREATE UNIQUE INDEX IF NOT EXISTS connector_connections_account
    ON connector_connections (connector_id, account_identity)
    WHERE single IS NULL AND state <> 'revoked' AND account_identity IS NOT NULL;
CREATE INDEX IF NOT EXISTS connector_connections_by_connector
    ON connector_connections (connector_id, owner);
-- The `connection_id` primary key is the point-read path (`WHERE connection_id = %s`);
-- the connector index serves the choice of a principal's connection at use (own
-- private and shared, one read); the listing read enumerates the table.

-- ------------------------------------------------------------
-- Mounted servers' settings — the tools offered of a connector's mounted server, the
-- extensions attached to them, by the server's own tool names, and the server's own
-- timeouts and schema depth, as a manifest entry carries them. One row per server; no row
-- is a server with nothing picked, nothing attached and no value of its own, and a NULL
-- timeout or depth is the installation's.
-- `sub_service` is NULL for the one server of a connector that has no sub-service;
-- `NULLS NOT DISTINCT` keeps that row single too.
CREATE TABLE IF NOT EXISTS mounted_server_settings (
    connector_id          TEXT   NOT NULL,
    sub_service           TEXT,
    include               TEXT[] NOT NULL,
    exclude               TEXT[] NOT NULL,
    extensions            JSONB  NOT NULL,
    call_timeout_seconds  DOUBLE PRECISION,
    probe_timeout_seconds DOUBLE PRECISION,
    schema_max_depth      INTEGER,
    CONSTRAINT mounted_server_settings_server_unique UNIQUE NULLS NOT DISTINCT (connector_id, sub_service)
);

-- ------------------------------------------------------------
-- Connectors — OAuth client store (sealed client credentials)
-- ------------------------------------------------------------
-- The OAuth clients the engine holds for a connector's sign-in: a MANUAL client,
-- the connector's vendor app an administrator registered at the vendor, and DYNAMIC
-- clients the engine registered with an authorization server (RFC 7591). Read once per flow
-- start and once per refresh, never on the token hot path, so it has no cache.
--
-- `encrypted_blob` is AES-GCM ciphertext of a JSON object holding the client
-- secret and the token-endpoint authentication method, sealed with
-- `oauth-client:<client_row_id>` as associated data, so a blob cannot be moved
-- to another row or into `connector_connections`.
--
-- The lookup columns are plaintext because the store selects by them:
-- `connector_id` and `issuer` (a client is bound to the authorization server that
-- issued it and is never used with another), `client_id` (public by protocol:
-- it travels in every authorization URL), `source`, `redirect_uri` (the ONE
-- redirect URI a dynamic client was registered with; NULL for a manual client),
-- `secret_expires_at` (NULL = never) and `dead` (the authorization server refused
-- the client). Dynamic rows are insert-only: a flow whose redirect URI no row was
-- registered for registers another client, so grants issued under an earlier
-- registration keep refreshing.
CREATE TABLE IF NOT EXISTS connector_oauth_clients (
    client_row_id      UUID         NOT NULL,
    connector_id       TEXT         NOT NULL,
    issuer             TEXT         NOT NULL,
    client_id          TEXT         NOT NULL,
    source             TEXT         NOT NULL CHECK (source IN ('manual', 'dynamic')),
    redirect_uri       TEXT,
    secret_expires_at  TIMESTAMPTZ,
    dead               BOOLEAN      NOT NULL DEFAULT false,
    encrypted_blob     BYTEA        NOT NULL,
    created_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (client_row_id),
    CONSTRAINT connector_oauth_clients_natural_key UNIQUE (connector_id, issuer, client_id)
);
-- One manual client (the vendor app) per connector. The natural-key constraint also indexes
-- `connector_id` as its leading column: every connector-scoped read uses it.
CREATE UNIQUE INDEX IF NOT EXISTS connector_oauth_clients_one_manual
    ON connector_oauth_clients (connector_id) WHERE source = 'manual';

-- ------------------------------------------------------------
-- Connector categories — grouping for the Connectors UI tabs. GLOBAL. One row
-- per category; `sort_order` drives the display order inside each tab
-- (`other` carries a large sentinel so it always sorts last). Seeded below and
-- otherwise static (backup/restore round-trips the rows; there is no runtime
-- writer). Served alongside the provider catalog so clients can group/order/
-- label providers by category (connectors.store.catalog_store.fetch_categories).
CREATE TABLE IF NOT EXISTS connector_category (
    id            TEXT         NOT NULL,
    display_name  TEXT         NOT NULL,
    sort_order    INTEGER      NOT NULL,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (id)
);

INSERT INTO connector_category (id, display_name, sort_order) VALUES
    ('communication', 'Communication', 1),
    ('productivity',  'Productivity',  2),
    ('dev-tools',     'Dev Tools',     3),
    ('data',          'Data',          4),
    ('ai-ml',         'AI & ML',       5),
    ('other',         'Other',         1000)
ON CONFLICT (id) DO NOTHING;

-- ------------------------------------------------------------
-- Connectors' listed tools — GLOBAL, the deployment's, no owner and no
-- credential. One row per server of a connector, by the server's title: its
-- `tools/list` answer, written by a connection's act that lists the server (or by
-- a credential-less listing that answered), replaced by the next such listing,
-- deleted with its connector. Every worker binds the server's tools from it with
-- no request to the server
-- (connectors.store.listing_store). `tools` is JSON: it reads back with its members in the
-- order the server listed them. Its check refuses a NUL character or a lone surrogate.
CREATE TABLE IF NOT EXISTS managed_entry_listings (
    title         TEXT         NOT NULL,
    connector_id  TEXT         NOT NULL,
    tools         JSON         NOT NULL CHECK ((tools::jsonb) IS NOT NULL),
    listed_at     TIMESTAMPTZ  NOT NULL,
    PRIMARY KEY (title)
);

-- ------------------------------------------------------------
-- Custom connectors — the connectors the deployment's people make and own, one row
-- per record. It holds no secret. `connector_id` is written at the create and never
-- changes; `name`, the prefix its tools are served under, is one record's alone: of
-- two racing writes of a name the second is refused. `ownership` is the record's
-- ownership fields as opaque JSONB. `definition` is JSON: its values by name read
-- back in the order its maker wrote them. Its check refuses a NUL character or a
-- lone surrogate.
CREATE TABLE IF NOT EXISTS custom_connectors (
    connector_id     TEXT COLLATE "C" NOT NULL,
    name             TEXT             NOT NULL,
    display_name     TEXT             NOT NULL,
    description      TEXT             NOT NULL,
    category         TEXT             NOT NULL,
    type             TEXT             NOT NULL,
    definition       JSON             NOT NULL CHECK ((definition::jsonb) IS NOT NULL),
    credential       JSONB            NOT NULL,
    prepared         JSONB            NOT NULL,
    sandbox_profile  TEXT,
    session_ttl_seconds BIGINT,
    ownership        JSONB            NOT NULL,
    created_at       TIMESTAMPTZ      NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ      NOT NULL DEFAULT now(),
    PRIMARY KEY (connector_id),
    CONSTRAINT custom_connectors_name_unique UNIQUE (name)
);

-- ============================================================
-- Versioned-document store — the generic versioning primitive
-- ============================================================
-- A `kind`-discriminated, body-opaque persistence primitive: append-only
-- version rows over an opaque JSON body, an active-version pointer, and
-- rollback. The store knows NOTHING about what any `kind` holds — presets
-- (`kind='preset'`), AC policies (`kind='ac_policy'`), authored agents, and any
-- future kind are typed VIEWS layered on top. Identity is `(kind, name)`
-- throughout; every write is one transaction. Single-tenant: no tenant column
-- (each user runs their own full stack).

-- ------------------------------------------------------------
-- versioned_documents — one live record per `(kind, name)`, holding the active
-- pointer. `active_version` names the version currently served; rollback
-- re-points it WITHOUT copying data. `is_active` is the soft-delete flag: a
-- soft-deleted document keeps its version history (audit) but drops out of the
-- active listing. The partial-unique index enforces one ACTIVE row per
-- `(kind, name)` while allowing soft-deleted ghosts to coexist (so a name can be
-- created again after a soft delete, and repeated soft deletes each leave their
-- own ghost) — a plain full unique would wrongly reject the recreate.
-- `ownership` is the ownership fields of a document of an owned kind (one record
-- shared by every version), opaque like `body`; NULL for a kind whose
-- documents have no owner.
CREATE TABLE IF NOT EXISTS versioned_documents (
    id             BIGSERIAL    NOT NULL,
    kind           TEXT         NOT NULL,
    name           TEXT         NOT NULL,
    active_version INTEGER      NOT NULL,
    is_active      BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    ownership      JSONB,
    PRIMARY KEY (id)
);
CREATE UNIQUE INDEX IF NOT EXISTS versioned_documents_active_name_unique
    ON versioned_documents (kind, name) WHERE is_active;

-- ------------------------------------------------------------
-- versioned_document_versions — immutable, append-only version rows. A version
-- is written once and never changes (`version`, `body`, `tags`, `created_at`).
-- `body` is the opaque JSON the store never inspects: it reads back as it was
-- written, the order of an object's members included. Its check refuses a NUL
-- character or a lone surrogate. `tags` is the generic
-- per-version grouping label (kind-agnostic, no product meaning). The FK
-- `ON DELETE CASCADE` removes a document's whole version set with it on a hard
-- delete of the active row. `UNIQUE (document_id, version)` keeps the append
-- monotonic; its btree index also backs the `MAX(version)` read that computes
-- the next version number (a btree scans either direction, so `version DESC`
-- needs no separate index).
CREATE TABLE IF NOT EXISTS versioned_document_versions (
    id          BIGSERIAL    NOT NULL,
    document_id BIGINT       NOT NULL REFERENCES versioned_documents (id) ON DELETE CASCADE,
    version     INTEGER      NOT NULL,
    body        JSON         NOT NULL CHECK ((body::jsonb) IS NOT NULL),
    tags        TEXT[]       NOT NULL DEFAULT '{}',
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (id),
    CONSTRAINT versioned_document_versions_doc_version_unique UNIQUE (document_id, version)
);

-- ------------------------------------------------------------
-- role_audit append-only enforcement — DB-level immutability for the
-- security audit trail.
-- ------------------------------------------------------------
-- The role-edit audit trail rides the generic store under `kind='role_audit'`
-- (the RoleAuditView). For every other kind the store's full surface (edit,
-- soft-delete, hard-delete + FK cascade, rename, rollback) is legitimate, but an
-- audit trail must never be rewritten. These triggers make `kind='role_audit'`
-- documents append-only IN THE DATABASE, so no code path or bug can silently alter
-- the security record — a comment is not enforcement. A legitimate audit write is
-- only ever an INSERT of a new version row plus the `active_version` pointer bump,
-- and both stay allowed. (This guards against application code, not a hostile
-- superuser/DBA, who can disable triggers — that is WORM territory, out of scope.)
--
-- The functions RAISE loudly (matching the store's fail-loud posture); psycopg
-- surfaces the raise as an error that propagates rather than being swallowed. The
-- DDL is idempotent: CREATE OR REPLACE FUNCTION plus DROP TRIGGER IF EXISTS before
-- each CREATE TRIGGER.

-- Version rows are written once and never change: block UPDATE or DELETE of any
-- version row whose parent document is a role_audit. (The FK ON DELETE CASCADE can
-- only reach these rows via a delete of the parent document, which the next trigger
-- already forbids for role_audit, so a cascade never strips a role_audit history.)
CREATE OR REPLACE FUNCTION versioned_document_versions_role_audit_immutable()
    RETURNS TRIGGER AS $$
BEGIN
    IF (SELECT kind FROM versioned_documents WHERE id = OLD.document_id) = 'role_audit' THEN
        RAISE EXCEPTION
            'role_audit version rows are immutable and append-only: % on document_id=% version=% is forbidden',
            TG_OP, OLD.document_id, OLD.version;
    END IF;
    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_versioned_document_versions_role_audit_immutable ON versioned_document_versions;
CREATE TRIGGER trg_versioned_document_versions_role_audit_immutable
    BEFORE UPDATE OR DELETE ON versioned_document_versions
    FOR EACH ROW EXECUTE FUNCTION versioned_document_versions_role_audit_immutable();

-- A role_audit document can never be deleted: a hard delete would drop the whole
-- audit history via the FK cascade. Blocking DELETE here also stops the cascade
-- from ever reaching the version rows above.
CREATE OR REPLACE FUNCTION versioned_documents_role_audit_no_delete()
    RETURNS TRIGGER AS $$
BEGIN
    IF OLD.kind = 'role_audit' THEN
        RAISE EXCEPTION
            'role_audit documents cannot be deleted: the security audit trail is append-only (id=%, name=%)',
            OLD.id, OLD.name;
    END IF;
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_versioned_documents_role_audit_no_delete ON versioned_documents;
CREATE TRIGGER trg_versioned_documents_role_audit_no_delete
    BEFORE DELETE ON versioned_documents
    FOR EACH ROW EXECUTE FUNCTION versioned_documents_role_audit_no_delete();

-- On a role_audit document, ONLY `active_version` may change — the legitimate
-- pointer bump an append (or a rollback) performs. Any other column change is
-- forbidden: this blocks the soft-delete `is_active` flip and the rename, which
-- would each corrupt or hide the audit trail.
CREATE OR REPLACE FUNCTION versioned_documents_role_audit_guard_update()
    RETURNS TRIGGER AS $$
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
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_versioned_documents_role_audit_guard_update ON versioned_documents;
CREATE TRIGGER trg_versioned_documents_role_audit_guard_update
    BEFORE UPDATE ON versioned_documents
    FOR EACH ROW EXECUTE FUNCTION versioned_documents_role_audit_guard_update();

-- ============================================================
-- Sessions — one personal live run of an agent
-- ============================================================
-- `sessions` is the record; `session_inputs`, `session_events` and
-- `session_commands` hang off it and go with it (`ON DELETE CASCADE`): the
-- retention's removal is the delete of the record. Every write the session's
-- holder makes is fenced by its lease (`holder`, `lease_until`), renewed by the
-- write's first statement. `event_seq` is the last `seq` the session's log
-- assigned: an event's insert takes the next under the record's row lock, so
-- the log is totally ordered per session. `tool_reach` is the session's last
-- computed tool reach, NULL before the open computes it.
CREATE TABLE IF NOT EXISTS sessions (
    id                    TEXT         NOT NULL,
    owner                 TEXT         NOT NULL,
    key                   TEXT,
    origin                JSONB,
    forked_from           JSONB,
    agent                 TEXT         NOT NULL,
    agent_version         INTEGER      NOT NULL CHECK (agent_version > 0),
    built_version         INTEGER,
    started_builds        INTEGER[]    NOT NULL DEFAULT '{}',
    kind                  TEXT         NOT NULL,
    state                 TEXT         NOT NULL,
    keep_running          BOOLEAN      NOT NULL,
    sandbox_profile       TEXT         NOT NULL,
    network               TEXT         NOT NULL CHECK (network IN ('none', 'internal', 'egress')),
    cpu                   DOUBLE PRECISION,
    memory_mb             BIGINT,
    disk_class            TEXT,
    idle_seconds          BIGINT       NOT NULL CHECK (idle_seconds > 0),
    sandbox_session_id    TEXT,
    opened_at             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    last_turn_at          TIMESTAMPTZ,
    last_work_at          TIMESTAMPTZ,
    last_files_at         TIMESTAMPTZ,
    closed_at             TIMESTAMPTZ,
    expires_at            TIMESTAMPTZ  NOT NULL,
    expiry_cause          TEXT         NOT NULL CHECK (expiry_cause IN ('lifetime', 'kind_state', 'account_ended')),
    kind_state_until      TIMESTAMPTZ,
    removal_at            TIMESTAMPTZ,
    open_work             JSONB        NOT NULL DEFAULT '{}'::jsonb,
    holder                TEXT,
    lease_until           TIMESTAMPTZ,
    event_seq             BIGINT       NOT NULL DEFAULT 0,
    tool_reach            JSONB,
    PRIMARY KEY (id),
    CONSTRAINT sessions_state_check CHECK (
        state IN ('opening', 'idle', 'running', 'waiting', 'failed', 'expired', 'closing', 'closed')
    )
);
CREATE INDEX IF NOT EXISTS sessions_owner_idx ON sessions (owner);
CREATE INDEX IF NOT EXISTS sessions_agent_idx ON sessions (agent) WHERE state <> 'closed';

-- The session map of the records whose agent target opens a session per key: one
-- row per (kind, name, key) — the record's kind and name and the fire's key —,
-- naming the session the key's fires go to. Removed with the session it names.
CREATE TABLE IF NOT EXISTS session_map (
    kind        TEXT  NOT NULL,
    name        TEXT  NOT NULL,
    key         TEXT  NOT NULL,
    session_id  TEXT  NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    PRIMARY KEY (kind, name, key)
);
CREATE INDEX IF NOT EXISTS session_map_session_idx ON session_map (session_id);

-- One row per input, written by the input seam at enqueue; `turn` is the number
-- of the turn it started, NULL until that turn starts. `shaped` is the input
-- `{text, attachments, unseen}` its turn is handed where its door shaped it, and
-- `binding` the `{state_binding, state_context}` that turn runs under; both NULL
-- for an input no door shaped.
CREATE TABLE IF NOT EXISTS session_inputs (
    input_id     TEXT         NOT NULL,
    session_id   TEXT         NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    received_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    text         TEXT,
    attachments  JSONB        NOT NULL DEFAULT '[]'::jsonb,
    door         TEXT         NOT NULL,
    key          TEXT,
    reply_to     JSONB,
    turn         INTEGER,
    shaped       JSONB,
    binding      JSONB,
    PRIMARY KEY (input_id)
);
CREATE INDEX IF NOT EXISTS session_inputs_session_idx ON session_inputs (session_id);

-- The log of record: every event but the live-only `message.delta` and `reasoning.delta`, `seq` per session.
-- `work_id` is the open work an event belongs to, null on a turn's own events and the session's.
CREATE TABLE IF NOT EXISTS session_events (
    session_id  TEXT         NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    seq         BIGINT       NOT NULL,
    turn        INTEGER      NOT NULL,
    work_id     TEXT,
    at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    event       TEXT         NOT NULL,
    data        JSONB        NOT NULL,
    frame_id    TEXT,
    PRIMARY KEY (session_id, seq)
);

-- A session's events of one name, newest by `seq`: the log's reads that ask for one event.
CREATE INDEX IF NOT EXISTS session_events_event_idx ON session_events (session_id, event, seq);

-- A session's events of one turn by name: the reads of a turn's pending asks and their ends.
CREATE INDEX IF NOT EXISTS session_events_turn_idx ON session_events (session_id, turn, event);

-- The commands of record, in the order they were written (`id`); a command is
-- never removed but with its session.
CREATE TABLE IF NOT EXISTS session_commands (
    id          BIGSERIAL    NOT NULL,
    session_id  TEXT         NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    kind        TEXT         NOT NULL,
    payload     JSONB        NOT NULL DEFAULT '{}'::jsonb,
    written_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    taken_at    TIMESTAMPTZ,
    taken_by    TEXT,
    done_at     TIMESTAMPTZ,
    PRIMARY KEY (id),
    CONSTRAINT session_commands_kind_check CHECK (
        kind IN ('open', 'input', 'answer', 'stop', 'close', 'agent_version', 'fork', 'rewind', 'engine_turn',
                 'fail', 'wake', 'sleep', 'expire', 'remove', 'withdraw')
    )
);
CREATE INDEX IF NOT EXISTS session_commands_pending_idx
    ON session_commands (session_id, id) WHERE done_at IS NULL;

-- ============================================================
-- Access-control policy store — the enforced authz rules
-- ============================================================
-- The authorization POLICY RULES the auth gate enforces: per-user policy bodies
-- and the route/scope + dynamic-pattern mappings. Postgres is the SOLE store for
-- these rules. Two live counter surfaces stay in Redis and are NOT tables here:
-- the plain-Redis `ac:policy_version` cache-buster and the plain-Redis `ac:context:*`
-- per-user live-counter hashes; and the api-key IDENTITY record (key hash ->
-- `{user_id, owner_user_id, description}`) is owned by the identity provider's own storage.
-- Single-tenant: no tenant column (each user runs their own full stack).

-- ------------------------------------------------------------
-- access_control_policies — one row per provisioned `user_id`, holding the policy
-- body the gate enforces: the granted `scopes`, the opaque `policy_data`, and the
-- optional jq authorization `condition` — a single templated-text document
-- (`{content|id, kwargs}`, exactly one of inline `content` or a stored `id`) or
-- NULL when no condition is configured. Identities are COLUMN VALUES (`user_id`),
-- so an OIDC subject containing `:`/`@`/unicode is a plain parameterized value with
-- no key-encoding hazard. There is deliberately NO `description` column and NO
-- api-key-hash column: both belong to the identity record, whose single home is the
-- provider's storage — duplicating them here would create a second, stale-able copy.
CREATE TABLE IF NOT EXISTS access_control_policies (
    id               BIGSERIAL    NOT NULL,
    user_id          TEXT         NOT NULL,
    scopes           TEXT[]       NOT NULL DEFAULT '{}',
    policy_data      JSONB        NOT NULL DEFAULT '{}',
    condition        JSONB,
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (id),
    CONSTRAINT access_control_policies_user_id_unique UNIQUE (user_id)
);
-- `user_id` is the sole point-read path (`WHERE user_id = %s`) and the mint
-- duplicate-user guard; the `UNIQUE (user_id)` constraint indexes it and rejects
-- a racing second mint of the same user as the authority. The scope-cascade read
-- (`WHERE %s = ANY(scopes)`) scans the table — the policy set is operator-sized,
-- not a per-request hot path (enforcement serves from the in-process version-keyed
-- cache and reads a single row by `user_id` only on a miss).

-- ------------------------------------------------------------
-- principal_kind — the one domain of a principal's kind, every column holding one
-- typed by it: `human` (authenticates through an accounts provider), `service`
-- (holds keys only, never logs in) or `deployment` (the deployment's own, which
-- the stdio transport serves as). CREATE DOMAIN has no IF NOT EXISTS; the guard
-- keeps a replay inert.
DO $$
BEGIN
    IF to_regtype('principal_kind') IS NULL THEN
        CREATE DOMAIN principal_kind AS TEXT CHECK (VALUE IN ('human', 'service', 'deployment'));
    END IF;
END
$$;

-- ------------------------------------------------------------
-- access_control_principals — one row per PRINCIPAL: the unit of identity and
-- authority every credential belongs to. `kind` is one of `principal_kind`.
-- `created_by` is the principal id that created this one: NULL for the owner the
-- setup door creates, `system:boot` for the deployment's own. `disabled` is the
-- AUTHORITATIVE off-switch; its enforcement projection is
-- `access_control_policies.policy_data->'disabled'` on the principal's own policy
-- row, written in the same transaction by the single disabled writer. A principals
-- row exists for the owner, for the deployment's own, for every human, and for
-- every service principal; an api key's own policy row is a CREDENTIAL of the
-- principal named by its owner claim and never gets a principals row.
CREATE TABLE IF NOT EXISTS access_control_principals (
    user_id      TEXT         NOT NULL,
    kind         principal_kind NOT NULL,
    display_name TEXT         NOT NULL,
    created_by   TEXT,
    disabled     BOOLEAN      NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id)
);

-- ------------------------------------------------------------
-- access_control_routes — one row per mapped `url`, giving the `scope_id` a
-- request path resolves to. The public marker (`settings.public_resource_id`) is
-- an ORDINARY `scope_id` value, not a glob key: a public route stores that marker
-- verbatim and is excluded from scope enumeration by a plain `scope_id <> marker`
-- filter, while `remove_scope(<marker>)` is rejected in the store. `pattern` is the
-- optional dynamic-route regex the verifier full-matches a request path against;
-- when set, the row's `url` is the template the matched path resolves through
-- (NULL for a plain exact route).
CREATE TABLE IF NOT EXISTS access_control_routes (
    id         BIGSERIAL    NOT NULL,
    url        TEXT         NOT NULL,
    scope_id   TEXT         NOT NULL,
    pattern    TEXT,
    created_at TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (id),
    CONSTRAINT access_control_routes_url_unique UNIQUE (url)
);
-- `url` is the exact-route point-read path (`WHERE url = %s`) and the upsert
-- conflict target; the `UNIQUE (url)` constraint indexes it. Scope membership is
-- DERIVED (`WHERE scope_id = %s`) with no reverse-index bookkeeping — a scope
-- "exists" only while at least one non-public route maps to it.

-- ============================================================
-- Marketplace attribution — the installed-plugin record
-- ============================================================
-- One row per marketplace-installed plugin: which listing (`ref` =
-- "namespace/name"), which exact version, from which artifact channel, and the
-- full PluginSpec that version shipped (`spec`, JSONB) — stored locally so
-- `installed`/`update`/`advisories` answer from local truth and so UNINSTALL
-- can unpatch the manifest without asking the registry (the spec that was
-- installed, not whatever the registry currently serves). Written only by the
-- skeleton's own installer; deleted on uninstall; version+spec replaced on
-- update. Single-tenant: no tenant column (each user runs their own stack).
CREATE TABLE IF NOT EXISTS marketplace_installs (
    ref            TEXT         NOT NULL,
    version        TEXT         NOT NULL,
    -- The artifact channel the version was pinned from. `spec` is a descriptor-only
    -- plugin (a PluginSpec whose every item is a data item and which names no
    -- `package`): it resolves from a `spec` pointer and installs nothing but its
    -- manifest entry, carrying its provenance in the same repository_url/tag/
    -- artifact_ref/sha256 columns a github pin uses.
    source         TEXT         NOT NULL CHECK (source IN ('pypi', 'github', 'spec')),
    -- The git repository URL and tag the github pin came from (both NULL for a
    -- pypi source), kept for display/provenance. The install itself does NOT
    -- clone this tag: it downloads `artifact_ref` and verifies `sha256` (below).
    -- These values came from resolve (NOT from `spec`), so they are stored here,
    -- never re-derived.
    repository_url TEXT,
    tag            TEXT,
    -- The github artifact tarball URL the verified install fetched, and the
    -- sha256 the registry captured for it at ingest (both NULL for a pypi
    -- source, whose immutable `package==version` needs no fetch). A plugin
    -- environment rebuild fetches a github pin by re-fetching `artifact_ref` and
    -- re-checking `sha256`, so a re-pointed release tag can never smuggle
    -- unverified code into a rebuilt environment.
    artifact_ref   TEXT,
    sha256         TEXT,
    spec           JSONB        NOT NULL,
    -- The tai42-contract and tai42-skeleton versions RUNNING when this row was
    -- written (install or update). Diagnostics only — the live compat verdict
    -- reads the installed dist's own metadata, so these stamps going stale after
    -- a core upgrade is expected and is exactly what they exist to show.
    contract_version TEXT,
    skeleton_version TEXT,
    -- The chosen mount base per route-carrying item ({item_name: base}), resolved
    -- at install time and read by the boot mount-map to reproduce operator route
    -- remaps across restart. The default empty object means every item mounts at
    -- its declared base.
    route_mounts   JSONB        NOT NULL DEFAULT '{}'::jsonb,
    installed_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (ref)
);
-- `ref` is the sole point-read path (`WHERE ref = %s`); the installed listing
-- enumerates the table. Operator-sized (tens of rows), no further indexes.

-- ============================================================
-- Stored file ownership — one ownership record per stored file
-- ============================================================
-- A stored file is an object the storage routes uploaded to the content store
-- (the storage provider, outside this database), keyed by its `resource_id`;
-- `ownership` is its ownership fields as opaque JSONB. An object with no row is
-- no stored file.
CREATE TABLE IF NOT EXISTS stored_file_ownership (
    resource_id TEXT COLLATE "C" NOT NULL,
    ownership   JSONB NOT NULL,
    PRIMARY KEY (resource_id)
);

-- ============================================================
-- jq library files — one uploaded file of the jq library per row
-- ============================================================
-- `key` is the file's path as its maker typed it, `source` its text as typed and
-- `ownership` its ownership fields as opaque JSONB. The copy the library builds from
-- is an object of the content store (the storage provider, outside this database).
CREATE TABLE IF NOT EXISTS jq_library_files (
    key       TEXT COLLATE "C" PRIMARY KEY,
    ownership JSONB NOT NULL,
    source    TEXT  NOT NULL
);

-- ============================================================
-- Sandbox profiles and variables — two owned kinds, one row per record
-- ============================================================
-- Each is keyed by the name its maker gave it, and `ownership` is its ownership
-- fields as opaque JSONB. A sandbox profile's NULL limit is the reach's or the
-- provider's own default. `default`, the deployment's and shared with everyone, is
-- the profile a record that names none runs under.
CREATE TABLE IF NOT EXISTS sandbox_profiles (
    name          TEXT COLLATE "C" NOT NULL,
    description   TEXT             NOT NULL DEFAULT '',
    network       TEXT,
    cpu           DOUBLE PRECISION CHECK (cpu > 0),
    memory_mb     BIGINT           CHECK (memory_mb > 0),
    disk_class    TEXT             CHECK (disk_class <> ''),
    idle_seconds  BIGINT           NOT NULL CHECK (idle_seconds > 0),
    ownership     JSONB            NOT NULL,
    created_at    TIMESTAMPTZ      NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ      NOT NULL DEFAULT now(),
    PRIMARY KEY (name)
);

INSERT INTO sandbox_profiles (name, idle_seconds, ownership) VALUES
    ('default', 1800, '{"owner": "deployment", "visibility": "shared", "shared_with": "*", "enabled": true}')
ON CONFLICT (name) DO NOTHING;

-- A plain variable's text is `value`. A secret's is `sealed_value` alone, AES-GCM
-- ciphertext with the variable's name as associated data; NULL is a secret whose
-- value was emptied when the variable changed owner.
CREATE TABLE IF NOT EXISTS variables (
    name          TEXT COLLATE "C" NOT NULL,
    secret        BOOLEAN          NOT NULL,
    value         TEXT,
    sealed_value  BYTEA,
    ownership     JSONB            NOT NULL,
    created_at    TIMESTAMPTZ      NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ      NOT NULL DEFAULT now(),
    PRIMARY KEY (name),
    CHECK (secret = (value IS NULL)),
    CHECK (secret OR sealed_value IS NULL)
);

-- ============================================================
-- Person limits — one per-person settings override per person
-- ============================================================
-- `person` is the person's key: the member id an accounts provider gives, or the
-- principal id of a human principal no provider claims. A column holding NULL
-- falls to the deployment default; a row with every column NULL overrides nothing.
CREATE TABLE IF NOT EXISTS person_limits (
    person                         TEXT    NOT NULL,
    max_open_sessions              BIGINT  CHECK (max_open_sessions > 0),
    max_agents                     BIGINT  CHECK (max_agents > 0),
    max_lifetime_seconds           BIGINT  CHECK (max_lifetime_seconds > 0),
    network_reach                  TEXT    CHECK (network_reach IN ('open', 'tools-only')),
    environment_reach              TEXT    CHECK (environment_reach IN ('base', 'custom')),
    share_with_everyone            BOOLEAN,
    max_publications               BIGINT  CHECK (max_publications > 0),
    max_apps                       BIGINT  CHECK (max_apps > 0),
    max_publication_version_bytes  BIGINT  CHECK (max_publication_version_bytes > 0),
    publish_not_live               BOOLEAN,
    PRIMARY KEY (person)
);

-- ============================================================
-- Publications — the settings and the sandboxes of a publication
-- ============================================================
-- A publication is a versioned document; each row here goes with it.
-- `publication_settings` is an override row: a publication with no row has every
-- column's default. `domain` is stored lower-cased. `test_token` is the token of an
-- app's test version, NULL where the app has none.
CREATE TABLE IF NOT EXISTS publication_settings (
    document_id      BIGINT  NOT NULL REFERENCES versioned_documents (id) ON DELETE CASCADE,
    tools            TEXT[]  NOT NULL DEFAULT '{}',
    sandbox_profile  TEXT,
    target           TEXT,
    domain           TEXT,
    test_token       TEXT,
    PRIMARY KEY (document_id),
    CONSTRAINT publication_settings_domain_unique UNIQUE (domain)
);

-- One row per sandbox of an app. `session` is the sandbox session's id, NULL before
-- the first create. `held_version` is the version whose files stand whole in it,
-- NULL where none does, `held_profile` the profile it was last brought up with, NULL
-- the deployment's `default`.
-- `starting_since` is the hold of the worker bringing the lane up, NULL while none
-- does. The last four columns are the last start's; its `start_outcome` is `ok`,
-- `start_failed` where the app did not answer or `sandbox_failed` where its sandbox
-- could not be brought up, NULL before the first.
CREATE TABLE IF NOT EXISTS publication_apps (
    document_id     BIGINT       NOT NULL REFERENCES versioned_documents (id) ON DELETE CASCADE,
    lane            TEXT         NOT NULL CHECK (lane IN ('live', 'test')),
    session         TEXT,
    held_version    INTEGER,
    held_profile    TEXT,
    starting_since  TIMESTAMPTZ,
    started_at      TIMESTAMPTZ,
    start_outcome   TEXT         CHECK (start_outcome IN ('ok', 'start_failed', 'sandbox_failed')),
    start_error     TEXT,
    start_output    TEXT,
    PRIMARY KEY (document_id, lane)
);

-- ============================================================
-- Media conversions — which tool turns one file format into another
-- ============================================================
-- One row per tool of a pair of formats in a list: `owner` is the principal whose own
-- list the row is in, NULL the list for everyone, and `NULLS NOT DISTINCT` makes the
-- rows without an owner one list. `declared_by` is a principal's id or `platform`.
-- `declared_at` is the statement's own time, not its transaction's start, so the rows
-- of writers that waited for one another stand in the order they were written.
CREATE TABLE IF NOT EXISTS media_conversions (
    owner          TEXT,
    from_format    TEXT        NOT NULL,
    to_format      TEXT        NOT NULL,
    tool           TEXT        NOT NULL,
    file_argument  TEXT        NOT NULL,
    is_default     BOOLEAN     NOT NULL,
    declared_by    TEXT        NOT NULL,
    declared_at    TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT media_conversions_tool_unique UNIQUE NULLS NOT DISTINCT (owner, from_format, to_format, tool),
    CHECK (from_format <> to_format)
);

-- A pair has one default at most in each list.
CREATE UNIQUE INDEX IF NOT EXISTS media_conversions_default
    ON media_conversions (owner, from_format, to_format) NULLS NOT DISTINCT WHERE is_default;

INSERT INTO media_conversions (from_format, to_format, tool, file_argument, is_default, declared_by) VALUES
    ('application/pdf', 'text/plain', 'document_link_to_text', 'source', true, 'platform'),
    ('application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'text/plain', 'document_link_to_text', 'source', true, 'platform'),
    ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'text/plain', 'document_link_to_text', 'source', true, 'platform'),
    ('application/vnd.openxmlformats-officedocument.presentationml.presentation', 'text/plain', 'document_link_to_text', 'source', true, 'platform'),
    ('text/csv', 'text/plain', 'document_link_to_text', 'source', true, 'platform')
ON CONFLICT DO NOTHING;

-- ============================================================
-- Ownership acts — the one-record transfers and the ended principals
-- ============================================================
-- `owner_transfers`: one row per administrator's one-record transfer, with the
-- three principals' display names and the former owner's kind as they stood at the
-- transfer, so the former owner's notification reads the row and never a principal
-- row a removal deleted since. `landed_at` marks that the transfer's owner rewrite
-- landed; `told_at` is set with the notification's write. `principal_ends`: one row
-- per ended principal that had something to work on, written in the principal
-- guard's transaction with the account's change; `works_on` is what the act works
-- on, `holders` what depended on each removed thing, and `expired`, `revoked`,
-- `removed_with_account`, `passed`, `needs_key` and `released` what each step did.
-- In both tables `holder` and `lease_until` are the worker's hold: a row whose `holder` is
-- NULL or whose `lease_until` has passed is lapsed, and every write of a holding
-- worker is fenced by its `holder`.
CREATE TABLE IF NOT EXISTS owner_transfers (
    id                  UUID         NOT NULL,
    kind                TEXT         NOT NULL,
    name                TEXT         NOT NULL,
    former_owner        TEXT         NOT NULL,
    former_owner_name   TEXT         NOT NULL,
    former_owner_kind   principal_kind NOT NULL,
    owner               TEXT         NOT NULL,
    owner_name          TEXT         NOT NULL,
    transferred_by      TEXT         NOT NULL,
    transferred_by_name TEXT         NOT NULL,
    transferred_at      TIMESTAMPTZ  NOT NULL,
    landed_at           TIMESTAMPTZ,
    told_at             TIMESTAMPTZ,
    holder              TEXT,
    lease_until         TIMESTAMPTZ,
    PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS owner_transfers_untold_idx ON owner_transfers (transferred_at) WHERE told_at IS NULL;

CREATE TABLE IF NOT EXISTS principal_ends (
    id                    UUID         NOT NULL,
    principal             TEXT         NOT NULL,
    principal_name        TEXT         NOT NULL,
    principal_kind        principal_kind NOT NULL,
    performed_by          TEXT         NOT NULL,
    performed_by_name     TEXT         NOT NULL,
    administrator         TEXT         NOT NULL,
    administrator_name    TEXT         NOT NULL,
    administrator_kind    principal_kind NOT NULL,
    kind                  TEXT         NOT NULL CHECK (kind IN ('disabled', 'removed')),
    works_on              JSONB        NOT NULL,
    holders               JSONB        NOT NULL DEFAULT '[]'::jsonb,
    expired               JSONB        NOT NULL DEFAULT '[]'::jsonb,
    revoked               JSONB        NOT NULL DEFAULT '[]'::jsonb,
    removed_with_account  JSONB        NOT NULL DEFAULT '[]'::jsonb,
    passed                JSONB        NOT NULL DEFAULT '[]'::jsonb,
    needs_key             JSONB        NOT NULL DEFAULT '[]'::jsonb,
    released              JSONB        NOT NULL DEFAULT '[]'::jsonb,
    written_at            TIMESTAMPTZ  NOT NULL DEFAULT now(),
    done_at               TIMESTAMPTZ,
    administrator_told_at TIMESTAMPTZ,
    owner_told_at         TIMESTAMPTZ,
    holder                TEXT,
    lease_until           TIMESTAMPTZ,
    PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS principal_ends_principal_idx ON principal_ends (principal) WHERE done_at IS NULL;
CREATE INDEX IF NOT EXISTS principal_ends_administrator_idx ON principal_ends (administrator)
    WHERE administrator_told_at IS NULL;
CREATE INDEX IF NOT EXISTS principal_ends_owner_untold_idx ON principal_ends (principal)
    WHERE kind = 'disabled' AND owner_told_at IS NULL;

-- ============================================================
-- Tool metadata overlay — folders + per-tool organizational row
-- ============================================================
-- An UNVERSIONED organizational layer over ANY tool in the namespace (native
-- plugin tools, presets and composed tools alike), kept separate from tool behavior.
-- `tool_folders` is a tree of real folder entities (endless nesting via
-- `parent_id`); `tool_meta` is a per-tool row keyed by tool name carrying a
-- display name, a folder placement, user tags, and a tri-state hidden override.
-- Both are plain single-tenant tables (each user runs their own stack). Rows are
-- written by the tool_meta store and cascaded by the preset lifecycle; the rows of
-- a connector's tools go with the connector, and a dangling overlay row for a tool an
-- uninstalled plugin registered itself is kept by design (the UI hides it, and it
-- returns on reinstall).
CREATE TABLE IF NOT EXISTS tool_folders (
    id         UUID         NOT NULL DEFAULT gen_random_uuid(),
    name       TEXT         NOT NULL,
    parent_id  UUID         REFERENCES tool_folders(id),
    created_at TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (id),
    -- Sibling folder names are unique within a parent. `NULLS NOT DISTINCT` is
    -- REQUIRED: root folders have `parent_id IS NULL`, and Postgres's default
    -- NULLS-DISTINCT unique would never fire for them, silently allowing duplicate
    -- root names (fleet target is postgres:16, which supports the modifier). Cycle
    -- prevention is enforced in the store (the parent chain is walked on
    -- move/create), not expressible as a table constraint.
    CONSTRAINT tool_folders_parent_name_unique UNIQUE NULLS NOT DISTINCT (parent_id, name)
);
-- `parent_id` drives child enumeration (`WHERE parent_id = %s`, plus the `IS NULL`
-- root read) and the FK to the parent folder; the unique constraint indexes
-- (parent_id, name). Operator-sized (tens of folders), no further indexes.

-- One organizational overlay row per tool, keyed by tool name. `hidden` is
-- TRI-STATE: NULL = no user opinion (the plugin-declared visibility applies),
-- TRUE = force hidden, FALSE = force visible (unhide a plugin-hidden tool) — a
-- NOT-NULL boolean could not express "unhide a plugin-hidden tool". `folder_id`
-- places the tool in a folder (NULL = unfiled); `tags` is the user's editable
-- categorization (merged with plugin-native tags by the UI). `badges` is the
-- operator-overlay half of a tool's INFORMATIONAL capability badges (unioned with
-- the plugin-declared half for display); the labels are advisory, never enforced.
-- Hidden is UI visibility only, never a security boundary — the tool stays callable.
CREATE TABLE IF NOT EXISTS tool_meta (
    tool_name    TEXT         NOT NULL,
    display_name TEXT,
    folder_id    UUID         REFERENCES tool_folders(id),
    tags         TEXT[]       NOT NULL DEFAULT '{}',
    hidden       BOOLEAN,
    badges       TEXT[]       NOT NULL DEFAULT '{}',
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (tool_name)
);
-- `tool_name` is the sole point-read / upsert key (`WHERE tool_name = %s`); the
-- overlay enumerates the table whole for the list read. `folder_id` is read for
-- the empty-folder-delete guard (`WHERE folder_id = %s`). Operator-sized, no
-- further indexes.

-- ============================================================
-- Runs index — one enumerable row per run
-- ============================================================
-- The platform-side RUNS INDEX — one enumerable row per run, so a deployment can
-- list its runs WITHOUT the observability vendor. A run is one OUTERMOST tool dispatch
-- (`kind` the run kind its tool declares: `tool` or `model-call`) or one session turn
-- (`turn`); a nested dispatch is part of its outermost run, never a row of its own.
--
-- The row is written at dispatch START (`outcome='running'`, `ended_at` NULL) and
-- updated at completion/exception to its terminal `outcome`. A row left `running`
-- with a NULL `ended_at` is an in-flight OR crash-interrupted run — reported
-- honestly as such, never silently reconciled here. `trace_id` is the monitoring
-- trace for deep-linking; NULLABLE and best-effort.
--
-- `door` is the door the run entered through; `principal` the account it acted as
-- (NULL for the platform's own runs under the system door); `key` the minted key it
-- acted as, NULL on an account-bound run. `tool_name` is the tool a dispatch's run
-- dispatched, NULL on a turn row. `preset_name`/`preset_version` are set for
-- a dispatch of a registered preset. `session_id`/`turn` name a turn row's session
-- and turn. `cost_usd`, `input_tokens` and `output_tokens` are the figures the run
-- reported; `attempts` each attempt's outcome; `connections` the connections the run
-- used; its nested calls are the rows of `run_calls`. Single-tenant: no tenant column.
-- Idempotent (`IF NOT EXISTS`) so a replay is inert.
--
-- `interaction_id` is the LIFECYCLE-CORRELATION key (nullable): a dispatch that
-- async-parks records the interaction id its `SuspendedInteraction` sentinel carries,
-- and every later out-of-band resume dispatch (the continuation fire) records the SAME
-- id at its START — so one equality query joins a logical run's parked row and its
-- resume rows. First-set wins (the store's COALESCE keeps an existing value): a resume
-- that parks AGAIN keeps its ORIGIN id, so the column joins a SINGLE-park lifecycle;
-- a multi-park chain is not end-to-end walkable by interaction_id alone. NULL when no
-- correlation exists.
--
-- `outcome='aborted'` is a CANCELLED dispatch (asyncio.CancelledError — a user
-- abort, a shutdown drain, an epoch retire): cancelled is not failed, so it is a
-- distinct terminal state from `error`. The terminal write during a cancellation is
-- best-effort and unshielded — a run whose cancellation outruns the write honestly
-- stays `running` rather than blocking the cancel.
CREATE TABLE IF NOT EXISTS run_index (
    run_id         TEXT         NOT NULL,
    kind           TEXT         NOT NULL,
    door           TEXT         NOT NULL,
    principal      TEXT,
    key            TEXT,
    tool_name      TEXT,
    preset_name    TEXT,
    preset_version INTEGER,
    trace_id       TEXT,
    session_id     TEXT,
    turn           INTEGER,
    interaction_id TEXT,
    outcome        TEXT         NOT NULL DEFAULT 'running',
    -- The text of the failure a run that ended `error` answered its caller; NULL on every other.
    error          TEXT,
    started_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    ended_at       TIMESTAMPTZ,
    cost_usd       DOUBLE PRECISION,
    input_tokens   BIGINT,
    output_tokens  BIGINT,
    attempts       JSONB        NOT NULL DEFAULT '[]'::jsonb,
    connections    JSONB        NOT NULL DEFAULT '[]'::jsonb,
    -- The parked interaction ids this run resumed or took across its dispatch span
    -- (nested inline resumes roll up here, as they open no row of their own). Written
    -- at the terminal write; `[]` for a run that resumed nothing.
    resumed_interactions JSONB   NOT NULL DEFAULT '[]'::jsonb,
    -- The list's tie-break across equal `started_at`, and the second half of its page
    -- cursor: random, so a cursor discloses neither a run id nor the run volume.
    order_key      UUID         NOT NULL DEFAULT gen_random_uuid(),
    PRIMARY KEY (run_id),
    CONSTRAINT run_index_kind_check
        CHECK (kind IN ('tool', 'model-call', 'turn')),
    CONSTRAINT run_index_outcome_check
        CHECK (outcome IN ('running', 'success', 'error', 'parked', 'aborted'))
);

-- The list door pages newest-first over `(started_at, order_key)` from its cursor and the
-- retention prune deletes by `started_at` cutoff, so one composite DESC index backs the
-- ordered keyset seek and the range delete. A row of a session that exists lives with the
-- session.
CREATE INDEX IF NOT EXISTS run_index_started_at_idx
    ON run_index (started_at DESC, order_key DESC);

-- The remaining indexes back the list statement's scope predicates (principal, key,
-- preset name) and its equality filters (preset name+version, session, lifecycle
-- interaction), and the trace routes' read by trace id, so none scans the whole table.
CREATE INDEX IF NOT EXISTS run_index_preset_idx
    ON run_index (preset_name, preset_version);
CREATE INDEX IF NOT EXISTS run_index_principal_idx
    ON run_index (principal);
CREATE INDEX IF NOT EXISTS run_index_key_idx
    ON run_index (key);
CREATE INDEX IF NOT EXISTS run_index_session_idx
    ON run_index (session_id);
CREATE INDEX IF NOT EXISTS run_index_interaction_idx
    ON run_index (interaction_id);
CREATE INDEX IF NOT EXISTS run_index_trace_idx
    ON run_index (trace_id);

-- The nested calls of a run, one row per call, removed with the run. `position` orders a
-- run's entries as they were written; it numbers the table, so it has gaps within a run.
-- `entry` is JSON, not JSONB: it is written and read whole, never queried inside, and a
-- tool's result may hold what JSONB refuses (a NUL character).
CREATE TABLE IF NOT EXISTS run_calls (
    run_id    TEXT    NOT NULL REFERENCES run_index (run_id) ON DELETE CASCADE,
    position  BIGINT  GENERATED ALWAYS AS IDENTITY,
    entry     JSON    NOT NULL,
    PRIMARY KEY (run_id, position)
);
