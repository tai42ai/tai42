-- The subject-keyed state store — a door-agnostic record substrate keyed by
-- SUBJECT under the conversation-target scope. A subject is (target_kind,
-- target_name, kind, key):
-- the (target_kind, target_name) pair is the only tenancy this platform has, kind
-- names the subject family a state declares, key addresses one subject in it.
--
-- Nine tables under the `states` component, bound through the kit DB registry
-- (env TAI_DB_BINDING_STATES, defaulting to the `default` database like `skeleton`).
-- The column comments state the invariants the tables cannot express; the store
-- (states/store.py) enforces the rest.

-- The catalog row versions: every insert or update of a `state_declarations` or
-- `state_templates` row takes its `version` from this one sequence, so a version only
-- rises and never repeats for a name, even across a delete and a re-create of the row.
-- Every process-local derived artifact of a catalog row keys on that version.
CREATE SEQUENCE IF NOT EXISTS state_catalog_versions AS BIGINT;

-- A declared state: its author base `schema`, the composed `effective_schema`
-- every document validation reads (base + each attached template's fragment), the
-- `subject_kinds` it serves and the `default_subject_kind` a door's ambient subject
-- resolves to, and an optional per-state `retention_days` (INT4; NULL keeps records
-- forever unless the global default is set). `version` is drawn from
-- `state_catalog_versions` on every write to the row (an attachment write or any write of an
-- attached template's row included). Both schemas are JSON: they read back with their members in the
-- order they were written. Their checks refuse a NUL character or a lone surrogate. `ownership` is the
-- state's ownership fields as opaque JSONB, over the declaration and every row keyed by its name.
CREATE TABLE IF NOT EXISTS state_declarations (
    name                 TEXT PRIMARY KEY,
    description          TEXT        NOT NULL DEFAULT '',
    schema               JSON        NOT NULL DEFAULT '{}' CHECK ((schema::jsonb) IS NOT NULL),
    effective_schema     JSON        NOT NULL DEFAULT '{}' CHECK ((effective_schema::jsonb) IS NOT NULL),
    subject_kinds        JSONB       NOT NULL DEFAULT '[]'::jsonb,
    default_subject_kind TEXT        NOT NULL DEFAULT '',
    retention_days       INTEGER,
    ownership            JSONB       NOT NULL,
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    version              BIGINT      NOT NULL DEFAULT nextval('state_catalog_versions')
);

-- A platform state-template document (schema fragment + parameters + write regimes +
-- attach-time declarations + trace switch). `shipped_hash` is the seed applier's
-- canonical-body hash on a shipped default (NULL for an operator upload); it is the
-- only field that tells an unedited shipped template from an operator-owned one.
-- `version` is drawn from `state_catalog_versions` on every write to the row. `body` is JSON: it
-- reads back with its members in the order they were written. Its check refuses a NUL character or a
-- lone surrogate. `jq_source` is the template's jq file as its owner typed it, NULL where it has none;
-- the copy the jq library builds from is a stored object. `ownership` is the template's ownership
-- fields as opaque JSONB. `id` tells this record from one stored under the same name before or after it:
-- drawn when the row is inserted, kept by every later write.
CREATE TABLE IF NOT EXISTS state_templates (
    name         TEXT PRIMARY KEY,
    id           TEXT        NOT NULL UNIQUE,
    body         JSON        NOT NULL DEFAULT '{}' CHECK ((body::jsonb) IS NOT NULL),
    programs     JSON        NOT NULL DEFAULT '{}' CHECK ((programs::jsonb) IS NOT NULL),
    jq_source    TEXT,
    ownership    JSONB       NOT NULL,
    shipped_hash TEXT,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    version      BIGINT      NOT NULL DEFAULT nextval('state_catalog_versions')
);

-- One attachment of a template on a state at `path`, carrying its `parameters` as given
-- and the attach-time `declarations` values. The effective schema on the state is
-- recomposed from every attachment in the same transaction as an attach write. `parameters` and
-- `declarations` are JSON: they read back with their members in the order they were written.
-- Their checks refuse a NUL character or a lone surrogate. `template` is the name the state reads,
-- whichever record stands under it; `template_id` the `id` of the record the attach was made to, whose writes
-- alone may rewrite the state. The row outlives that record.
CREATE TABLE IF NOT EXISTS state_attachments (
    state        TEXT        NOT NULL,
    template     TEXT        NOT NULL,
    template_id  TEXT        NOT NULL,
    path         JSONB       NOT NULL DEFAULT '[]'::jsonb,
    parameters   JSON        NOT NULL DEFAULT '{}' CHECK ((parameters::jsonb) IS NOT NULL),
    declarations JSON        NOT NULL DEFAULT '{}' CHECK ((declarations::jsonb) IS NOT NULL),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (state, template)
);
CREATE INDEX IF NOT EXISTS state_attachments_template_idx ON state_attachments (template);
CREATE INDEX IF NOT EXISTS state_attachments_template_id_idx ON state_attachments (template_id);

-- One record: the JSON `data` document for a subject, validated whole against the
-- state's effective schema on every write, plus its `updated_at` (the write's
-- commit-ordered clock, returned as `seq` — the channel ordering key). The subject
-- is the four columns; equality (and identity across every store method) is all
-- four under `state`. `data` is JSON: it reads back with its members in the order they were written.
-- It has no check: its index parses `data` as JSONB whenever it is written, which refuses a NUL character or a lone
-- surrogate.
CREATE TABLE IF NOT EXISTS state_records (
    state        TEXT             NOT NULL,
    target_kind  TEXT             NOT NULL,
    target_name  TEXT             NOT NULL,
    subject_kind TEXT             NOT NULL,
    subject_key  TEXT             NOT NULL,
    data         JSON             NOT NULL DEFAULT '{}',
    updated_at   TIMESTAMPTZ      NOT NULL DEFAULT now(),
    PRIMARY KEY (state, target_kind, target_name, subject_kind, subject_key)
);
CREATE INDEX IF NOT EXISTS state_records_data_gin ON state_records USING gin ((data::jsonb) jsonb_path_ops);
-- The subject across every state: the PK is led by `state`, so a cross-state delete of one
-- subject (the conversation reset that forgets a thread's or person's declared-state records
-- wherever a declaration keeps them) omits `state` and cannot use the PK. This index serves it.
CREATE INDEX IF NOT EXISTS state_records_subject_idx
    ON state_records (target_kind, target_name, subject_kind, subject_key);

-- A subject alias: a fold leaves ONE live record and an alias row, and every record
-- access resolves the subject through this table (one hop by invariant — a fold
-- flattens every alias that pointed at the folded subject onto the new canonical).
-- Aliases are IDENTITY, not data: the retention sweep never touches them; an erase
-- deletes the surviving record AND every alias pointing at it; a declaration delete
-- cascades them.
CREATE TABLE IF NOT EXISTS state_subject_aliases (
    state          TEXT        NOT NULL,
    target_kind    TEXT        NOT NULL,
    target_name    TEXT        NOT NULL,
    alias_kind     TEXT        NOT NULL,
    alias_key      TEXT        NOT NULL,
    canonical_kind TEXT        NOT NULL,
    canonical_key  TEXT        NOT NULL,
    mode           TEXT        NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (state, target_kind, target_name, alias_kind, alias_key)
);
CREATE INDEX IF NOT EXISTS state_subject_aliases_canonical_idx
    ON state_subject_aliases (state, target_kind, target_name, canonical_kind, canonical_key);

-- The idempotency ledger: an `apply` carrying an op_id inserts it here for the state and the
-- surviving subject it writes, so one id applies once on each record; a replayed id returns
-- without touching the record. A fold copies the folded subject's ids to the survivor. The save
-- of an update set written once per run, and the end of a run that closes its set to every later
-- save, insert the set's key, which belongs to no record: its five subject columns are empty. The
-- retention sweep prunes rows older than the op-retention window.
CREATE TABLE IF NOT EXISTS state_applied_ops (
    state        TEXT        NOT NULL,
    target_kind  TEXT        NOT NULL,
    target_name  TEXT        NOT NULL,
    subject_kind TEXT        NOT NULL,
    subject_key  TEXT        NOT NULL,
    op_id        TEXT        NOT NULL,
    applied_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (state, target_kind, target_name, subject_kind, subject_key, op_id)
);
CREATE INDEX IF NOT EXISTS state_applied_ops_applied_at_idx ON state_applied_ops (applied_at);

-- The write provenance ledger — the audit of who wrote what. One row per write door
-- crossing, recorded in the same transaction as the record change: the completed
-- origin (`door`/`actor` stamped by the platform chokepoint from the ambient context;
-- `consumer`/`meta`/`run_id`/`turn_id`/`inbound_id`/`op_id` carrying what each side knows) and the
-- absolute `paths` the write touched. The ledger is never optional and a consumer can
-- never forge `door`/`actor`.
CREATE TABLE IF NOT EXISTS state_writes (
    id           BIGSERIAL PRIMARY KEY,
    state        TEXT        NOT NULL,
    target_kind  TEXT        NOT NULL,
    target_name  TEXT        NOT NULL,
    subject_kind TEXT        NOT NULL,
    subject_key  TEXT        NOT NULL,
    seq          DOUBLE PRECISION,
    at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    door         TEXT        NOT NULL,
    actor        TEXT,
    consumer     TEXT,
    meta         JSONB,
    run_id       TEXT,
    turn_id      TEXT,
    inbound_id   TEXT,
    paths        JSONB       NOT NULL DEFAULT '[]'::jsonb,
    op_id        TEXT
);
CREATE INDEX IF NOT EXISTS state_writes_subject_idx
    ON state_writes (state, target_kind, target_name, subject_kind, subject_key, id DESC);

-- Durable pending saves: a run's validated record writes and its deferred calls, written before the reply and
-- applied after it. A row is deleted in the transaction that finishes it, so the table holds only outstanding rows.
-- Keys are compact JSON arrays: record_keys [state,tk,tn,kind,key] of every staged subject, its canonical and its
-- aliases; subject_keys [tk,tn,kind,key] of the same subjects plus the enqueuing door's candidates; targets [tk,tn]
-- of every entry of both. The id is the per-key FIFO order. An 'awaiting_outcome' row holds the writes and calls a
-- conversation turn put on its reply's outcome: it is ordered and waited on like any save by every other turn, and
-- by nothing inside its own turn; when the reply reaches its first announced delivery status, landed_status is set,
-- the status is handed into each write's input and each call's arguments, and the row turns 'pending' (or 'calls'
-- when it holds no write). A 'parked' row holds what a turn that parked held: it is ordered and waited on by
-- nothing until the resumed turn's commit, or its reply's send, re-arms it as an 'awaiting_outcome' row.
-- `records`, `subjects` and `calls` are JSON: they read back with their members in the order they were written.
-- Their checks refuse at the save what a JSONB value cannot hold: a NUL character or a lone surrogate.
CREATE TABLE IF NOT EXISTS state_outbox (
    id                 BIGSERIAL   PRIMARY KEY,
    status             TEXT        NOT NULL,             -- 'awaiting_outcome' | 'parked' | 'pending' | 'calls' | 'running' | 'failed'
    record_keys        TEXT[]      NOT NULL,
    subject_keys       TEXT[]      NOT NULL,
    targets            TEXT[]      NOT NULL,
    -- every state the row writes, each standing: a state's delete takes its part of the row
    states             TEXT[]      NOT NULL,
    run_id             TEXT,
    trace_id           TEXT,                             -- the run's monitoring trace, when one was active
    parent_span_id     TEXT,                             -- the span live when the save was staged
    -- the staged writes in authored order
    records            JSON        NOT NULL CHECK ((records::jsonb) IS NOT NULL),
    -- per subject: base seq, declaration version, projection
    subjects           JSON        NOT NULL CHECK ((subjects::jsonb) IS NOT NULL),
    -- the deferred calls in authored order
    calls              JSON        NOT NULL CHECK ((calls::jsonb) IS NOT NULL),
    calls_done         INTEGER     NOT NULL DEFAULT 0,
    attempts           INTEGER     NOT NULL DEFAULT 0,
    next_attempt_at    TIMESTAMPTZ,
    claimed_by         TEXT,
    lease_until        TIMESTAMPTZ,
    last_error         TEXT,
    failed_phase       TEXT,                             -- 'records' | 'calls' when status = 'failed'
    created_at         TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    applicable_at      TIMESTAMPTZ,                      -- when the row became the outbox's to apply; NULL while held
    records_applied_at TIMESTAMPTZ,
    failed_at          TIMESTAMPTZ,
    turn_id            TEXT,                             -- the turn the row was written in; a held row waits for its reply
    landed_status      TEXT                              -- that reply's first announced delivery status, once landed
);
CREATE INDEX IF NOT EXISTS state_outbox_record_keys_gin ON state_outbox USING gin (record_keys);
CREATE INDEX IF NOT EXISTS state_outbox_subject_keys_gin ON state_outbox USING gin (subject_keys);
CREATE INDEX IF NOT EXISTS state_outbox_targets_gin ON state_outbox USING gin (targets);
CREATE INDEX IF NOT EXISTS state_outbox_states_gin ON state_outbox USING gin (states);
CREATE INDEX IF NOT EXISTS state_outbox_status_idx ON state_outbox (status, id);
CREATE INDEX IF NOT EXISTS state_outbox_turn_idx ON state_outbox (turn_id) WHERE turn_id IS NOT NULL;

-- One applied migration: a schema change that rewrote every stored record of the state
-- through a jq `program`, moving its declaration from `from_version` to `to_version`.
-- Four changes write one: a re-declare, an attach, a detach, and a template replace, which
-- writes one per attached state. `template`/`path` name the attachment of the last three and
-- are NULL for a re-declare. The row is written in the change's own transaction, so a failed
-- migration leaves none; `door`/`actor` are the change's completed origin, as on
-- `state_writes`, and a declaration delete removes the state's rows.
CREATE TABLE IF NOT EXISTS state_migrations (
    state        TEXT        NOT NULL,
    from_version BIGINT      NOT NULL,
    to_version   BIGINT      NOT NULL,
    program      TEXT        NOT NULL,
    records      INTEGER     NOT NULL,
    applied_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    door         TEXT        NOT NULL,
    actor        TEXT,
    template     TEXT,
    path         JSONB,
    PRIMARY KEY (state, to_version)
);
