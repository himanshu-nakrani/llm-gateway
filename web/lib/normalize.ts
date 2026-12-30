import {
  DATA_CLASSES,
  type AggregateRow,
  type Attempt,
  type DataClass,
  type Exclusion,
  type Policy,
  type PolicyDocument,
  type PolicyRevision,
  type RequestRecord,
} from "./types";

type RecordValue = Record<string, unknown>;

function asRecord(value: unknown): RecordValue | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as RecordValue)
    : null;
}

function first(record: RecordValue | null, keys: string[]): unknown {
  if (!record) return undefined;
  for (const key of keys) {
    if (record[key] !== undefined && record[key] !== null) return record[key];
  }
  return undefined;
}

function optionalString(value: unknown): string | undefined {
  return typeof value === "string" || typeof value === "number"
    ? String(value)
    : undefined;
}

function optionalNumber(value: unknown): number | undefined {
  if (typeof value === "number") return Number.isFinite(value) ? value : undefined;
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : undefined;
  }
  return undefined;
}

function numberOr(value: unknown, fallback: number): number {
  return optionalNumber(value) ?? fallback;
}

function booleanOr(value: unknown, fallback: boolean): boolean {
  return typeof value === "boolean" ? value : fallback;
}

function stringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((item) => optionalString(item))
    .filter((item): item is string => Boolean(item));
}

function moneyValue(value: unknown): string | undefined {
  return optionalString(value);
}

function responseArray(payload: unknown, keys: string[]): unknown[] | null {
  if (Array.isArray(payload)) return payload;
  const root = asRecord(payload);
  if (!root) return null;
  for (const key of keys) {
    if (Array.isArray(root[key])) return root[key] as unknown[];
  }
  if (root.data !== undefined && root.data !== payload) {
    return responseArray(root.data, keys);
  }
  return null;
}

export function normalizeDocument(value: unknown): PolicyDocument {
  const source = asRecord(value) ?? {};
  const cache = asRecord(source.cache) ?? {};
  const rules = asRecord(source.data_class_rules) ?? {};
  const floors = asRecord(source.quality_floors) ?? {};
  const dataClassRules: PolicyDocument["data_class_rules"] = {};

  for (const dataClass of DATA_CLASSES) {
    if (Array.isArray(rules[dataClass])) {
      dataClassRules[dataClass] = stringArray(rules[dataClass]);
    }
  }

  const qualityFloors: Record<string, number> = {};
  for (const [taskType, floor] of Object.entries(floors)) {
    const parsed = optionalNumber(floor);
    if (parsed !== undefined) qualityFloors[taskType] = parsed;
  }

  return {
    eligible_endpoints: stringArray(source.eligible_endpoints),
    data_class_rules: dataClassRules,
    allowed_regions: stringArray(source.allowed_regions),
    quality_floors: qualityFloors,
    default_quality_floor: numberOr(source.default_quality_floor, 0),
    budget_period:
      optionalString(source.budget_period) ?? "monthly",
    budget_reference: optionalString(source.budget_reference) ?? null,
    cache: {
      enabled: booleanOr(cache.enabled, false),
      ttl_seconds: numberOr(cache.ttl_seconds, 300),
      data_version: optionalString(cache.data_version) ?? "default",
      deterministic_only: booleanOr(cache.deterministic_only, true),
    },
    fail_fast_on_deadline: booleanOr(source.fail_fast_on_deadline, false),
    max_input_tokens: numberOr(source.max_input_tokens, 8192),
    max_output_tokens: numberOr(source.max_output_tokens, 4096),
    retry_budget: numberOr(source.retry_budget, 1),
    task_type: optionalString(source.task_type) ?? "general",
  };
}

function normalizeRevision(
  value: unknown,
  fallbackName?: string,
): PolicyRevision | null {
  const item = asRecord(value);
  if (!item) return null;
  const name = optionalString(
    first(item, ["name", "policy_name", "policy"]) ?? fallbackName,
  );
  const revision = optionalNumber(
    first(item, ["revision", "policy_revision", "version"]),
  );
  if (!name || revision === undefined) return null;

  return {
    name,
    revision,
    document: normalizeDocument(
      first(item, ["document", "policy_document", "body"]) ?? item,
    ),
    cohort_percent: numberOr(item.cohort_percent, 100),
    is_current: booleanOr(first(item, ["is_current", "current"]), false),
    deployment_version: numberOr(item.deployment_version, 1),
    created_at: optionalString(item.created_at),
    created_by: optionalString(item.created_by),
  };
}

export function normalizePolicies(payload: unknown): Policy[] {
  const entries = responseArray(payload, [
    "policies",
    "items",
    "revisions",
    "results",
  ]);
  if (!entries) throw new Error("Unrecognized response from GET /v1/policies.");

  const grouped = new Map<string, Map<number, PolicyRevision>>();
  for (const entry of entries) {
    const item = asRecord(entry);
    const nestedRevisions = item && Array.isArray(item.revisions)
      ? (item.revisions as unknown[])
      : [entry];
    const fallbackName = optionalString(item?.name ?? item?.policy_name);

    for (const value of nestedRevisions) {
      const revision = normalizeRevision(value, fallbackName);
      if (!revision) continue;
      const revisions = grouped.get(revision.name) ?? new Map<number, PolicyRevision>();
      revisions.set(revision.revision, revision);
      grouped.set(revision.name, revisions);
    }
  }

  if (entries.length > 0 && grouped.size === 0) {
    throw new Error("GET /v1/policies returned no usable policy revisions.");
  }

  return Array.from(grouped, ([name, revisions]) => ({
    name,
    revisions: Array.from(revisions.values()).sort(
      (left, right) => right.revision - left.revision,
    ),
  })).sort((left, right) => left.name.localeCompare(right.name));
}

export function normalizeAggregates(payload: unknown): AggregateRow[] {
  const entries = responseArray(payload, [
    "aggregates",
    "items",
    "rows",
    "results",
    "tenants",
  ]);
  if (!entries) throw new Error("Unrecognized response from GET /v1/ops/aggregates.");

  return entries.map((entry) => {
    const row = asRecord(entry) ?? {};
    const metrics = asRecord(row.metrics) ?? {};
    const value = (...keys: string[]) =>
      first(row, keys) ?? first(metrics, keys);
    const tenant = asRecord(row.tenant);
    const cache = asRecord(value("cache", "cache_stats")) ?? {};
    const ttft = asRecord(value("ttft_ms", "ttft")) ?? {};
    const latency = asRecord(value("latency_ms", "latency")) ?? {};
    const ledger = asRecord(value("ledger", "spend")) ?? {};

    return {
      tenant_id:
        optionalString(first(row, ["tenant_id", "tenantId"])) ??
        optionalString(tenant?.id) ??
        optionalString(row.tenant) ??
        "—",
      period: optionalString(value("period", "budget_period")),
      requests: optionalNumber(value("requests", "total_requests", "request_count")),
      errors: optionalNumber(value("errors", "error_count", "failed_requests")),
      cache_hits: optionalNumber(
        value("cache_hits", "hits") ?? first(cache, ["hit", "hits"]),
      ),
      cache_misses: optionalNumber(
        value("cache_misses", "misses") ?? first(cache, ["miss", "misses"]),
      ),
      cache_bypassed: optionalNumber(
        value("cache_bypassed", "bypassed") ?? first(cache, ["bypassed"]),
      ),
      cache_not_attempted: optionalNumber(
        value("cache_not_attempted", "not_attempted") ??
          first(cache, ["not_attempted"]),
      ),
      ttft_avg_ms: optionalNumber(
        value("ttft_avg_ms", "avg_ttft_ms") ?? first(ttft, ["avg", "mean"]),
      ),
      ttft_p50_ms: optionalNumber(
        value("ttft_p50_ms", "p50_ttft_ms") ?? first(ttft, ["p50"]),
      ),
      ttft_p95_ms: optionalNumber(
        value("ttft_p95_ms", "p95_ttft_ms") ?? first(ttft, ["p95"]),
      ),
      latency_avg_ms: optionalNumber(
        value("latency_avg_ms", "avg_latency_ms") ?? first(latency, ["avg", "mean"]),
      ),
      latency_p50_ms: optionalNumber(
        value("latency_p50_ms", "p50_latency_ms") ?? first(latency, ["p50"]),
      ),
      latency_p95_ms: optionalNumber(
        value("latency_p95_ms", "p95_latency_ms") ?? first(latency, ["p95"]),
      ),
      settled_usd: moneyValue(
        value("settled_usd", "spend_usd", "total_settled_usd") ??
          first(ledger, ["settled_usd"]),
      ),
      held_usd: moneyValue(
        value("held_usd", "reserved_held_usd") ?? first(ledger, ["held_usd"]),
      ),
    };
  });
}

function normalizeEligible(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((entry) => {
      const item = asRecord(entry);
      return item
        ? optionalString(first(item, ["endpoint", "endpoint_id", "id"]))
        : optionalString(entry);
    })
    .filter((entry): entry is string => Boolean(entry));
}

function normalizeExclusions(value: unknown): Exclusion[] {
  if (!Array.isArray(value)) return [];
  return value.map((entry) => {
    const item = asRecord(entry) ?? {};
    return {
      endpoint_id:
        optionalString(first(item, ["endpoint", "endpoint_id", "id"])) ?? "",
      reason_code:
        optionalString(first(item, ["reason", "reason_code", "code"])) ?? "",
      phase: optionalString(item.phase),
    };
  });
}

function normalizeAttempt(value: unknown, index: number): Attempt {
  const item = asRecord(value) ?? {};
  const usage = asRecord(item.usage) ?? {};
  const reservation = asRecord(item.reservation) ?? {};
  const settlement = asRecord(item.settlement) ?? {};
  const route = asRecord(item.route) ?? {};

  return {
    attempt_id: optionalString(item.attempt_id ?? item.id),
    ordinal: optionalNumber(item.ordinal) ?? index + 1,
    endpoint_id:
      optionalString(
        first(item, ["endpoint", "endpoint_id"]) ??
          first(route, ["endpoint", "endpoint_id"]),
      ) ?? "",
    outcome: optionalString(first(item, ["outcome", "status"])),
    ttft_ms: optionalNumber(first(item, ["ttft_ms", "time_to_first_token_ms"])) ?? null,
    latency_ms: optionalNumber(first(item, ["latency_ms", "total_latency_ms"])) ?? null,
    input_tokens: optionalNumber(
      first(item, ["input_tokens"]) ?? first(usage, ["input_tokens"]),
    ) ?? null,
    output_tokens: optionalNumber(
      first(item, ["output_tokens"]) ?? first(usage, ["output_tokens"]),
    ) ?? null,
    reserved_usd: moneyValue(
      first(item, ["reserved_usd", "estimated_reserved_usd"]) ??
        first(reservation, ["reserved_usd"]) ??
        first(settlement, ["reserved_usd"]),
    ),
    settled_usd: moneyValue(
      first(item, ["settled_usd", "cost_usd"]) ??
        first(reservation, ["settled_usd"]) ??
        first(settlement, ["settled_usd", "actual_usd"]),
    ),
    reservation_state: optionalString(
      first(item, ["reservation_state"]) ?? first(reservation, ["state"]),
    ),
    settlement_state: optionalString(
      first(item, ["settlement_state"]) ?? first(settlement, ["state"]),
    ),
    price_version: optionalString(
      first(item, ["price_version"]) ?? first(reservation, ["price_version"]),
    ),
    budget_period: optionalString(
      first(item, ["budget_period"]) ?? first(reservation, ["budget_period"]),
    ),
  };
}

export function normalizeRequest(payload: unknown): RequestRecord {
  const outer = asRecord(payload) ?? {};
  const wrapped =
    asRecord(outer.request) ??
    asRecord(outer.decision_record) ??
    asRecord(outer.data) ??
    outer;
  const root = { ...outer, ...wrapped };
  const decision = asRecord(root.decision) ?? {};
  const route = asRecord(root.route) ?? asRecord(root.selected_route) ?? asRecord(decision.route);
  const cache = asRecord(root.cache) ?? {};
  const id = optionalString(first(root, ["request_id", "id"]));
  if (!id) throw new Error("GET /v1/requests/{id} returned no request ID.");

  const endpoint =
    optionalString(first(route, ["endpoint", "endpoint_id", "id"])) ??
    optionalString(first(root, ["endpoint", "endpoint_id", "selected_endpoint"]));
  const model = optionalString(first(route, ["model", "model_id"]));
  const attempts = first(root, ["attempts"]) ?? first(decision, ["attempts"]);

  return {
    id,
    tenant_id: optionalString(first(root, ["tenant_id", "tenant"])),
    policy_name: optionalString(
      first(root, ["policy_name", "policy"]) ?? first(decision, ["policy", "policy_name"]),
    ),
    policy_revision: optionalNumber(
      first(root, ["policy_revision", "revision"]) ??
        first(decision, ["policy_revision", "revision"]),
    ),
    task_type: optionalString(
      first(root, ["task_type"]) ?? first(decision, ["task_type"]),
    ),
    data_class: optionalString(first(root, ["data_class"])),
    status: optionalString(first(root, ["status", "final_status"])),
    correlation_id: optionalString(first(root, ["correlation_id", "correlationId"])),
    route: endpoint || model ? { endpoint, model } : null,
    selected_reason: optionalString(
      first(root, ["selected_reason"]) ?? first(decision, ["selected_reason"]),
    ),
    eligible: normalizeEligible(
      first(decision, ["eligible"]) ?? first(root, ["eligible", "eligible_endpoints"]),
    ),
    excluded: normalizeExclusions(
      first(decision, ["excluded", "exclusions"]) ??
        first(root, ["excluded", "exclusions", "decision_exclusions"]),
    ),
    cache: {
      status: optionalString(first(root, ["cache_status"]) ?? first(cache, ["status"])),
      reason: optionalString(first(root, ["cache_reason"]) ?? first(cache, ["reason"])),
    },
    attempts: Array.isArray(attempts)
      ? attempts.map((attempt, index) => normalizeAttempt(attempt, index))
      : [],
    raw: payload,
  };
}
