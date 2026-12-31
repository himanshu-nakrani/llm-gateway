BEGIN;

CREATE TABLE IF NOT EXISTS gateway_schema_migration (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 001 was extended in place during early development.  These guarded alters
-- make this incremental script upgrade both that original schema and newer
-- ORM-created schemas without requiring a destructive rebuild.
ALTER TABLE tenant ADD COLUMN IF NOT EXISTS default_data_class VARCHAR(16) NOT NULL DEFAULT 'customer';
ALTER TABLE tenant ADD COLUMN IF NOT EXISTS access_scope VARCHAR(128) NOT NULL DEFAULT 'default';
ALTER TABLE tenant ADD COLUMN IF NOT EXISTS quota_per_minute INTEGER NOT NULL DEFAULT 60;
ALTER TABLE tenant ADD COLUMN IF NOT EXISTS logging_enabled BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE request ADD COLUMN IF NOT EXISTS trace_id VARCHAR(64);
ALTER TABLE request ADD COLUMN IF NOT EXISTS decision_document JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE request ADD COLUMN IF NOT EXISTS response_body TEXT;
ALTER TABLE request ADD COLUMN IF NOT EXISTS response_body_expires_at TIMESTAMPTZ;
ALTER TABLE request ADD COLUMN IF NOT EXISTS replay_body TEXT;
ALTER TABLE request ADD COLUMN IF NOT EXISTS replay_body_expires_at TIMESTAMPTZ;

DO $alignment$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ck_tenant_valid_default_data_class'
          AND conrelid = 'tenant'::regclass
    ) THEN
        ALTER TABLE tenant ADD CONSTRAINT ck_tenant_valid_default_data_class
            CHECK (default_data_class IN ('public', 'customer', 'regulated'));
    END IF;
END
$alignment$;

-- Keep the legacy data transition exclusive with concurrent request writes.
LOCK TABLE request IN SHARE ROW EXCLUSIVE MODE;

DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM gateway_schema_migration
        WHERE version = '002_separate_replay_bodies'
    ) THEN
        -- Only rows selected here are legacy dual-use rows.  In particular,
        -- rows which already have distinct replay/debug bodies are not touched
        -- when an ORM-created database has no migration marker.
        CREATE TEMP TABLE _gateway_legacy_body_rows ON COMMIT DROP AS
        SELECT id
        FROM request
        WHERE idempotency_key IS NOT NULL
          AND replay_body IS NULL
          AND response_body IS NOT NULL;

        UPDATE request AS row
        SET replay_body = row.response_body,
            replay_body_expires_at = row.response_body_expires_at
        FROM _gateway_legacy_body_rows AS legacy
        WHERE row.id = legacy.id;

        UPDATE request AS row
        SET response_body = NULL,
            response_body_expires_at = NULL
        FROM _gateway_legacy_body_rows AS legacy
        WHERE row.id = legacy.id;

        INSERT INTO gateway_schema_migration (version)
        VALUES ('002_separate_replay_bodies');
    END IF;
END
$migration$;

COMMIT;
