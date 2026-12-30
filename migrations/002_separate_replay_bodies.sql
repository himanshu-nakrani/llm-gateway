BEGIN;

ALTER TABLE request ADD COLUMN IF NOT EXISTS replay_body TEXT;
ALTER TABLE request ADD COLUMN IF NOT EXISTS replay_body_expires_at TIMESTAMPTZ;

-- Backfill the restricted replay copy once, then remove the old dual-use
-- inspection copy for keyed requests.  New writes keep the two purposes apart.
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

COMMIT;
