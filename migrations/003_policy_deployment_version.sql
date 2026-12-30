BEGIN;

ALTER TABLE route_policy
    ADD COLUMN IF NOT EXISTS deployment_version INTEGER NOT NULL DEFAULT 1;

ALTER TABLE route_policy
    ALTER COLUMN deployment_version SET DEFAULT 1;

COMMIT;
