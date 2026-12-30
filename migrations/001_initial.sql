BEGIN;

CREATE TABLE tenant (
    id VARCHAR(64) PRIMARY KEY,
    name VARCHAR(200) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'active',
    default_data_class VARCHAR(16) NOT NULL DEFAULT 'customer',
    access_scope VARCHAR(128) NOT NULL DEFAULT 'default',
    quota_per_minute INTEGER NOT NULL DEFAULT 60,
    logging_enabled BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_tenant_valid_default_data_class CHECK (
        default_data_class IN ('public', 'customer', 'regulated')
    )
);

CREATE TABLE gateway_key (
    id VARCHAR(64) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL REFERENCES tenant(id),
    name VARCHAR(128) NOT NULL,
    key_hash VARCHAR(64) NOT NULL UNIQUE,
    scopes JSONB NOT NULL DEFAULT '[]'::jsonb,
    status VARCHAR(32) NOT NULL DEFAULT 'active',
    expires_at TIMESTAMPTZ,
    last_used_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_gateway_key_sha256_hex CHECK (length(key_hash) = 64),
    CONSTRAINT ck_gateway_key_valid_status CHECK (status IN ('active', 'disabled', 'revoked'))
);
CREATE INDEX ix_gateway_key_tenant_id ON gateway_key (tenant_id);

CREATE TABLE route_policy (
    name VARCHAR(128) NOT NULL,
    revision INTEGER NOT NULL,
    document JSONB NOT NULL,
    cohort_percent INTEGER NOT NULL DEFAULT 0,
    is_current BOOLEAN NOT NULL DEFAULT false,
    created_by VARCHAR(128) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (name, revision),
    CONSTRAINT ck_route_policy_valid_cohort_percent CHECK (cohort_percent BETWEEN 0 AND 100)
);
CREATE UNIQUE INDEX uq_route_policy_current_name ON route_policy (name) WHERE is_current;

CREATE TABLE endpoint (
    id VARCHAR(128) PRIMARY KEY,
    provider VARCHAR(128) NOT NULL,
    model VARCHAR(256) NOT NULL,
    regions JSONB NOT NULL DEFAULT '[]'::jsonb,
    data_classes JSONB NOT NULL DEFAULT '[]'::jsonb,
    max_context INTEGER NOT NULL,
    supports_tools BOOLEAN NOT NULL DEFAULT false,
    supports_schema BOOLEAN NOT NULL DEFAULT false,
    enabled BOOLEAN NOT NULL DEFAULT true,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE price_table (
    endpoint_id VARCHAR(128) NOT NULL REFERENCES endpoint(id),
    version INTEGER NOT NULL,
    input_per_mtok NUMERIC(36, 18) NOT NULL,
    output_per_mtok NUMERIC(36, 18) NOT NULL,
    effective_from TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (endpoint_id, version),
    CONSTRAINT ck_price_table_nonnegative_input_price CHECK (input_per_mtok >= 0),
    CONSTRAINT ck_price_table_nonnegative_output_price CHECK (output_per_mtok >= 0)
);

CREATE TABLE budget (
    tenant_id VARCHAR(64) NOT NULL REFERENCES tenant(id),
    period VARCHAR(64) NOT NULL,
    limit_usd NUMERIC(36, 18) NOT NULL,
    available_usd NUMERIC(36, 18) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, period),
    CONSTRAINT ck_budget_nonnegative_limit CHECK (limit_usd >= 0),
    CONSTRAINT ck_budget_nonnegative_available CHECK (available_usd >= 0),
    CONSTRAINT ck_budget_available_within_limit CHECK (available_usd <= limit_usd)
);

CREATE TABLE request (
    id VARCHAR(64) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL REFERENCES tenant(id),
    policy_name VARCHAR(128) NOT NULL,
    policy_revision INTEGER NOT NULL,
    task_type VARCHAR(64) NOT NULL,
    data_class VARCHAR(16) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'pending',
    idempotency_key VARCHAR(256),
    request_hash VARCHAR(64),
    cache_status VARCHAR(32) NOT NULL DEFAULT 'not_attempted',
    cache_reason VARCHAR(128),
    correlation_id VARCHAR(64) NOT NULL UNIQUE,
    trace_id VARCHAR(64),
    decision_document JSONB NOT NULL DEFAULT '{}'::jsonb,
    response_body TEXT,
    response_body_expires_at TIMESTAMPTZ,
    replay_body TEXT,
    replay_body_expires_at TIMESTAMPTZ,
    selected_endpoint_id VARCHAR(128) REFERENCES endpoint(id),
    failure_code VARCHAR(64),
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_request_tenant_idempotency_key UNIQUE (tenant_id, idempotency_key),
    CONSTRAINT fk_request_policy FOREIGN KEY (policy_name, policy_revision)
        REFERENCES route_policy(name, revision),
    CONSTRAINT ck_request_valid_data_class
        CHECK (data_class IN ('public', 'customer', 'regulated'))
);
CREATE INDEX ix_request_tenant_created ON request (tenant_id, created_at);

CREATE TABLE attempt (
    id VARCHAR(64) PRIMARY KEY,
    request_id VARCHAR(64) NOT NULL REFERENCES request(id),
    ordinal INTEGER NOT NULL,
    endpoint_id VARCHAR(128) NOT NULL REFERENCES endpoint(id),
    outcome VARCHAR(32) NOT NULL DEFAULT 'pending',
    ttft_ms INTEGER,
    latency_ms INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd NUMERIC(36, 18),
    provider_request_id VARCHAR(256),
    failure_code VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_attempt_request_ordinal UNIQUE (request_id, ordinal),
    CONSTRAINT ck_attempt_nonnegative_ordinal CHECK (ordinal >= 0),
    CONSTRAINT ck_attempt_nonnegative_input_tokens CHECK (input_tokens >= 0),
    CONSTRAINT ck_attempt_nonnegative_output_tokens CHECK (output_tokens >= 0),
    CONSTRAINT ck_attempt_nonnegative_cost CHECK (cost_usd >= 0)
);
CREATE INDEX ix_attempt_request_id ON attempt (request_id);

CREATE TABLE reservation (
    id VARCHAR(64) PRIMARY KEY,
    attempt_id VARCHAR(64) NOT NULL UNIQUE REFERENCES attempt(id),
    request_id VARCHAR(64) NOT NULL REFERENCES request(id),
    tenant_id VARCHAR(64) NOT NULL REFERENCES tenant(id),
    period VARCHAR(64) NOT NULL,
    state VARCHAR(16) NOT NULL DEFAULT 'held',
    reserved_usd NUMERIC(36, 18) NOT NULL,
    settled_usd NUMERIC(36, 18) NOT NULL DEFAULT 0,
    price_version INTEGER NOT NULL,
    void_reason TEXT,
    resolved_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT fk_reservation_budget FOREIGN KEY (tenant_id, period)
        REFERENCES budget(tenant_id, period),
    CONSTRAINT ck_reservation_valid_state CHECK (state IN ('held', 'settled', 'voided')),
    CONSTRAINT ck_reservation_nonnegative_reserved CHECK (reserved_usd >= 0),
    CONSTRAINT ck_reservation_nonnegative_settled CHECK (settled_usd >= 0),
    CONSTRAINT ck_reservation_valid_settlement CHECK (
        (state IN ('held', 'voided') AND settled_usd = 0)
        OR (state = 'settled' AND settled_usd <= reserved_usd)
    )
);
CREATE INDEX ix_reservation_tenant_period ON reservation (tenant_id, period);

CREATE TABLE decision_exclusion (
    request_id VARCHAR(64) NOT NULL REFERENCES request(id),
    endpoint_id VARCHAR(128) NOT NULL REFERENCES endpoint(id),
    reason_code VARCHAR(64) NOT NULL,
    phase VARCHAR(32) NOT NULL DEFAULT 'eligibility',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (request_id, endpoint_id)
);

CREATE TABLE event_outbox (
    event_id VARCHAR(64) PRIMARY KEY,
    request_id VARCHAR(64) NOT NULL REFERENCES request(id),
    sequence INTEGER NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1,
    type VARCHAR(64) NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    trace_id VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_event_outbox_request_sequence UNIQUE (request_id, sequence),
    CONSTRAINT ck_event_outbox_nonnegative_sequence CHECK (sequence >= 0),
    CONSTRAINT ck_event_outbox_positive_schema_version CHECK (schema_version > 0)
);
CREATE INDEX ix_event_outbox_request_sequence ON event_outbox (request_id, sequence);

CREATE TABLE quality_floor (
    task_type VARCHAR(64) NOT NULL,
    endpoint_id VARCHAR(128) NOT NULL REFERENCES endpoint(id),
    eval_run_id VARCHAR(128) NOT NULL,
    score NUMERIC(6, 5) NOT NULL,
    dataset_version VARCHAR(128) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (task_type, endpoint_id, eval_run_id),
    CONSTRAINT ck_quality_floor_valid_score CHECK (score BETWEEN 0 AND 1)
);

CREATE TABLE audit_event (
    event_id VARCHAR(64) PRIMARY KEY,
    tenant_id VARCHAR(64) REFERENCES tenant(id),
    actor_id VARCHAR(128) NOT NULL,
    action VARCHAR(64) NOT NULL,
    resource_type VARCHAR(64) NOT NULL,
    resource_id VARCHAR(128) NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    trace_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Revision content is immutable; only deployment state and updated_at may change.
CREATE FUNCTION protect_route_policy_revision() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.name IS DISTINCT FROM OLD.name
       OR NEW.revision IS DISTINCT FROM OLD.revision
       OR NEW.document IS DISTINCT FROM OLD.document
       OR NEW.created_by IS DISTINCT FROM OLD.created_by
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'route policy revision content is immutable';
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;
CREATE TRIGGER route_policy_revision_immutable
BEFORE UPDATE ON route_policy
FOR EACH ROW EXECUTE FUNCTION protect_route_policy_revision();

-- A reservation may make exactly one transition out of held.
CREATE FUNCTION protect_reservation_transition() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.state <> 'held' OR NEW.state NOT IN ('settled', 'voided') THEN
        RAISE EXCEPTION 'reservation must transition exactly once from held';
    END IF;
    IF NEW.attempt_id IS DISTINCT FROM OLD.attempt_id
       OR NEW.request_id IS DISTINCT FROM OLD.request_id
       OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
       OR NEW.period IS DISTINCT FROM OLD.period
       OR NEW.reserved_usd IS DISTINCT FROM OLD.reserved_usd
       OR NEW.price_version IS DISTINCT FROM OLD.price_version
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'reservation terms are immutable';
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;
CREATE TRIGGER reservation_single_transition
BEFORE UPDATE ON reservation
FOR EACH ROW EXECUTE FUNCTION protect_reservation_transition();

CREATE FUNCTION reject_append_only_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'append-only records cannot be updated or deleted';
END;
$$;
CREATE TRIGGER event_outbox_append_only
BEFORE UPDATE OR DELETE ON event_outbox
FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();
CREATE TRIGGER audit_event_append_only
BEFORE UPDATE OR DELETE ON audit_event
FOR EACH ROW EXECUTE FUNCTION reject_append_only_mutation();

COMMIT;
