export const DATA_CLASSES = ["public", "customer", "regulated"] as const;

export type DataClass = (typeof DATA_CLASSES)[number];

export interface CachePolicy {
  enabled: boolean;
  ttl_seconds: number;
  data_version: string;
  deterministic_only: boolean;
}

export interface PolicyDocument {
  eligible_endpoints: string[];
  data_class_rules: Partial<Record<DataClass, string[]>>;
  allowed_regions: string[];
  quality_floors: Record<string, number>;
  default_quality_floor: number;
  budget_period: string;
  budget_reference: string | null;
  cache: CachePolicy;
  fail_fast_on_deadline: boolean;
  max_input_tokens: number;
  max_output_tokens: number;
  retry_budget: number;
  task_type: string;
}

export interface PolicyRevision {
  name: string;
  revision: number;
  document: PolicyDocument;
  cohort_percent: number;
  is_current: boolean;
  deployment_version: number;
  created_at?: string;
  created_by?: string;
}

export interface Policy {
  name: string;
  revisions: PolicyRevision[];
}

export interface PolicyUpdate {
  document: PolicyDocument;
  base_revision: number;
  base_deployment_version?: number;
  cohort_percent: number | null;
  activate_revision: number | null;
}

export interface PolicyRollback {
  activate_revision: number;
  base_revision: number | null;
  base_deployment_version: number;
}

export interface AggregateRow {
  tenant_id: string;
  period?: string;
  requests?: number;
  errors?: number;
  cache_hits?: number;
  cache_misses?: number;
  cache_bypassed?: number;
  cache_not_attempted?: number;
  ttft_avg_ms?: number;
  ttft_p50_ms?: number;
  ttft_p95_ms?: number;
  latency_avg_ms?: number;
  latency_p50_ms?: number;
  latency_p95_ms?: number;
  settled_usd?: string;
  held_usd?: string;
}

export interface Exclusion {
  endpoint_id: string;
  reason_code: string;
  phase?: string;
}

export interface Attempt {
  attempt_id?: string;
  ordinal: number;
  endpoint_id: string;
  outcome?: string;
  ttft_ms?: number | null;
  latency_ms?: number | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  reserved_usd?: string;
  settled_usd?: string;
  reservation_state?: string;
  settlement_state?: string;
  price_version?: string;
  budget_period?: string;
}

export interface RequestRecord {
  id: string;
  tenant_id?: string;
  policy_name?: string;
  policy_revision?: number;
  task_type?: string;
  data_class?: string;
  status?: string;
  correlation_id?: string;
  route: {
    endpoint?: string;
    model?: string;
  } | null;
  selected_reason?: string;
  eligible: string[];
  excluded: Exclusion[];
  cache: {
    status?: string;
    reason?: string;
  };
  attempts: Attempt[];
  raw: unknown;
}
