import type {
  AggregateRow,
  Attempt,
  Policy,
  PolicyDocument,
  PolicyRevision,
  RequestRecord,
} from "@/lib/types";

/** Return a fresh valid document for each test; nested objects are never shared. */
export function makePolicyDocument(
  overrides: Partial<PolicyDocument> = {},
): PolicyDocument {
  return {
    eligible_endpoints: ["low-cost-a"],
    data_class_rules: { public: ["low-cost-a"] },
    allowed_regions: [],
    quality_floors: { general: 0.5 },
    default_quality_floor: 0.5,
    budget_period: "monthly",
    budget_reference: null,
    cache: {
      enabled: true,
      ttl_seconds: 300,
      data_version: "test-v1",
      deterministic_only: true,
    },
    fail_fast_on_deadline: false,
    max_input_tokens: 8192,
    max_output_tokens: 4096,
    retry_budget: 1,
    task_type: "general",
    ...overrides,
  };
}

export function makeRevision(
  overrides: Partial<PolicyRevision> = {},
): PolicyRevision {
  const revision = overrides.revision ?? 1;
  return {
    name: "faq-public",
    revision,
    document: makePolicyDocument(),
    cohort_percent: 100,
    is_current: revision === 1,
    deployment_version: 1,
    created_at: "2026-01-02T03:04:05Z",
    created_by: "test-admin",
    ...overrides,
  };
}

export function makePolicy(revisions: PolicyRevision[] = [makeRevision()]): Policy {
  return {
    name: revisions[0]?.name ?? "faq-public",
    revisions,
  };
}

export function makeAggregateRow(
  overrides: Partial<AggregateRow> = {},
): AggregateRow {
  return {
    tenant_id: "tenant-test",
    period: "monthly",
    requests: 10,
    errors: 1,
    cache_hits: 4,
    cache_misses: 5,
    cache_bypassed: 1,
    cache_not_attempted: 0,
    ttft_avg_ms: 100,
    ttft_p50_ms: 90,
    ttft_p95_ms: 180,
    latency_avg_ms: 500,
    latency_p50_ms: 450,
    latency_p95_ms: 900,
    settled_usd: "0.00027",
    held_usd: "0",
    ...overrides,
  };
}

export function makeAttempt(overrides: Partial<Attempt> = {}): Attempt {
  return {
    attempt_id: "att_test",
    ordinal: 1,
    endpoint_id: "low-cost-a",
    outcome: "succeeded",
    ttft_ms: 100,
    latency_ms: 500,
    input_tokens: 11,
    output_tokens: 7,
    reserved_usd: "0.0003",
    settled_usd: "0.00027",
    reservation_state: "settled",
    settlement_state: "settled",
    price_version: "3",
    budget_period: "monthly",
    ...overrides,
  };
}

export function makeRequestRecord(
  overrides: Partial<RequestRecord> = {},
): RequestRecord {
  return {
    id: "req_test",
    tenant_id: "tenant-test",
    policy_name: "faq-public",
    policy_revision: 1,
    task_type: "general",
    data_class: "public",
    status: "succeeded",
    correlation_id: "corr_test",
    route: { endpoint: "low-cost-a", model: "simulator-low-cost-a" },
    selected_reason: "cheapest_eligible_above_quality_floor",
    eligible: ["low-cost-a"],
    excluded: [],
    cache: { status: "miss" },
    attempts: [makeAttempt()],
    raw: { request_id: "req_test", status: "succeeded" },
    ...overrides,
  };
}
