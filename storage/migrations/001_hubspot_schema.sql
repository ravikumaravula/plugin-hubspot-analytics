-- hubspot-analytics 001: core tables
--
-- One row per HubSpot record, keyed by HubSpot's own id so a repeated sync
-- updates rows instead of duplicating them. `properties` keeps every
-- property HubSpot returned, so a later version can add columns without
-- another full pull.
-- NOTE: hubspot_contacts holds personal data (email, names). Treat the
-- database accordingly.

CREATE TABLE IF NOT EXISTS hubspot_pipeline_stages (
    pipeline_id     TEXT        NOT NULL,
    pipeline_label  TEXT        NOT NULL,
    stage_id        TEXT        NOT NULL,
    stage_label     TEXT        NOT NULL,
    display_order   INTEGER     NOT NULL DEFAULT 0,
    is_closed       BOOLEAN     NOT NULL DEFAULT false,
    is_closed_won   BOOLEAN     NOT NULL DEFAULT false,
    probability     NUMERIC(5,4),
    synced_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (pipeline_id, stage_id)
);

CREATE TABLE IF NOT EXISTS hubspot_deals (
    id            TEXT        PRIMARY KEY,
    name          TEXT,
    amount        NUMERIC(18,2),
    pipeline_id   TEXT,
    stage_id      TEXT,
    owner_id      TEXT,
    close_date    TIMESTAMPTZ,
    created_hs    TIMESTAMPTZ,
    updated_hs    TIMESTAMPTZ,
    archived      BOOLEAN     NOT NULL DEFAULT false,
    properties    JSONB       NOT NULL DEFAULT '{}',
    synced_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS hubspot_deals_stage_idx   ON hubspot_deals (pipeline_id, stage_id);
CREATE INDEX IF NOT EXISTS hubspot_deals_created_idx ON hubspot_deals (created_hs);
CREATE INDEX IF NOT EXISTS hubspot_deals_close_idx   ON hubspot_deals (close_date);

CREATE TABLE IF NOT EXISTS hubspot_contacts (
    id               TEXT        PRIMARY KEY,
    email            TEXT,
    first_name       TEXT,
    last_name        TEXT,
    lifecycle_stage  TEXT,
    lead_status      TEXT,
    owner_id         TEXT,
    created_hs       TIMESTAMPTZ,
    updated_hs       TIMESTAMPTZ,
    archived         BOOLEAN     NOT NULL DEFAULT false,
    properties       JSONB       NOT NULL DEFAULT '{}',
    synced_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS hubspot_contacts_lifecycle_idx ON hubspot_contacts (lifecycle_stage);
CREATE INDEX IF NOT EXISTS hubspot_contacts_created_idx   ON hubspot_contacts (created_hs);

CREATE TABLE IF NOT EXISTS hubspot_companies (
    id          TEXT        PRIMARY KEY,
    name        TEXT,
    domain      TEXT,
    industry    TEXT,
    owner_id    TEXT,
    created_hs  TIMESTAMPTZ,
    updated_hs  TIMESTAMPTZ,
    archived    BOOLEAN     NOT NULL DEFAULT false,
    properties  JSONB       NOT NULL DEFAULT '{}',
    synced_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Small key/value checkpoint (portal id, last run, per-object status).
CREATE TABLE IF NOT EXISTS hubspot_sync_state (
    key        TEXT        PRIMARY KEY,
    value      JSONB       NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
