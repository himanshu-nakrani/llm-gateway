BEGIN;

CREATE TABLE IF NOT EXISTS gateway_schema_migration (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE request ADD COLUMN IF NOT EXISTS replay_body TEXT;
ALTER TABLE request ADD COLUMN IF NOT EXISTS replay_body_expires_at TIMESTAMPTZ;

DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM gateway_schema_migration
        WHERE version = '002_separate_replay_bodies'
    ) THEN
        -- Backfill the restricted replay copy once, then remove the old
        -- dual-use inspection copy for keyed requests.  The marker makes
        -- reruns harmless after new split-body writes have occurred.
        UPDATE request
        SET replay_body = response_body,
            replay_body_expires_at = response_body_expires_at
        WHERE idempotency_key IS NOT NULL
          AND replay_body IS NULL
          AND response_body IS NOT NULL;

        UPDATE request
        SET response_body = NULL,
            response_body_expires_at = NULL
        WHERE idempotency_key IS NOT NULL;

        INSERT INTO gateway_schema_migration (version)
        VALUES ('002_separate_replay_bodies');
    END IF;
END
$migration$;

COMMIT;
