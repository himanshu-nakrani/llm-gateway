import { describe, expect, it } from "vitest";

import {
  makeAggregateRow,
  makeAttempt,
  makePolicy,
  makePolicyDocument,
  makeRequestRecord,
  makeRevision,
} from "../test/factories";
import {
  normalizeAggregates,
  normalizeDocument,
  normalizePolicies,
  normalizeRequest,
} from "./normalize";

describe("normalizeDocument", () => {
  it("supplies safe defaults for missing document fields", () => {
    // Arrange
    const payload = {};

    // Act
    const result = normalizeDocument(payload);

    // Assert
    expect(result).toEqual(
      makePolicyDocument({
        eligible_endpoints: [],
        data_class_rules: {},
        quality_floors: {},
        default_quality_floor: 0,
        cache: {
          enabled: false,
          ttl_seconds: 300,
          data_version: "default",
          deterministic_only: true,
        },
      }),
    );
  });

  it("normalizes nested numeric values and discards unusable collection entries", () => {
    // Arrange
    const payload = {
      eligible_endpoints: ["low-cost-a", 2, null, false],
      data_class_rules: {
        public: ["low-cost-a", 3],
        unknown: ["must-not-leak"],
      },
      allowed_regions: "not-an-array",
      quality_floors: { general: "0.75", invalid: "high", infinite: Infinity },
      default_quality_floor: "0.5",
      cache: {
        enabled: true,
        ttl_seconds: "60",
        data_version: 7,
        deterministic_only: false,
      },
      fail_fast_on_deadline: "yes",
      max_input_tokens: "1024",
      max_output_tokens: 2048,
      retry_budget: "2",
      task_type: "support",
    };

    // Act
    const result = normalizeDocument(payload);

    // Assert
    expect(result).toMatchObject({
      eligible_endpoints: ["low-cost-a", "2"],
      data_class_rules: { public: ["low-cost-a", "3"] },
      allowed_regions: [],
      quality_floors: { general: 0.75 },
      default_quality_floor: 0.5,
      cache: {
        enabled: true,
        ttl_seconds: 60,
        data_version: "7",
        deterministic_only: false,
      },
      fail_fast_on_deadline: false,
      max_input_tokens: 1024,
      max_output_tokens: 2048,
      retry_budget: 2,
      task_type: "support",
    });
    expect(result.data_class_rules).not.toHaveProperty("unknown");
  });
});

describe("normalizePolicies", () => {
  it("maps the actual gateway policies envelope", () => {
    // Arrange
    const revision = makeRevision({
      name: "faq-public",
      revision: 3,
      is_current: true,
      deployment_version: 4,
    });
    const payload = { policies: [revision] };

    // Act
    const result = normalizePolicies(payload);

    // Assert
    expect(result).toEqual([makePolicy([revision])]);
  });

  it("groups flat revision entries under their policy names", () => {
    // Arrange
    const alphaOne = makeRevision({ name: "alpha", revision: 1 });
    const alphaTwo = makeRevision({ name: "alpha", revision: 2 });
    const zetaOne = makeRevision({ name: "zeta", revision: 1 });
    const payload = { policies: [alphaOne, zetaOne, alphaTwo] };

    // Act
    const result = normalizePolicies(payload);

    // Assert
    expect(result).toHaveLength(2);
    expect(result.find((policy) => policy.name === "alpha")?.revisions).toHaveLength(2);
    expect(result.find((policy) => policy.name === "zeta")?.revisions).toHaveLength(1);
  });

  it("sorts policy names ascending and revision numbers descending", () => {
    // Arrange
    const payload = {
      policies: [
        makeRevision({ name: "zeta", revision: 1 }),
        makeRevision({ name: "alpha", revision: 1 }),
        makeRevision({ name: "alpha", revision: 3 }),
        makeRevision({ name: "alpha", revision: 2 }),
      ],
    };

    // Act
    const result = normalizePolicies(payload);

    // Assert
    expect(result.map((policy) => policy.name)).toEqual(["alpha", "zeta"]);
    expect(result[0]?.revisions.map((revision) => revision.revision)).toEqual([3, 2, 1]);
  });

  it("accepts nested data items and revision field aliases", () => {
    // Arrange
    const document = makePolicyDocument({ task_type: "support" });
    const payload = {
      data: {
        items: [
          {
            policy_name: "alias-policy",
            version: "3",
            body: document,
            cohort_percent: "25",
            current: true,
            deployment_version: "7",
          },
        ],
      },
    };

    // Act
    const result = normalizePolicies(payload);

    // Assert
    expect(result).toMatchObject([
      {
        name: "alias-policy",
        revisions: [
          {
            name: "alias-policy",
            revision: 3,
            document,
            cohort_percent: 25,
            is_current: true,
            deployment_version: 7,
          },
        ],
      },
    ]);
  });

  it("returns an empty list for an empty policies envelope", () => {
    // Arrange
    const payload = { policies: [] };

    // Act
    const result = normalizePolicies(payload);

    // Assert
    expect(result).toEqual([]);
  });

  it.each([null, {}, { policies: {} }, { data: "invalid" }])(
    "rejects malformed policies payload %j",
    (payload) => {
      // Act / Assert
      expect(() => normalizePolicies(payload)).toThrowError(
        "Unrecognized response from GET /v1/policies.",
      );
    },
  );

  it("rejects a nonempty policies envelope with no usable revisions", () => {
    // Arrange
    const payload = { policies: [null, { name: "missing-revision" }] };

    // Act / Assert
    expect(() => normalizePolicies(payload)).toThrowError(
      "GET /v1/policies returned no usable policy revisions.",
    );
  });
});

describe("normalizeAggregates", () => {
  it("maps every field in the actual gateway aggregates envelope", () => {
    // Arrange
    const expected = makeAggregateRow();
    const payload = {
      aggregates: [
        {
          tenant_id: expected.tenant_id,
          period: expected.period,
          requests: expected.requests,
          errors: expected.errors,
          cache_hits: expected.cache_hits,
          cache_misses: expected.cache_misses,
          cache_bypassed: expected.cache_bypassed,
          cache_not_attempted: expected.cache_not_attempted,
          spend_usd: expected.settled_usd,
          held_usd: expected.held_usd,
          ttft_avg_ms: expected.ttft_avg_ms,
          p50_ttft_ms: expected.ttft_p50_ms,
          p95_ttft_ms: expected.ttft_p95_ms,
          latency_avg_ms: expected.latency_avg_ms,
          p50_latency_ms: expected.latency_p50_ms,
          p95_latency_ms: expected.latency_p95_ms,
        },
      ],
    };

    // Act
    const result = normalizeAggregates(payload);

    // Assert
    expect(result).toEqual([expected]);
  });

  it("maps nested metrics aliases without losing zero values", () => {
    // Arrange
    const payload = {
      data: {
        rows: [
          {
            tenant: { id: "tenant-nested" },
            metrics: {
              budget_period: "all",
              total_requests: "12",
              error_count: "2",
              cache: { hits: "3", misses: 4, bypassed: 1, not_attempted: 0 },
              ttft: { avg: "10.5", p50: 9, p95: 20 },
              latency: { mean: 100, p50: 90, p95: 200 },
              spend: { settled_usd: 12.5, held_usd: "0.25" },
            },
          },
        ],
      },
    };
    const expected = makeAggregateRow({
      tenant_id: "tenant-nested",
      period: "all",
      requests: 12,
      errors: 2,
      cache_hits: 3,
      cache_misses: 4,
      cache_bypassed: 1,
      cache_not_attempted: 0,
      ttft_avg_ms: 10.5,
      ttft_p50_ms: 9,
      ttft_p95_ms: 20,
      latency_avg_ms: 100,
      latency_p50_ms: 90,
      latency_p95_ms: 200,
      settled_usd: "12.5",
      held_usd: "0.25",
    });

    // Act
    const result = normalizeAggregates(payload);

    // Assert
    expect(result).toEqual([expected]);
  });

  it.each([null, {}, { aggregates: {} }, { data: 4 }])(
    "rejects malformed aggregates payload %j",
    (payload) => {
      // Act / Assert
      expect(() => normalizeAggregates(payload)).toThrowError(
        "Unrecognized response from GET /v1/ops/aggregates.",
      );
    },
  );
});

describe("normalizeRequest", () => {
  it("maps request, decision, cache, and attempt evidence from the gateway envelope", () => {
    // Arrange
    const attempt = makeAttempt({
      attempt_id: undefined,
      price_version: "3",
      settlement_state: undefined,
      budget_period: undefined,
    });
    const expected = makeRequestRecord({
      attempts: [attempt],
      cache: { status: "miss" },
      excluded: [
        {
          endpoint_id: "strong-b",
          reason_code: "quality_floor",
          phase: "eligibility",
        },
      ],
    });
    const payload = {
      request_id: expected.id,
      tenant_id: expected.tenant_id,
      policy: expected.policy_name,
      policy_revision: expected.policy_revision,
      task_type: expected.task_type,
      data_class: expected.data_class,
      status: expected.status,
      route: expected.route,
      decision: {
        policy: expected.policy_name,
        policy_revision: expected.policy_revision,
        task_type: expected.task_type,
        data_class: expected.data_class,
        eligible: expected.eligible,
        excluded: [
          { endpoint: "strong-b", reason: "quality_floor", phase: "eligibility" },
        ],
        selected_reason: expected.selected_reason,
      },
      cache: { status: "miss", reason: null },
      attempts: [
        {
          ordinal: attempt.ordinal,
          endpoint: attempt.endpoint_id,
          outcome: attempt.outcome,
          ttft_ms: attempt.ttft_ms,
          latency_ms: attempt.latency_ms,
          input_tokens: attempt.input_tokens,
          output_tokens: attempt.output_tokens,
          reserved_usd: attempt.reserved_usd,
          settled_usd: attempt.settled_usd,
          reservation_state: attempt.reservation_state,
          price_version: 3,
        },
      ],
      correlation_id: expected.correlation_id,
      trace_id: "trace-test",
      created_at: "2026-01-02T03:04:05Z",
      output: "stored output",
    };

    // Act
    const result = normalizeRequest(payload);

    // Assert
    expect(result).toMatchObject({
      id: expected.id,
      tenant_id: expected.tenant_id,
      policy_name: expected.policy_name,
      policy_revision: expected.policy_revision,
      task_type: expected.task_type,
      data_class: expected.data_class,
      status: expected.status,
      correlation_id: expected.correlation_id,
      route: expected.route,
      selected_reason: expected.selected_reason,
      eligible: expected.eligible,
      excluded: expected.excluded,
      cache: expected.cache,
      attempts: expected.attempts,
    });
  });

  it("preserves the original payload object as raw request evidence", () => {
    // Arrange
    const payload = {
      request_id: "req-raw",
      decision: { eligible: ["low-cost-a"] },
      nested: { evidence: ["unchanged"] },
    };

    // Act
    const result = normalizeRequest(payload);

    // Assert
    expect(result.raw).toBe(payload);
  });

  it("normalizes wrapped request aliases and nested attempt evidence", () => {
    // Arrange
    const payload = {
      decision_record: {
        id: "req-alias",
        tenant: "tenant-alias",
        policy: "policy-alias",
        revision: "2",
        task_type: "support",
        correlationId: "corr-alias",
        selected_route: { endpoint_id: "endpoint-alias", model_id: "model-alias" },
        decision: {
          eligible: [{ endpoint_id: "endpoint-a" }, "endpoint-b"],
          exclusions: [{ id: "endpoint-c", code: "region", phase: "routing" }],
          attempts: [
            {
              id: "attempt-alias",
              status: "succeeded",
              route: { endpoint: "endpoint-alias" },
              time_to_first_token_ms: "12",
              total_latency_ms: "34",
              usage: { input_tokens: "5", output_tokens: 6 },
              reservation: {
                state: "held",
                reserved_usd: 0.1,
                price_version: 2,
                budget_period: "all",
              },
              settlement: { state: "settled", actual_usd: "0.08" },
            },
          ],
        },
        cache: { status: "hit", reason: null },
      },
    };

    // Act
    const result = normalizeRequest(payload);

    // Assert
    expect(result).toMatchObject({
      id: "req-alias",
      tenant_id: "tenant-alias",
      policy_name: "policy-alias",
      policy_revision: 2,
      task_type: "support",
      correlation_id: "corr-alias",
      route: { endpoint: "endpoint-alias", model: "model-alias" },
      eligible: ["endpoint-a", "endpoint-b"],
      excluded: [
        { endpoint_id: "endpoint-c", reason_code: "region", phase: "routing" },
      ],
      cache: { status: "hit" },
      attempts: [
        {
          attempt_id: "attempt-alias",
          ordinal: 1,
          endpoint_id: "endpoint-alias",
          outcome: "succeeded",
          ttft_ms: 12,
          latency_ms: 34,
          input_tokens: 5,
          output_tokens: 6,
          reserved_usd: "0.1",
          settled_usd: "0.08",
          reservation_state: "held",
          settlement_state: "settled",
          price_version: "2",
          budget_period: "all",
        },
      ],
    });
  });

  it("defaults absent optional request evidence to empty values", () => {
    // Arrange
    const payload = { request_id: "req-minimal" };

    // Act
    const result = normalizeRequest(payload);

    // Assert
    expect(result).toMatchObject({
      id: "req-minimal",
      route: null,
      eligible: [],
      excluded: [],
      attempts: [],
    });
  });

  it.each([null, {}, { request: { status: "succeeded" } }, { request_id: "" }])(
    "rejects a request payload without an ID: %j",
    (payload) => {
      // Act / Assert
      expect(() => normalizeRequest(payload)).toThrowError(
        "GET /v1/requests/{id} returned no request ID.",
      );
    },
  );
});
